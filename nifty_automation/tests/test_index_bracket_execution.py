"""Tests for equal-half index layout and Index Bracket auto ATM option execution."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client(app_module, temp_db, monkeypatch):
    app_module.INDEX_LTP_CACHE.clear()
    app_module.INDEX_TICK_TS.clear()
    with app_module._TICK_EXTREMES_LOCK:
        app_module._INDEX_TICK_EXTREMES.clear()
        app_module._OPTION_TICK_EXTREMES.clear()
    with app_module._INDEX_BRACKET_CLAIMS_LOCK:
        app_module._INDEX_BRACKET_CLAIMS.clear()
    monkeypatch.setattr(app_module, "_TRADING_MODE", "paper")
    monkeypatch.setattr(app_module, "_KILL_SWITCH_ENABLED", True)
    monkeypatch.setattr(app_module, "_KILL_SWITCH_ACTIVE", False)
    return TestClient(app_module.app, raise_server_exceptions=False)


def _mock_option_chain(monkeypatch, app_module, *, atm: float = 25900.0):
    monkeypatch.setattr(app_module, "_get_nearest_expiry", lambda symbol="NIFTY": "2026-12-15")
    monkeypatch.setattr(
        app_module.dhan_client,
        "get_option_chain",
        lambda **kwargs: {
            "data": {
                "last_price": atm,
                "oc": {
                    f"{atm:.6f}": {
                        "ce": {"security_id": 52803, "last_price": 165.0, "oi": 100000},
                        "pe": {"security_id": 52804, "last_price": 118.0, "oi": 95000},
                    },
                    f"{atm + 100:.6f}": {
                        "ce": {"security_id": 52805, "last_price": 110.0, "oi": 120000},
                        "pe": {"security_id": 52806, "last_price": 170.0, "oi": 80000},
                    },
                },
            }
        },
    )


def test_equal_half_index_layout_and_bracket_toolbar_present():
    html = (PROJECT_ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "webapp" / "static" / "styles.css").read_text(encoding="utf-8")

    assert 'id="mmmIdxBracketBar"' in html
    assert 'id="mmmIdxEntryBadge"' in html
    assert 'id="mmmIdxTgtBadge"' in html
    assert 'id="mmmIdxSlBadge"' in html
    assert 'id="mmmIdxConfirmBtn"' in html
    assert 'id="mmmIndexChart"' in html and 'id="mmmIndexChart15"' in html

    stack_block = css.split(".mmm-index-stack {", 1)[1].split("}", 1)[0]
    assert "grid-template-columns: 1fr 1fr;" in stack_block


def test_arm_validation_and_geometry_inference(client, app_module):
    app_module._record_index_tick("NIFTY", 25880.0)

    # Invalid geometry rejected
    bad = client.post(
        "/api/index-bracket/arm",
        json={
            "symbol": "NIFTY",
            "direction": "CE",
            "entry_price": 25900.0,
            "target_price": 25850.0,
            "sl_price": 25860.0,
            "num_lots": 1,
        },
    )
    assert bad.status_code == 400

    # Valid AUTO infers PE when Target < Entry < SL
    ok = client.post(
        "/api/index-bracket/arm",
        json={
            "symbol": "NIFTY",
            "direction": "AUTO",
            "entry_price": 25850.0,
            "target_price": 25780.0,
            "sl_price": 25890.0,
            "num_lots": 2,
        },
    )
    assert ok.status_code == 200, ok.text
    br = ok.json()["bracket"]
    assert br["direction"] == "PE"
    assert br["trigger_condition"] == "BELOW"
    assert br["status"] == "ARMED"

    # Cancel cleans up ARMED setup
    cancelled = client.post("/api/index-bracket/cancel", json={"symbol": "NIFTY"})
    assert cancelled.status_code == 200
    assert cancelled.json()["cancelled"] == 1


def test_armed_breakout_triggers_atm_ce_then_exits_on_index_target(client, app_module, monkeypatch):
    _mock_option_chain(monkeypatch, app_module, atm=25900.0)
    monkeypatch.setattr(app_module, "_dispatch_managed_exit", lambda *a, **kw: True)
    app_module._record_index_tick("NIFTY", 25880.0)

    res = client.post(
        "/api/index-bracket/arm",
        json={
            "symbol": "NIFTY",
            "direction": "CE",
            "entry_price": 25900.0,
            "target_price": 25960.0,
            "sl_price": 25860.0,
            "num_lots": 1,
            "trade_mode": "paper",
        },
    )
    assert res.status_code == 200
    assert res.json()["bracket"]["status"] == "ARMED"
    assert res.json()["bracket"]["trigger_condition"] == "ABOVE"

    # Below entry: remains ARMED
    app_module._record_index_tick("NIFTY", 25895.0)
    asyncio.run(app_module._evaluate_index_brackets())
    assert client.get("/api/index-bracket/status?symbol=NIFTY").json()["bracket"]["status"] == "ARMED"

    # Crosses entry -> synchronously execute entry check & verify OPEN ATM CE 25900
    app_module._record_index_tick("NIFTY", 25903.0)
    asyncio.run(app_module._evaluate_index_brackets())
    # Wait briefly for background asyncio.create_task entry coroutine to finish
    for _ in range(20):
        st = client.get("/api/index-bracket/status?symbol=NIFTY").json()["bracket"]
        if st and st["status"] == "OPEN":
            break
        asyncio.run(asyncio.sleep(0.05))

    br = client.get("/api/index-bracket/status?symbol=NIFTY").json()["bracket"]
    assert br["status"] == "OPEN"
    assert br["option_strike"] == 25900.0
    assert br["position_id"] > 0
    assert app_module._POSITION_RISK[br["position_id"]]["sl_source"] == "index_bracket"

    # Duplicate arm while OPEN is blocked
    dup = client.post(
        "/api/index-bracket/arm",
        json={
            "symbol": "NIFTY",
            "direction": "CE",
            "entry_price": 25910.0,
            "target_price": 25980.0,
            "sl_price": 25870.0,
        },
    )
    assert dup.status_code == 409

    # Update target slightly higher
    upd = client.post(
        "/api/index-bracket/update-levels",
        json={"symbol": "NIFTY", "target_price": 25970.0},
    )
    assert upd.status_code == 200
    assert upd.json()["bracket"]["target_price"] == 25970.0

    # Stale index tick above target must NOT trigger exit
    app_module._record_index_tick("NIFTY", 25980.0)
    app_module.INDEX_TICK_TS["NIFTY"] = time.monotonic() - 30.0
    asyncio.run(app_module._evaluate_index_brackets())
    assert client.get("/api/index-bracket/status?symbol=NIFTY").json()["bracket"]["status"] == "OPEN"

    # Fresh tick hitting target closes bracket cleanly
    dispatched = []
    monkeypatch.setattr(
        app_module,
        "_dispatch_managed_exit",
        lambda pos_row, exit_ltp, pnl, outcome, msg: (dispatched.append(outcome), True)[1],
    )
    app_module._record_index_tick("NIFTY", 25972.0)
    asyncio.run(app_module._evaluate_index_brackets())
    assert dispatched == ["INDEX_TARGET_HIT"]
    assert client.get("/api/index-bracket/status?symbol=NIFTY").json()["bracket"] is None


def test_immediate_arm_executes_live_atm_order_and_respects_kill_switch(client, app_module, monkeypatch, temp_db):
    _mock_option_chain(monkeypatch, app_module, atm=25900.0)
    monkeypatch.setattr(app_module, "_TRADING_MODE", "live")
    app_module._record_index_tick("NIFTY", 25885.0)

    placed_orders = []

    class FakeOrderClient:
        def place_order(self, **kwargs):
            placed_orders.append(kwargs)
            return {"success": True, "order_id": "ORD-999"}

        def get_order_by_id(self, oid):
            return {
                "success": True,
                "order_status": "TRADED",
                "avg_traded_price": 120.5,
                "traded_qty": 75,
            }

    monkeypatch.setattr(app_module, "dhan_order_client", FakeOrderClient())
    monkeypatch.setattr(app_module, "_resolve_order_lot_size", lambda sym, sid, req=0: 75)

    res = client.post(
        "/api/index-bracket/arm",
        json={
            "symbol": "NIFTY",
            "direction": "PE",
            "entry_price": 25885.5,
            "target_price": 25820.0,
            "sl_price": 25925.0,
            "num_lots": 1,
            "trade_mode": "live",
        },
    )
    assert res.status_code == 200, res.text
    br = res.json()["bracket"]
    assert br["trigger_condition"] == "IMMEDIATE"
    assert br["status"] == "OPEN"
    assert br["option_strike"] == 25900.0
    assert placed_orders and placed_orders[0]["security_id"] == "52804"
    assert placed_orders[0]["order_type"] == "MARKET"

    # Trigger INDEX_SL_HIT on live spot rise above SL
    dispatched = []
    monkeypatch.setattr(
        app_module,
        "_dispatch_managed_exit",
        lambda pos_row, exit_ltp, pnl, outcome, msg: (dispatched.append(outcome), True)[1],
    )
    app_module._record_index_tick("NIFTY", 25926.0)
    asyncio.run(app_module._evaluate_index_brackets())
    assert dispatched == ["INDEX_SL_HIT"]

    # Kill switch blocks arming in live mode
    monkeypatch.setattr(app_module, "_KILL_SWITCH_ACTIVE", True)
    blocked = client.post(
        "/api/index-bracket/arm",
        json={
            "symbol": "NIFTY",
            "direction": "CE",
            "entry_price": 25900.0,
            "target_price": 25960.0,
            "sl_price": 25870.0,
            "trade_mode": "live",
        },
    )
    assert blocked.status_code == 403


def test_live_delayed_pending_order_resolves_via_confirm_fill(client, app_module, monkeypatch):
    _mock_option_chain(monkeypatch, app_module, atm=25900.0)
    monkeypatch.setattr(app_module, "_TRADING_MODE", "live")
    monkeypatch.setattr(app_module.time, "sleep", lambda *a, **kw: None)
    app_module._record_index_tick("NIFTY", 25900.0)

    polls = {"count": 0}

    class SlowFillOrderClient:
        def place_order(self, **kwargs):
            return {"success": True, "order_id": "ORD-SLOW-1"}

        def get_order_by_id(self, oid):
            polls["count"] += 1
            if polls["count"] < 5:
                return {"success": True, "order_status": "PENDING", "avg_traded_price": 0.0, "traded_qty": 0}
            return {"success": True, "order_status": "TRADED", "avg_traded_price": 152.25, "traded_qty": 75}

    monkeypatch.setattr(app_module, "dhan_order_client", SlowFillOrderClient())
    monkeypatch.setattr(app_module, "_resolve_order_lot_size", lambda sym, sid, req=0: 75)

    res = client.post(
        "/api/index-bracket/arm",
        json={
            "symbol": "NIFTY",
            "direction": "CE",
            "entry_price": 25900.5,
            "target_price": 25980.0,
            "sl_price": 25860.0,
            "num_lots": 1,
            "trade_mode": "live",
        },
    )
    assert res.status_code == 200, res.text
    br = res.json()["bracket"]
    assert br["status"] == "OPEN"
    assert br["entry_premium"] == 152.25
    assert br["position_id"] > 0
    assert polls["count"] == 5


def test_subsecond_target_wick_triggers_index_and_option_auto_exit(client, app_module, monkeypatch, open_position):
    _mock_option_chain(monkeypatch, app_module, atm=25850.0)
    app_module._record_index_tick("NIFTY", 25865.0)

    res = client.post(
        "/api/index-bracket/arm",
        json={
            "symbol": "NIFTY",
            "direction": "CE",
            "entry_price": 25865.35,
            "target_price": 25900.25,
            "sl_price": 25849.95,
            "num_lots": 1,
            "trade_mode": "paper",
        },
    )
    assert res.status_code == 200
    assert res.json()["bracket"]["status"] == "OPEN"

    dispatched = []
    monkeypatch.setattr(
        app_module,
        "_dispatch_managed_exit",
        lambda pos_row, exit_ltp, pnl, outcome, msg: (dispatched.append((outcome, pos_row["id"], exit_ltp)), True)[1],
    )

    # Simulate brief spike above Target followed by pullback before 1s loop wakes
    app_module._record_index_tick("NIFTY", 25901.35)
    app_module._record_index_tick("NIFTY", 25895.00)
    asyncio.run(app_module._evaluate_index_brackets())
    assert len(dispatched) == 1
    assert dispatched[0][0] == "INDEX_TARGET_HIT"

    # Simulate option premium wick above Target then pullback on manual option position
    opt_pos_id = open_position(symbol="NIFTY", option_type="CE", strike=25850.0, security_id=777888, entry_ltp=150.0, current_ltp=150.0)
    app_module._POSITION_RISK[opt_pos_id] = {"sl": 130.0, "target": 180.0, "auto_target_exit": True}
    app_module._record_option_tick("777888", 183.5)
    app_module._record_option_tick("777888", 174.0)
    asyncio.run(app_module._evaluate_managed_positions())
    assert any(d[0] == "TARGET_HIT" and d[1] == opt_pos_id for d in dispatched)


def test_rr_badges_present_in_html_and_js():
    html = (PROJECT_ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    js = (PROJECT_ROOT / "webapp" / "static" / "app.js").read_text(encoding="utf-8")
    assert 'id="mmmIdxRrBadge"' in html
    assert 'id="mmmCeRrBadge"' in html
    assert 'id="mmmPeRrBadge"' in html
    assert "function _mmmRenderRrBadge" in js
    assert "function _mmmUpdateOptionRrBadge" in js
