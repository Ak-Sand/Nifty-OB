"""Regression tests proving LIVE_STATE grounding overrides stale history & bloated JSON."""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from akash_llm.assistant import run_personal_assistant
from akash_llm.client import OllamaClient, format_history_messages
from akash_llm.config import LLMConfig
from akash_llm.journal import StandaloneJournalDB, record_postmortem_and_extract_facts
from akash_llm.memory import UnifiedMemoryFabric
from akash_llm.tools.desk_tools import build_compact_live_state


def test_open_spread_overrides_stale_flat_history(tmp_path: Path):
    """Exact regression test for spr-* hallucination: stale 'not placed / FLAT' history must not override LIVE_STATE."""

    async def _run():
        cfg = LLMConfig(
            ollama_host="http://localhost:11434",
            data_dir=tmp_path / "data",
            logs_dir=tmp_path / "logs",
        )
        bloated_context = {
            "mode": "LIVE",
            "equity": 17.94,
            "next_trigger_ist": "2026-12-01T13:50:00+05:30",
            "open_spread": {
                "id": "spr-997441e71c",
                "strategy": "BEAR_CALL_SPREAD",
                "expiry": "111226",
                "dte_at_entry": 10,
                "entry_credit": 0.208,
                "max_loss": 1.792,
                "pnl": 0.013,
                "credit_captured_pct": 0.063,
                "legs": [
                    {"symbol": "C-BTC-68000-111226", "side": "buy", "size": 1, "strike": 68000, "mark_price": 206.5, "delta": 0.095},
                    {"symbol": "C-BTC-66000-111226", "side": "sell", "size": 1, "strike": 66000, "mark_price": 401.5, "delta": -0.164},
                ],
                "rationale": {"huge_blob": "X" * 9000},
            },
        }
        stale_history = [
            {"role": "user", "content": "now why the trade is not placed?", "created_at": "2026-12-01T08:11:24Z"},
            {"role": "assistant", "content": "The trade is not placed because status is FLAT and UTC time is 13:30 blackout.", "created_at": "2026-12-01T08:11:24Z"},
            {"role": "user", "content": "turn2", "created_at": "2026-12-01T08:11:30Z"},
            {"role": "assistant", "content": "Old answer 2", "created_at": "2026-12-01T08:11:35Z"},
            {"role": "user", "content": "turn3", "created_at": "2026-12-01T08:11:40Z"},
        ]

        # 1) Offline fallback deterministically reports OPEN spread, ignoring stale FLAT history
        with patch("akash_llm.client.OllamaClient.ask_text", new=AsyncMock(return_value=None)):
            plan, used, meta = await run_personal_assistant(
                "trade is placed, why are you saying not placed?",
                config=cfg,
                context=bloated_context,
                history=stale_history,
            )
            assert used is False
            assert meta["entity"] == "TRADING"
            assert "OPEN" in plan.reply
            assert "spr-997441e71c" in plan.reply
            assert meta["live_state"]["position_status"] == "OPEN"
            assert "rationale" not in json.dumps(meta["live_state"])

        # 2) Online LLM path injects LIVE_STATE first, omits huge rationale blob, and stamps trimmed history
        captured = {}

        async def _fake_ask_text(self, system, user, **kwargs):
            captured["system"] = system
            captured["user"] = user
            captured["kwargs"] = kwargs
            return "### Live Status\n- Position is **OPEN** (`spr-997441e71c`)."

        with patch("akash_llm.client.OllamaClient.ask_text", new=_fake_ask_text):
            plan2, used2, _ = await run_personal_assistant(
                "Check live trade status",
                config=cfg,
                context=bloated_context,
                history=stale_history,
            )
            assert used2 is True
            assert "spr-997441e71c" in plan2.reply
            assert "GROUND-TRUTH HIERARCHY" in captured["system"]
            assert "Never defend or repeat a prior assistant statement" in captured["system"]
            assert captured["user"].startswith("LIVE_STATE (PRIORITY 1 GROUND TRUTH):")
            assert '"position_status": "OPEN"' in captured["user"]
            assert "huge_blob" not in captured["user"]
            assert captured["kwargs"]["max_history"] == 4
            assert captured["kwargs"]["temperature"] == 0.15

    asyncio.run(_run())


def test_history_hygiene_trims_and_stamps_turns():
    hist = [{"role": "assistant" if i % 2 else "user", "content": f"msg-{i}", "created_at": f"2026-12-01T0{i}:00:00Z"} for i in range(6)]
    out = format_history_messages(hist, max_turns=4)
    assert len(out) == 4
    assert "msg-2" in out[0]["content"]
    assert "HISTORICAL ASSISTANT TURN" in out[1]["content"]


def test_compact_live_state_clock_and_blackout():
    during_us_open = datetime(2026, 12, 1, 13, 40, tzinfo=timezone.utc)
    st_blk = build_compact_live_state({"open_spread": None}, now_utc=during_us_open)
    assert st_blk["position_status"] == "FLAT"
    assert st_blk["in_blackout"] is True
    assert "us_cash_open" in st_blk["blackout_reason"]

    outside_blk = datetime(2026, 12, 1, 8, 25, tzinfo=timezone.utc)
    st_clear = build_compact_live_state({"open_spread": None}, now_utc=outside_blk)
    assert st_clear["in_blackout"] is False


def test_unified_memory_domain_isolation_and_postmortem(tmp_path: Path):
    async def _run():
        mem_md = tmp_path / "mem.md"
        db_path = tmp_path / "journal.db"
        fabric = UnifiedMemoryFabric(memory_path=mem_md, db_path=db_path)
        fabric.add_scoped_fact("Never short naked calls", scope="TRADING")
        fabric.add_scoped_fact("Birth place Coimbatore", scope="ASTRO")

        trading_facts = fabric.get_scoped_facts("TRADING")
        astro_facts = fabric.get_scoped_facts("ASTRO")
        assert all(f["scope"] in ("TRADING", "GLOBAL") for f in trading_facts)
        assert any("naked calls" in f["fact"] for f in trading_facts)
        assert not any("Coimbatore" in f["fact"] for f in trading_facts)
        assert any("Coimbatore" in f["fact"] for f in astro_facts)

        db = StandaloneJournalDB(db_path)
        await db.connect()
        await db.append_journal("2026-12-01", "user", "Remember rule: always run pytest before pushing", session_id="s-dev")
        persisted = await record_postmortem_and_extract_facts(
            db,
            session_id="s-dev",
            summary_markdown="Post-mortem complete.",
            entity_domain="DEV",
            memory_fabric=fabric,
            daily_dir=tmp_path / "daily",
        )
        await db.close()
        assert len(persisted) == 1
        assert persisted[0]["scope"] == "DEV"

    asyncio.run(_run())
