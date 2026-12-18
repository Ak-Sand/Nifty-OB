"""Feed freshness, durable subscriptions and single-exit guarantees.

The app-managed stop only works while fresh ticks arrive for the held contract,
and it must never fire two SELL orders for the same position.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest


# ── Tick freshness ────────────────────────────────────────────────────────────

def test_quote_carries_an_age_and_rejects_stale_prices(app_module, temp_db):
    app_module._record_option_tick("777777", 123.5)
    ltp, age = app_module._option_quote("777777")
    assert ltp == 123.5
    assert age is not None and age < 1.0
    assert app_module._is_fresh_quote(age) is True

    # Age it past the guard: the price is still readable but no longer actionable.
    app_module.OPTION_TICK_TS["777777"] = time.monotonic() - 60
    _, old_age = app_module._option_quote("777777")
    assert app_module._is_fresh_quote(old_age) is False


def test_seeded_entry_price_is_not_treated_as_a_market_tick(app_module, temp_db):
    """Entry/fill seeds fill the display cache only — stops wait for a real print."""
    app_module.OPTION_LTP_CACHE["888888"] = 100.0
    ltp, age = app_module._option_quote("888888")
    assert ltp == 100.0
    assert age is None
    assert app_module._is_fresh_quote(age) is False


def test_zero_prints_are_ignored(app_module, temp_db):
    app_module._record_option_tick("999999", 0)
    assert app_module._option_quote("999999") == (None, None)


# ── Durable subscriptions ─────────────────────────────────────────────────────

class _FakeWs:
    def __init__(self, ok: bool = True):
        self.is_connected = True
        self.ok = ok
        self.subscribed: list = []
        self.unsubscribed: list = []

    async def subscribe_batch_ticker(self, instruments):
        if not self.ok:
            return False
        self.subscribed.extend(instruments)
        return True

    async def unsubscribe_batch_ticker(self, instruments):
        self.unsubscribed.extend(instruments)
        return True


@pytest.fixture
def fake_ws(app_module, monkeypatch, temp_db):
    ws = _FakeWs()
    monkeypatch.setattr(app_module, "_dhan_ws", ws)
    return ws


def test_open_positions_get_subscribed_across_symbols(app_module, fake_ws, open_position):
    open_position(symbol="NIFTY", security_id=1001)
    open_position(symbol="SENSEX", security_id=1002, option_type="PE")

    count = asyncio.run(app_module._ensure_position_subscriptions())

    assert count == 2
    segments = {i["security_id"]: i["exchange_segment"] for i in fake_ws.subscribed}
    assert segments["1001"] == "NSE_FNO"
    assert segments["1002"] == "BSE_FNO"      # SENSEX options live on BSE
    assert {"1001", "1002"} <= app_module._oc_subscribed_ids


def test_failed_subscribe_is_not_recorded_as_subscribed(app_module, monkeypatch, open_position, temp_db):
    monkeypatch.setattr(app_module, "_dhan_ws", _FakeWs(ok=False))
    open_position(security_id=1003)

    assert asyncio.run(app_module._ensure_position_subscriptions()) == 0
    assert "1003" not in app_module._oc_subscribed_ids   # so the watchdog retries


def test_switching_chain_symbol_keeps_the_held_contract_subscribed(app_module, fake_ws, open_position):
    """Viewing the SENSEX chain must not unsubscribe an open NIFTY position."""
    open_position(symbol="NIFTY", security_id=2001)
    asyncio.run(app_module._ensure_position_subscriptions())
    app_module._record_option_tick("2001", 105.0)

    asyncio.run(app_module._subscribe_option_strikes(
        "SENSEX",
        [{"strike": 81000, "ce_security_id": 3001, "pe_security_id": 3002}],
    ))

    assert "2001" in app_module._oc_subscribed_ids
    assert app_module.OPTION_LTP_CACHE.get("2001") == 105.0      # live price kept
    assert app_module.OPTION_TICK_TS.get("2001") is not None     # and its age
    assert "2001" not in {i["security_id"] for i in fake_ws.unsubscribed}


def test_reconnect_rebuilds_subscriptions_from_the_open_book(app_module, fake_ws, open_position):
    open_position(symbol="NIFTY", security_id=4001)
    # A reconnect invalidates server-side state; the app must not trust stale flags.
    app_module._oc_subscribed_ids.add("4001")

    asyncio.run(app_module._resubscribe_tracked_option_contracts())

    assert "4001" in {i["security_id"] for i in fake_ws.subscribed}
    assert "4001" in app_module._oc_subscribed_ids


# ── Exit idempotency ──────────────────────────────────────────────────────────

def test_exit_claim_is_exclusive(app_module, temp_db):
    assert app_module._claim_exit(55) is True
    assert app_module._claim_exit(55) is False       # second caller is blocked
    assert app_module._exit_in_flight(55) is True
    app_module._release_exit(55)
    assert app_module._claim_exit(55) is True
    app_module._release_exit(55)


def test_second_exit_request_is_refused_while_one_is_in_flight(app_module, monkeypatch, temp_db, open_position):
    pos_id = open_position(security_id=6001)
    monkeypatch.setattr(app_module, "dhan_order_client", SimpleNamespace())
    monkeypatch.setattr(app_module, "_TRADING_MODE", "live")

    placed = []

    def _fake_body(req, request_tag=None, journal_message=None):
        placed.append(req.position_id)
        # While this "order" is running, a duplicate request must be rejected.
        assert app_module._execute_live_exit_order(
            _req(app_module, pos_id)
        )["order_status"] == "IN_FLIGHT"
        return {"success": True, "order_status": "TRADED"}

    monkeypatch.setattr(app_module, "_execute_live_exit_order_locked", _fake_body)

    result = app_module._execute_live_exit_order(_req(app_module, pos_id))

    assert result["success"] is True
    assert placed == [pos_id]                        # exactly one SELL attempt
    assert app_module._exit_in_flight(pos_id) is False


def test_claim_is_released_even_when_the_broker_call_raises(app_module, monkeypatch, temp_db, open_position):
    pos_id = open_position(security_id=6002)
    monkeypatch.setattr(app_module, "dhan_order_client", SimpleNamespace())
    monkeypatch.setattr(app_module, "_TRADING_MODE", "live")

    def _boom(req, request_tag=None, journal_message=None):
        raise RuntimeError("broker down")

    monkeypatch.setattr(app_module, "_execute_live_exit_order_locked", _boom)

    with pytest.raises(RuntimeError):
        app_module._execute_live_exit_order(_req(app_module, pos_id))
    assert app_module._exit_in_flight(pos_id) is False


def _req(app_module, pos_id):
    return app_module.LiveExitReq(
        position_id=pos_id,
        security_id="6001",
        exchange_segment="NSE_FNO",
        quantity=75,
        symbol="NIFTY",
        option_type="CE",
        strike=24500.0,
        exit_qty=0,
        order_type="MARKET",
        price=0.0,
    )
