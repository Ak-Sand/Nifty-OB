"""Tests for pre-flight liquidity gate, 4-leg Iron Condor abort, aggressive unwind & incident logging."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest

from config.settings import Settings
from execution.spread_executor import SpreadExecutor
from schemas.contracts import OptionLeg, StrategyName, TradePlan
from storage.database import Database


def _ic_plan() -> TradePlan:
    return TradePlan(
        strategy=StrategyName.IRON_CONDOR,
        expiry="181226",
        dte=15,
        size=1,
        estimated_credit=0.45,
        max_loss=1.55,
        short_strike=63000.0,
        wing_strike=61000.0,
        spot_at_entry=66000.0,
        legs=[
            OptionLeg(product_id=1, symbol="P-BTC-61000-181226", side="buy", size=1, strike=61000.0, option_type="put", limit_price=180.0, mark_price=180.0),
            OptionLeg(product_id=2, symbol="P-BTC-63000-181226", side="sell", size=1, strike=63000.0, option_type="put", limit_price=420.0, mark_price=420.0),
            OptionLeg(product_id=3, symbol="C-BTC-71000-181226", side="buy", size=1, strike=71000.0, option_type="call", limit_price=190.0, mark_price=190.0),
            OptionLeg(product_id=4, symbol="C-BTC-69000-181226", side="sell", size=1, strike=69000.0, option_type="call", limit_price=450.0, mark_price=450.0),
        ],
    )


def test_preflight_liquidity_gate_aborts_before_leg_1():
    async def _run():
        s = Settings(dry_run=False, max_bid_ask=0.15)
        placed = []

        class _Client:
            async def place_order(self, payload):
                placed.append(payload)
                return {"id": 1, "state": "closed", "unfilled_size": 0}

        ex = SpreadExecutor(_Client(), s, fill_timeout_seconds=0.3, poll_interval_seconds=0.05)
        now_ts = datetime.now(timezone.utc).timestamp()

        # Wide spread on one leg must abort before ANY order placement
        bad_tickers = [
            {"symbol": "P-BTC-61000-181226", "timestamp": now_ts, "quotes": {"best_bid": 150, "best_ask": 220, "ask_size": 5}},
            {"symbol": "P-BTC-63000-181226", "timestamp": now_ts, "quotes": {"best_bid": 410, "best_ask": 430, "bid_size": 5}},
            {"symbol": "C-BTC-71000-181226", "timestamp": now_ts, "quotes": {"best_bid": 185, "best_ask": 195, "ask_size": 5}},
            {"symbol": "C-BTC-69000-181226", "timestamp": now_ts, "quotes": {"best_bid": 445, "best_ask": 455, "bid_size": 5}},
        ]
        with pytest.raises(RuntimeError, match="Pre-flight liquidity gate failed"):
            await ex.deploy(_ic_plan(), tickers=bad_tickers)
        assert len(placed) == 0

        # Stale tick age > 10s also aborts before Leg 1
        stale_tickers = [
            {"symbol": l.symbol, "age_seconds": 18.0, "quotes": {"best_bid": 200, "best_ask": 205, "ask_size": 5, "bid_size": 5}}
            for l in _ic_plan().legs
        ]
        with pytest.raises(RuntimeError, match="stale_tick"):
            await ex.deploy(_ic_plan(), tickers=stale_tickers)
        assert len(placed) == 0

    asyncio.run(_run())


def test_four_leg_ic_abort_aggressive_unwind_and_incident_log(tmp_path: Path):
    async def _run():
        s = Settings(dry_run=False, max_bid_ask=0.15)
        db = Database(tmp_path / "atm.db")
        await db.connect()

        orders = []
        cancelled = []
        tg_alerts = []

        class _PartialICClient:
            def __init__(self):
                self.oid = 100

            async def place_order(self, payload):
                self.oid += 1
                orders.append({"oid": self.oid, **payload})
                # Wings (buy) and short put (leg 3) fill; short call (C-BTC-69000) rests unfilled!
                if payload["product_symbol"] == "C-BTC-69000-181226" and payload["side"] == "sell":
                    return {"id": self.oid, "state": "open", "unfilled_size": 1}
                return {"id": self.oid, "state": "closed", "unfilled_size": 0}

            async def get_order(self, oid):
                return {"id": oid, "state": "open", "unfilled_size": 1}

            async def get_open_orders(self):
                return []

            async def cancel_order(self, oid, pid=None):
                cancelled.append(oid)
                return {"id": oid, "state": "cancelled"}

            async def get_positions(self):
                return []

        class _Notifier:
            async def send(self, text, buttons=None):
                tg_alerts.append(text)

        ex = SpreadExecutor(_PartialICClient(), s, fill_timeout_seconds=0.15, poll_interval_seconds=0.05)
        with pytest.raises(RuntimeError, match="rolled back 3 leg"):
            await ex.deploy(_ic_plan(), db=db, notifier=_Notifier())

        # First 4 placements: 2 buy wings first, then 2 sell shorts; followed by 3 unwind orders for the 3 filled legs
        entry_orders = orders[:4]
        assert entry_orders[0]["side"] == "buy" and entry_orders[1]["side"] == "buy"
        assert entry_orders[2]["side"] == "sell" and entry_orders[3]["side"] == "sell"
        assert len(cancelled) == 1
        unwind_orders = orders[4:]
        assert len(unwind_orders) == 3
        assert all(u.get("reduce_only") is True for u in unwind_orders)

        incidents = await db.recent_execution_incidents()
        assert len(incidents) == 1
        assert incidents[0]["incident_type"] == "partial_fill_unwind"
        assert incidents[0]["resolved"] is True
        assert tg_alerts and "PARTIAL-FILL UNWIND" in tg_alerts[0]
        await db.close()

    asyncio.run(_run())


def test_preflight_fetches_fresh_per_leg_quotes_when_tickers_none():
    async def _run():
        s = Settings(dry_run=False, max_bid_ask=0.15)
        now_ts = datetime.now(timezone.utc).timestamp()
        single_calls = []
        bulk_calls = []

        class _FreshTickerClient:
            async def get_ticker(self, sym):
                single_calls.append(sym)
                return {
                    "symbol": sym,
                    "timestamp": now_ts,
                    "quotes": {"best_bid": 200, "best_ask": 204, "bid_size": 10, "ask_size": 10},
                }

            async def get_tickers(self, **kwargs):
                bulk_calls.append(kwargs)
                return []

        ex = SpreadExecutor(_FreshTickerClient(), s)
        res = await ex.preflight_liquidity_check(_ic_plan(), tickers=None)
        assert res["ok"] is True
        assert res["checked_legs"] == 4
        assert len(single_calls) == 4
        assert len(bulk_calls) == 0

    asyncio.run(_run())
