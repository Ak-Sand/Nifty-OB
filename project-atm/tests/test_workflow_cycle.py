import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agents.performance_agent import compute_cfo_summary
from agents.principal import Principal
from config.settings import get_settings
from main import manage_open, try_deploy
from schemas.contracts import StrategyName, StrategistSignal
from storage.database import Database


def _candles(n: int = 80, start_px: float = 68000.0, step: float = -25.0) -> list[dict]:
    now = int(datetime.now(timezone.utc).timestamp())
    out = []
    px = start_px
    for i in range(n):
        t = now - (n - i) * 3600
        o = px
        c = px + step
        h = max(o, c) + 80.0
        l = min(o, c) - 80.0
        out.append({"time": t, "open": o, "high": h, "low": l, "close": c, "volume": 100.0})
        px = c
    return out


class _FakeDeltaClient:
    def __init__(self, expiry: str, spot: float = 66000.0, decay_factor: float = 1.0):
        self.expiry = expiry
        self.spot = spot
        self.decay_factor = decay_factor
        self.orders: list[dict] = []

    async def get_candles(self, symbol: str = "BTCUSD", resolution: str = "1h"):
        return _candles(start_px=68000.0, step=-25.0)

    async def get_ticker(self, symbol: str = "BTCUSD"):
        return {"mark_price": self.spot}

    async def get_tickers(self, contract_types: str = "call_options,put_options", underlying: str = "BTC"):
        f = self.decay_factor
        return [
            {
                "product_id": 10,
                "symbol": f"C-BTC-66000-{self.expiry}",
                "contract_type": "call_options",
                "strike_price": 66000,
                "spot_price": self.spot,
                "oi": 400,
                "greeks": {"delta": 0.50},
                "quotes": {"best_bid": 2400.0 * f, "best_ask": 2450.0 * f, "mark_iv": 45.0},
                "mark_price": 2425.0 * f,
            },
            {
                "product_id": 11,
                "symbol": f"C-BTC-73000-{self.expiry}",
                "contract_type": "call_options",
                "strike_price": 73000,
                "spot_price": self.spot,
                "oi": 500,
                "greeks": {"delta": 0.22},
                "quotes": {"best_bid": 440.0 * f, "best_ask": 460.0 * f, "mark_iv": 45.0},
                "mark_price": 450.0 * f,
            },
            {
                "product_id": 12,
                "symbol": f"C-BTC-75000-{self.expiry}",
                "contract_type": "call_options",
                "strike_price": 75000,
                "spot_price": self.spot,
                "oi": 800,
                "greeks": {"delta": 0.10},
                "quotes": {"best_bid": 190.0 * f, "best_ask": 210.0 * f, "mark_iv": 44.0},
                "mark_price": 200.0 * f,
            },
        ]

    async def place_order(self, payload: dict):
        self.orders.append(payload)
        return {"dry_run": True, "id": f"sim-{len(self.orders)}", "order": payload}


def test_full_trigger_to_exit_and_hydrate_cycle(tmp_path: Path):
    async def _run():
        settings = get_settings().model_copy(
            update={
                "dry_run": True,
                "starting_capital": 100.0,
                "trigger_times_ist": ["09:30"],
                "trigger_window_minutes": 15,
                "min_win_probability": 0.65,
            }
        )
        db = Database(tmp_path / "test_atm.db")
        await db.connect()
        await db.record_equity(100.0, 0.0, note="start")
        principal = Principal(100.0, rearm_cooldown_minutes=30)

        exp = (datetime.now(timezone.utc) + timedelta(days=14)).strftime("%d%m%y")
        client = _FakeDeltaClient(exp, spot=66000.0, decay_factor=1.0)

        fake_signal = StrategistSignal(
            market_condition="HIGH_IV_BEARISH",
            bias_accepted="bear",
            backdrop="risk_off",
            event_risk="clear",
            candidate_strategies=[StrategyName.BEAR_CALL_SPREAD],
            confidence=0.85,
            drivers=["ema20<ema50", "iv_rich"],
            invalidation="spot>68500",
            narrative="Bearish high-IV setup favors Bear Call Spread.",
        )

        # 09:35 IST == 04:05 UTC (inside 09:30 IST trigger window)
        t_trigger = datetime(2026, 11, 29, 4, 5, tzinfo=timezone.utc)
        with patch("main.structure_signal", new=AsyncMock(return_value=(fake_signal, {"llm_used": True, "source": "ollama"}))), \
             patch("main.entry_decision", new=AsyncMock(return_value=(True, "Confirmed Bear Call Spread", {"llm_used": True, "source": "ollama"}))):
            deployed = await try_deploy(db, client, principal, settings, force=False, now_utc=t_trigger)
            assert deployed is True
            assert len(client.orders) == 2
            # Wing bought first, then short sold
            assert client.orders[0]["side"] == "buy"
            assert client.orders[1]["side"] == "sell"

            # Same slot must not re-fire even if open spread were absent
            open_row = await db.get_open_spread()
            assert open_row is not None

            # Simulate option decay to 60% profit captured -> triggers tp_55 rule exit
            client.decay_factor = 0.40
            await manage_open(db, client, principal, settings)
            assert await db.get_open_spread() is None
            assert len(client.orders) == 4  # 2 entry + 2 exit orders

            # Hydrate new Principal from DB and confirm equity & state survived
            snap = await db.load_principal_snapshot(100.0)
            assert snap["has_history"] is True
            assert snap["equity"] > 100.0
            p2 = Principal(100.0, rearm_cooldown_minutes=30)
            p2.hydrate(snap, settings.kill_switch_drawdown_pct)
            assert p2.state.equity == snap["equity"]

        await db.close()

    asyncio.run(_run())


def test_cfo_summary_attribution():
    trades = [
        {"id": "t1", "strategy": "BEAR_CALL_SPREAD", "pnl": 0.15, "fees": 0.01, "closed_at": "2026-11-28T10:00:00Z"},
        {"id": "t2", "strategy": "BEAR_CALL_SPREAD", "pnl": -0.05, "fees": 0.01, "closed_at": "2026-11-29T10:00:00Z"},
        {"id": "t3", "strategy": "IRON_CONDOR", "pnl": 0.20, "fees": 0.02, "closed_at": "2026-11-30T10:00:00Z"},
    ]
    cfo = compute_cfo_summary(trades, starting_capital=100.0, current_equity=100.30)
    assert cfo["total_trades"] == 3
    assert cfo["wins"] == 2
    assert cfo["losses"] == 1
    assert abs(cfo["avg_win"] - 0.175) < 1e-6
    assert abs(cfo["avg_loss"] - 0.05) < 1e-6
    assert cfo["profit_factor"] == 7.0
    assert len(cfo["cumulative_pnl"]) == 3
    assert abs(cfo["cumulative_pnl"][-1]["cum_pnl"] - 0.30) < 1e-6
    assert "BEAR_CALL_SPREAD" in cfo["by_strategy"]
    assert "IRON_CONDOR" in cfo["by_strategy"]
