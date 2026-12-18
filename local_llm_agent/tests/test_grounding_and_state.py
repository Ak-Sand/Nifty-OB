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


def test_tool_before_thought_and_state_machine_prompts(tmp_path: Path):
    """Verify forced verify_live_exchange_positions gate and dynamic state-machine prompt isolation."""
    from akash_llm.entities.trading_entity import TradingEntity, determine_trading_state

    async def _run():
        cfg = LLMConfig(
            ollama_host="http://localhost:11434",
            data_dir=tmp_path / "data",
            logs_dir=tmp_path / "logs",
            enable_tool_calling=True,
        )
        # 1) State machine switching
        assert determine_trading_state({"position_status": "FLAT", "exchange_reconciliation": {"checked": True, "in_sync": True, "held_positions": []}}) == "NO_LIVE_POSITIONS"
        assert determine_trading_state({"position_status": "OPEN", "exchange_reconciliation": {"checked": True, "in_sync": True, "held_positions": [{"symbol": "C-BTC"}]}}) == "LIVE_POSITIONS_DETECTED"
        assert determine_trading_state({"position_status": "OPEN", "exchange_reconciliation": {"checked": True, "in_sync": False, "missing_legs": [{"symbol": "P-BTC"}]}}) == "MISMATCH_OR_ORPHAN"

        # 2) Tool-Before-Thought gate pre-executes verify_live_exchange_positions before LLM generates prose
        captured_payloads = []

        async def _fake_post(self, url, payload, retries=1):
            captured_payloads.append(payload)
            body = {
                "message": {
                    "role": "assistant",
                    "content": (
                        "[FACTS_EXTRACTED]\n"
                        "- now_ist: 2026-12-09T12:00:00+05:30\n"
                        "- exchange_live_legs_count: 0\n"
                        "- exchange_open_orders_count: 0\n"
                        "- db_claimed_strategy: IRON_CONDOR\n"
                        "- sync_status: STALE_DB\n"
                        "- exact_exchange_upnl: $0.0000\n"
                        "- remaining_dte: 9\n"
                        "- spot_distance_to_short_pct: NA\n\n"
                        "[VERDICT]\n"
                        "Decision: REPAIR_ORPHAN — LIVE DELTA EXCHANGE HAS 0 OPEN POSITIONS. Local DB has a stale un-synced record—ignoring DB P&L."
                    ),
                }
            }
            return type("Resp", (), {"status_code": 200, "json": lambda s, _b=body: _b})()

        stale_ctx = {
            "mode": "LIVE",
            "equity": 18.0,
            "open_spread": {
                "id": "spr-ghost",
                "strategy": "IRON_CONDOR",
                "expiry": "181226",
                "dte_at_entry": 13,
                "legs": [{"symbol": "P-BTC-30000-181226", "side": "buy", "size": 1, "strike": 30000}],
            },
            "exchange_reconciliation": {
                "checked": True,
                "in_sync": False,
                "exchange_upnl": 0.0,
                "db_pnl": 0.21,
                "held_positions": [],
                "missing_legs": [{"symbol": "P-BTC-30000-181226", "expected_size": 1, "actual_size": 0}],
            },
        }
        with patch("akash_llm.tools.desk_tools.verify_live_exchange_positions", new=AsyncMock(return_value={"ok": True, "held_count": 0, "positions": [], "open_orders": [], "total_exchange_upnl": 0.0})):
            # Mock registry tool lookup too
            with patch("akash_llm.client.OllamaClient._post_with_retry", new=_fake_post):
                with patch.object(TradingEntity, "make_tool_executor", return_value=AsyncMock(return_value={"ok": True, "held_count": 0, "positions": [], "open_orders": []})):
                    plan, used, meta = await run_personal_assistant(
                        "What is my live position, leg count, and exact P&L right now?",
                        config=cfg,
                        context=stale_ctx,
                    )
        assert used is True
        assert meta["trading_state"] == "MISMATCH_OR_ORPHAN"
        # First LLM request MUST already contain the live tool output injected by Tool-Before-Thought gate
        msgs = captured_payloads[0]["messages"]
        assert any(m.get("role") == "tool" and '"held_count": 0' in m.get("content", "") for m in msgs)
        assert "STATE: MISMATCH_OR_ORPHAN" in msgs[0]["content"]
        assert "LIVE DELTA EXCHANGE HAS 0 OPEN POSITIONS" in plan.reply

    asyncio.run(_run())


def test_conversational_qa_avoids_template_spam_and_isolates_memory(tmp_path: Path):
    """Verify Q&A turns trigger DB/exchange/log tools, slice memory sections, and drop STAND_ASIDE forms."""
    from akash_llm.entities.trading_entity import _is_structured_verdict_mode, _required_tools_for_prompt
    from akash_llm.memory import load_domain_memory_section

    async def _run():
        mem_file = tmp_path / "personal_memory.md"
        mem_file.write_text(
            "# Akash\n\n## Core Identity & Preferences\n- Owner: Akash\n\n"
            "## Trading & Risk Rules (`TRADING`)\n- Defined-risk only\n\n"
            "## Natal Astrology Baseline (`ASTRO`)\n- Coimbatore 1996-09-19\n\n"
            "## Software & Data Engineering (`DEV`)\n- Snowflake\n",
            encoding="utf-8",
        )
        sliced = load_domain_memory_section("TRADING", mem_file)
        assert "Defined-risk only" in sliced
        assert "Coimbatore" not in sliced and "Snowflake" not in sliced

        # Intent triggers for both exact user questions from production screenshot
        t_conn = _required_tools_for_prompt("are you conected to Delta exchange for monitoring?", "NO_LIVE_POSITIONS")
        assert "verify_live_exchange_positions" in t_conn and "tail_service_logs" in t_conn
        assert _is_structured_verdict_mode("are you conected to Delta exchange for monitoring?", "NO_LIVE_POSITIONS") is False

        t_desk = _required_tools_for_prompt("why does that show 0.3205 dollar in live desk?", "NO_LIVE_POSITIONS")
        assert "verify_live_exchange_positions" in t_desk and "query_trade_db" in t_desk
        assert _is_structured_verdict_mode("why does that show 0.3205 dollar in live desk?", "NO_LIVE_POSITIONS") is False

        assert _is_structured_verdict_mode("[EVENT-DRIVEN HOURLY SENTINEL TRIGGER: spot_near]", "LIVE_POSITIONS_DETECTED") is True

        # Ensure TradingEntity Q&A system prompt uses investigative Q&A rules (not template spam)
        captured = {}

        async def _fake_ask(self, system, user, **kwargs):
            captured["system"] = system
            captured["user"] = user
            captured["kwargs"] = kwargs
            return "Yes, connected to live Delta India with 0 held positions. Live Desk shows realized CFO PnL."

        cfg = LLMConfig(ollama_host="http://localhost:11434", data_dir=tmp_path / "d", logs_dir=tmp_path / "l")
        with patch("akash_llm.client.OllamaClient.ask_text", new=_fake_ask):
            plan, used, _ = await run_personal_assistant(
                "why does that show 0.3205 dollar in live desk?",
                config=cfg,
                context={"mode": "LIVE", "cfo": {"total_trades": 4, "net_pnl": 0.3205}},
            )
        assert used is True
        assert "ui_kpi_note" in captured["user"]
        assert "Never paste canned `[FACTS_EXTRACTED]`" in captured["system"]
        assert "STATE: NO_LIVE_POSITIONS" not in captured["system"]

    asyncio.run(_run())
