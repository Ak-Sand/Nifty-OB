"""Tests for strict SpreadExecutor fill verification and live exchange reconciliation."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agents.principal import Principal
from config.settings import get_settings
from execution.reconciler import reconcile_spread_with_exchange
from execution.spread_executor import SpreadExecutor
from main import manage_open
from schemas.contracts import ActiveSpread, OptionLeg, StrategyName, TradePlan
from storage.database import Database
from tests.test_workflow_cycle import _candles


class _PartialFillDeltaClient:
    """Simulates leg 1-2 filled, leg 3 resting unfilled GTC open order, triggering rollback."""

    def __init__(self):
        self.orders = []
        self.cancelled = []

    async def place_order(self, payload: dict):
        self.orders.append(payload)
        idx = len(self.orders)
        if idx == 3:
            return {"id": 9003, "state": "open", "unfilled_size": 1, "product_symbol": payload["product_symbol"]}
        return {"id": 9000 + idx, "state": "closed", "unfilled_size": 0, "average_fill_price": payload["limit_price"]}

    async def get_order(self, order_id):
        return {"id": order_id, "state": "open", "unfilled_size": 1}

    async def cancel_order(self, order_id, product_id=None):
        self.cancelled.append(order_id)
        return {"id": order_id, "state": "cancelled"}


def test_spread_executor_rolls_back_all_filled_legs_on_unfilled_gtc():
    async def _run():
        client = _PartialFillDeltaClient()
        settings = get_settings().model_copy(update={"dry_run": False})
        executor = SpreadExecutor(client, settings, fill_timeout_seconds=0.1)
        plan = TradePlan(
            strategy=StrategyName.IRON_CONDOR,
            expiry="181226",
            dte=13,
            size=1,
            estimated_credit=0.50,
            max_loss=1.50,
            short_strike=32000.0,
            wing_strike=30000.0,
            spot_at_entry=42000.0,
            legs=[
                OptionLeg(product_id=1, symbol="P-BTC-30000-181226", side="buy", size=1, strike=30000.0, option_type="put", limit_price=835.0, mark_price=835.0),
                OptionLeg(product_id=2, symbol="C-BTC-55000-181226", side="buy", size=1, strike=55000.0, option_type="call", limit_price=512.0, mark_price=512.0),
                OptionLeg(product_id=3, symbol="P-BTC-32000-181226", side="sell", size=1, strike=32000.0, option_type="put", limit_price=1133.5, mark_price=1133.5),
                OptionLeg(product_id=4, symbol="C-BTC-53000-181226", side="sell", size=1, strike=53000.0, option_type="call", limit_price=722.0, mark_price=722.0),
            ],
        )
        with pytest.raises(RuntimeError, match="rolled back 2 leg"):
            await executor.deploy(plan)
        assert 9003 in client.cancelled
        # 3 entry attempts + 2 reduce-only rollback closes for legs 2 & 1
        assert len(client.orders) == 5
        assert client.orders[3]["reduce_only"] is True and client.orders[3]["side"] == "sell"
        assert client.orders[4]["reduce_only"] is True and client.orders[4]["side"] == "sell"

    asyncio.run(_run())


class _MismatchExchangeClient:
    """Simulates exact spr-2787ce3b35 scenario: 3 filled legs (-$0.038 net) + 1 resting unfilled sell put."""

    async def get_tickers(self, contract_types="call_options,put_options", underlying="BTC"):
        return [
            {"symbol": "P-BTC-30000-181226", "quotes": {"best_bid": 300.0, "best_ask": 310.0}, "mark_price": 305.0, "spot_price": 42500.0},
            {"symbol": "P-BTC-32000-181226", "quotes": {"best_bid": 445.0, "best_ask": 460.0}, "mark_price": 453.0, "spot_price": 42500.0},
            {"symbol": "C-BTC-55000-181226", "quotes": {"best_bid": 355.0, "best_ask": 368.0}, "mark_price": 362.0, "spot_price": 42500.0},
            {"symbol": "C-BTC-53000-181226", "quotes": {"best_bid": 550.0, "best_ask": 562.0}, "mark_price": 556.0, "spot_price": 42500.0},
        ]

    async def get_ticker(self, symbol="BTCUSD"):
        return {"mark_price": 42500.0}

    async def get_candles(self, symbol="BTCUSD", resolution="1h"):
        return _candles(start_px=43000.0, step=-10.0)

    async def get_positions(self):
        return [
            {"product_symbol": "P-BTC-30000-181226", "size": 1, "entry_price": "835.5", "mark_price": "305.68", "unrealized_pnl": "-0.326"},
            {"product_symbol": "C-BTC-55000-181226", "size": 1, "entry_price": "512", "mark_price": "361.74", "unrealized_pnl": "-0.321"},
            {"product_symbol": "C-BTC-53000-181226", "size": -1, "entry_price": "722", "mark_price": "556.04", "unrealized_pnl": "0.609"},
        ]

    async def get_open_orders(self):
        return [
            {"id": 1748890744, "product_symbol": "P-BTC-32000-181226", "side": "sell", "unfilled_size": 1, "limit_price": "1133.5", "state": "open"}
        ]


def test_reconciler_overrides_phantom_profit_with_real_exchange_loss(tmp_path: Path):
    async def _run():
        settings = get_settings().model_copy(update={"dry_run": False, "contract_value": 0.001})
        db = Database(tmp_path / "recon.db")
        await db.connect()
        principal = Principal(18.0, rearm_cooldown_minutes=30)

        sp = ActiveSpread(
            id="spr-2787ce3b35",
            strategy=StrategyName.IRON_CONDOR,
            expiry="181226",
            dte_at_entry=12,
            size=1,
            entry_credit=0.508,
            max_loss=1.492,
            short_strike=32000.0,
            wing_strike=30000.0,
            spot_at_entry=42395.5,
            opened_at=datetime.now(timezone.utc),
            legs=[
                OptionLeg(product_id=169720, symbol="P-BTC-30000-181226", side="buy", size=1, strike=30000.0, option_type="put", mark_price=835.5),
                OptionLeg(product_id=169612, symbol="P-BTC-32000-181226", side="sell", size=1, strike=32000.0, option_type="put", mark_price=1133.5),
                OptionLeg(product_id=167293, symbol="C-BTC-55000-181226", side="buy", size=1, strike=55000.0, option_type="call", mark_price=512.0),
                OptionLeg(product_id=167365, symbol="C-BTC-53000-181226", side="sell", size=1, strike=53000.0, option_type="call", mark_price=722.0),
            ],
        )
        await db.upsert_active_spread(sp.id, sp.model_dump(), "open")

        client = _MismatchExchangeClient()
        recon = await reconcile_spread_with_exchange(sp, client, settings)
        assert recon["in_sync"] is False
        assert recon["exchange_upnl"] == -0.038
        assert recon["missing_legs"][0]["symbol"] == "P-BTC-32000-181226"
        assert recon["resting_open_orders"][0]["order_id"] == 1748890744

        monitor_state = {}
        await manage_open(db, client, principal, settings, monitor_state=monitor_state)
        saved = await db.get_open_spread()
        assert saved["pnl"] == pytest.approx(-0.038, abs=1e-4)
        sync_kv = await db.get_kv("exchange_sync_status")
        assert "P-BTC-32000-181226" in sync_kv
        await db.close()

    asyncio.run(_run())


def test_spread_executor_close_retries_and_verifies_fills():
    async def _run():
        class _CloseRetryClient:
            def __init__(self):
                self.orders = []
                self.checks = 0

            async def place_order(self, payload):
                self.orders.append(payload)
                if len(self.orders) == 1:
                    return {"id": 501, "state": "open", "unfilled_size": 1}
                return {"id": 500 + len(self.orders), "state": "closed", "unfilled_size": 0}

            async def get_order(self, oid):
                self.checks += 1
                if oid == 501:
                    return {"id": 501, "state": "open", "unfilled_size": 1}
                return {"id": oid, "state": "closed", "unfilled_size": 0}

            async def cancel_order(self, oid, product_id=None):
                return {"id": oid, "state": "cancelled"}

        client = _CloseRetryClient()
        settings = get_settings().model_copy(update={"dry_run": False})
        executor = SpreadExecutor(client, settings, fill_timeout_seconds=0.05)
        sp = ActiveSpread(
            id="spr-close-test",
            strategy=StrategyName.BEAR_CALL_SPREAD,
            expiry="181226",
            dte_at_entry=10,
            size=1,
            entry_credit=0.22,
            max_loss=1.78,
            short_strike=61000.0,
            wing_strike=63000.0,
            spot_at_entry=55000.0,
            opened_at=datetime.now(timezone.utc),
            legs=[
                OptionLeg(product_id=1, symbol="C-BTC-63000-181226", side="buy", size=1, strike=63000.0, option_type="call", mark_price=200.0),
                OptionLeg(product_id=2, symbol="C-BTC-61000-181226", side="sell", size=1, strike=61000.0, option_type="call", mark_price=420.0),
            ],
        )
        closed = await executor.close(sp)
        assert closed.status == "closed"
        # First short close retried once (2 orders), then wing close (1 order) = 3 total
        assert len(client.orders) == 3

    asyncio.run(_run())


def test_telegram_assistant_unified_on_akash_os_escapes_html():
    from unittest.mock import AsyncMock, patch
    from agents.telegram_assistant import answer_user_message
    from akash_llm.coding_agent import AgentActionPlan

    async def _run():
        settings = get_settings().model_copy(update={"ollama_host": "http://localhost:11434"})
        fake_plan = AgentActionPlan(reply="Mismatch <urgent>: P-BTC-32000 unfilled & resting", mode="answer")
        with patch("agents.telegram_assistant.run_dashboard_agent", new=AsyncMock(return_value=(fake_plan, True, {"entity": "TRADING", "proposed_actions": [{"proposed_action": "cancel_order", "order_id": "1748890744"}]}))):
            rep, used = await answer_user_message("why is iron condor incomplete?", {"equity": 18.0}, settings)
        assert used is True
        assert "&lt;urgent&gt;" in rep.reply and "&amp;" in rep.reply
        assert "1748890744" in rep.reply

    asyncio.run(_run())
