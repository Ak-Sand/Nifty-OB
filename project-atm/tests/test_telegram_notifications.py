import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agents.principal import Principal
from config.settings import get_settings
from main import manage_open, try_deploy
from notifications.telegram_bot import (
    format_entry_msg,
    format_exit_msg,
    format_market_and_strategies_msg,
    format_monitoring_msg,
)
from schemas.contracts import StrategyName, StrategistSignal
from storage.database import Database
from tests.test_workflow_cycle import _FakeDeltaClient


class _FakeNotifier:
    def __init__(self):
        self.messages: list[str] = []

    async def send(self, text: str, buttons=None) -> bool:
        self.messages.append(text)
        return True

    async def poll_commands(self) -> list[str]:
        return []


def test_telegram_sends_all_three_llm_and_trade_stages(tmp_path: Path):
    async def _run():
        settings = get_settings().model_copy(
            update={
                "dry_run": False,
                "starting_capital": 17.82,
                "trigger_times_ist": ["09:30"],
                "trigger_window_minutes": 15,
                "min_win_probability": 0.65,
            }
        )
        db = Database(tmp_path / "tg_test.db")
        await db.connect()
        await db.record_equity(17.82, 0.0, note="start")
        principal = Principal(17.82, rearm_cooldown_minutes=30)

        exp = (datetime.now(timezone.utc) + timedelta(days=14)).strftime("%d%m%y")
        client = _FakeDeltaClient(exp, spot=66000.0, decay_factor=1.0)
        notifier = _FakeNotifier()

        fake_signal = StrategistSignal(
            market_condition="HIGH_IV_BEARISH",
            bias_accepted="bear",
            backdrop="risk_off",
            event_risk="clear",
            candidate_strategies=[StrategyName.BEAR_CALL_SPREAD],
            confidence=0.86,
            drivers=["ema20<ema50", "iv_rich"],
            invalidation="spot>73000",
            narrative="Bearish trend with rich IV favors Bear Call Spread.",
        )

        t_trigger = datetime(2026, 11, 29, 4, 5, tzinfo=timezone.utc)
        with patch("main.structure_signal", new=AsyncMock(return_value=(fake_signal, {"llm_used": True, "llm_model": "qwen2.5-coder", "source": "ollama"}))), \
             patch("main.entry_decision", new=AsyncMock(return_value=(True, "Bear Call Spread confirmed", {"llm_used": True, "source": "ollama"}))):
            ok = await try_deploy(db, client, principal, settings, force=False, now_utc=t_trigger, notifier=notifier)
            assert ok is True
            # Expect 2 messages from deploy: (1) Market Condition + Strategies + Best, (2) Trade Entry
            assert len(notifier.messages) == 2
            assert "Market Condition" in notifier.messages[0]
            assert "HIGH_IV_BEARISH" in notifier.messages[0]
            assert "Suggested Strategies" in notifier.messages[0]
            assert "Best Strategy Selected" in notifier.messages[0]
            assert "Trade Entry [LIVE DELTA EXCHANGE]" in notifier.messages[1]

            # Monitoring tick (not yet exiting)
            monitor_state: dict = {}
            await manage_open(db, client, principal, settings, notifier=notifier, monitor_state=monitor_state)
            assert len(notifier.messages) == 3
            assert "Position Monitoring" in notifier.messages[2]

            # Option decay -> TP 55% exit
            client.decay_factor = 0.40
            await manage_open(db, client, principal, settings, notifier=notifier, monitor_state=monitor_state)
            assert len(notifier.messages) == 4
            assert "Trade Exit [LIVE]" in notifier.messages[3]
            assert "tp_55" in notifier.messages[3]

        await db.close()

    asyncio.run(_run())
