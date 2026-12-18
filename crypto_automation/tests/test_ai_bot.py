import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agents.principal import Principal
from agents.telegram_assistant import AssistantReply, answer_user_message
from config.settings import get_settings
from main import _handle_telegram_events
from notifications.telegram_bot import TelegramEvent
from schemas.contracts import StrategyName, StrategistSignal
from storage.database import Database
from tests.test_workflow_cycle import _FakeDeltaClient


class _InteractiveFakeNotifier:
    def __init__(self, events: list[TelegramEvent]):
        self._events = list(events)
        self.sent: list[tuple[str, object]] = []
        self.answered: list[str] = []

    async def send(self, text: str, buttons=None) -> bool:
        self.sent.append((text, buttons))
        return True

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.answered.append(callback_id)

    async def poll_events(self) -> list[TelegramEvent]:
        out, self._events = self._events, []
        return out


def test_assistant_answers_and_routes_actions():
    async def _run():
        settings = get_settings().model_copy(update={"ollama_host": ""})
        ctx = {
            "equity": 17.82,
            "next_trigger_ist": "2026-11-30T09:30:00+05:30",
            "last_strategist": {"market_condition": "HIGH_IV_BEARISH", "narrative": "Bearish setup"},
            "last_evaluations": [{"strategy": "BEAR_CALL_SPREAD", "win_probability": 0.78}],
            "cfo": {"total_trades": 2, "win_rate": 1.0, "net_pnl": 0.25},
        }
        r1, used1 = await answer_user_message("what is the market condition?", ctx, settings)
        assert used1 is False
        assert r1.action == "none"
        assert "HIGH_IV_BEARISH" in r1.reply

        r2, _ = await answer_user_message("check market now", ctx, settings)
        assert r2.action == "scan_now"

        r3, _ = await answer_user_message("close my position now", ctx, settings)
        assert r3.action == "flatten"

    asyncio.run(_run())


def test_telegram_chat_scan_and_confirm_button_flow(tmp_path: Path):
    async def _run():
        settings = get_settings().model_copy(
            update={
                "dry_run": False,
                "starting_capital": 17.82,
                "confirm_before_entry": True,
                "min_win_probability": 0.65,
            }
        )
        db = Database(tmp_path / "ai_bot.db")
        await db.connect()
        principal = Principal(17.82, rearm_cooldown_minutes=30)

        exp = (datetime.now(timezone.utc) + timedelta(days=14)).strftime("%d%m%y")
        client = _FakeDeltaClient(exp, spot=66000.0, decay_factor=1.0)
        pending: dict = {}
        monitor_state: dict = {}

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

        # 1) User sends free-text message asking to scan market now
        notifier = _InteractiveFakeNotifier([TelegramEvent(kind="text", value="please analyze market now")])
        with patch("main.answer_user_message", new=AsyncMock(return_value=(AssistantReply(reply="Checking live BTC market now.", action="scan_now"), True))), \
             patch("main.structure_signal", new=AsyncMock(return_value=(fake_signal, {"llm_used": True, "llm_model": "qwen2.5-coder", "source": "ollama"}))), \
             patch("main.entry_decision", new=AsyncMock(return_value=(True, "Confirmed Bear Call Spread", {"llm_used": True, "source": "ollama"}))):
            await _handle_telegram_events(notifier, db, client, principal, settings, monitor_state, pending)

        assert len(pending) == 1
        cycle_id = next(iter(pending.keys()))
        # Last message should have inline confirmation buttons
        last_msg, last_btns = notifier.sent[-1]
        assert "HIGH_IV_BEARISH" in last_msg
        assert last_btns is not None
        assert last_btns[0][0]["callback_data"] == f"approve:{cycle_id}"
        assert len(client.orders) == 0  # Not placed until tapped

        # 2) User taps "Place Live Trade" button
        notifier2 = _InteractiveFakeNotifier([TelegramEvent(kind="callback", value=f"approve:{cycle_id}", callback_id="cb-1")])
        await _handle_telegram_events(notifier2, db, client, principal, settings, monitor_state, pending)
        assert notifier2.answered == ["cb-1"]
        assert len(client.orders) == 2
        assert await db.get_open_spread() is not None
        assert "Trade Entry [LIVE DELTA EXCHANGE]" in notifier2.sent[-1][0]

        await db.close()

    asyncio.run(_run())
