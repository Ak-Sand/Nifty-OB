"""Enterprise eval suite covering ReAct tool loops, RBAC isolation, Dev self-correction, and MULTI synthesis."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

from akash_llm.assistant import run_personal_assistant
from akash_llm.client import OllamaClient, _parse_tool_calls, read_traces
from akash_llm.coding_agent import AgentActionPlan, CodeEdit
from akash_llm.config import LLMConfig
from akash_llm.entities.base import EntityContext
from akash_llm.entities.dev_entity import DevEntity
from akash_llm.journal import StandaloneJournalDB
from akash_llm.memory import UnifiedMemoryFabric
from akash_llm.tools.code_tools import git_status_diff, search_code
from akash_llm.tools.desk_tools import propose_order_action, tail_service_logs
from akash_llm.tools.registry import build_default_registry


def test_react_native_tool_loop_and_trace_logging(tmp_path: Path):
    async def _run():
        atm_root = tmp_path / "atm"
        (atm_root / "logs").mkdir(parents=True)
        (atm_root / "data").mkdir(parents=True)
        (atm_root / "logs" / "factory.log").write_text(
            "2026-12-06 08:25:35 | INFO | MTM spr-test pnl=-0.04 action=mismatch_alert\n",
            encoding="utf-8",
        )
        cfg = LLMConfig(
            ollama_host="http://localhost:11434",
            data_dir=tmp_path / "data",
            logs_dir=tmp_path / "logs",
            enable_tool_calling=True,
        )

        step_calls = []

        async def _fake_post(self, url, payload, retries=1):
            step_calls.append(payload)
            if len(step_calls) == 1:
                body = {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {"function": {"name": "tail_service_logs", "arguments": {"log_name": "factory", "lines": 5}}}
                        ],
                    }
                }
            else:
                body = {
                    "message": {
                        "role": "assistant",
                        "content": "### Verified Log Read\n- Latest entry shows `mismatch_alert` at `-0.04` PnL.",
                    }
                }
            return type("Resp", (), {"status_code": 200, "json": lambda s, _b=body: _b})()

        with patch("akash_llm.client.OllamaClient._post_with_retry", new=_fake_post):
            plan, used, meta = await run_personal_assistant(
                "Check latest factory log for trade spr-test",
                config=cfg,
                project_root=atm_root,
            )

        assert used is True
        assert meta["entity"] == "TRADING"
        assert "tail_service_logs" in meta["tools_used"]
        assert "mismatch_alert" in plan.reply
        # Verify step 2 received actual tool response message
        assert any(m.get("role") == "tool" and "spr-test" in m.get("content", "") for m in step_calls[1]["messages"])
        traces = read_traces(cfg.trace_path, limit=5)
        assert traces and traces[0]["tool_calls"][0]["tool"] == "tail_service_logs"

    asyncio.run(_run())


def test_inline_tool_call_parser_and_confirmation_gate():
    calls, remainder = _parse_tool_calls(
        {"content": 'Checking now <tool_call>{"name": "query_trade_db", "arguments": {"section": "summary"}}</tool_call>'}
    )
    assert calls == [{"name": "query_trade_db", "arguments": {"section": "summary"}}]
    assert remainder == "Checking now"

    fenced, rem2 = _parse_tool_calls(
        {"content": '```json\n{"name": "search_code", "arguments": {"query": "_verify_order_filled"}}\n```'},
        valid_names={"search_code"},
    )
    assert fenced == [{"name": "search_code", "arguments": {"query": "_verify_order_filled"}}]
    assert rem2 == ""

    fenced_arr, _ = _parse_tool_calls(
        {
            "content": 'Checking tools now.\n```json\n[{"name": "tail_service_logs", "arguments": {"lines": 20}}, {"name": "verify_live_exchange_positions", "arguments": {}}]\n```'
        },
        valid_names={"tail_service_logs", "verify_live_exchange_positions"},
    )
    assert len(fenced_arr) == 2 and fenced_arr[0]["name"] == "tail_service_logs" and fenced_arr[1]["name"] == "verify_live_exchange_positions"

    prop = propose_order_action(action="cancel_order", reason="Order unfilled on Delta", order_id="1748890744")
    assert prop["requires_confirmation"] is True and prop["order_id"] == "1748890744"


def test_dev_entity_self_correction_and_code_tools(tmp_path: Path):
    (tmp_path / "sample.py").write_text("STOP_PCT = 0.60\n", encoding="utf-8")
    srch = search_code(tmp_path, "STOP_PCT")
    assert srch["ok"] is True and srch["matches"][0]["line"] == 1
    assert isinstance(git_status_diff(tmp_path), dict)

    async def _run():
        cfg = LLMConfig(ollama_host="http://localhost:11434", data_dir=tmp_path / "d", logs_dir=tmp_path / "l")
        dev = DevEntity()
        ectx = EntityContext(
            user_prompt="Update STOP_PCT in sample.py to 0.50",
            config=cfg,
            client=OllamaClient(cfg),
            registry=build_default_registry(),
            project_root=tmp_path,
        )
        plans = [
            AgentActionPlan(
                reply="Attempt 1",
                mode="code_edit",
                target_file="sample.py",
                edits=[CodeEdit(target="WRONG_LINE = 1", replacement="STOP_PCT = 0.50")],
            ),
            AgentActionPlan(
                reply="Corrected edit",
                mode="code_edit",
                target_file="sample.py",
                edits=[CodeEdit(target="STOP_PCT = 0.60", replacement="STOP_PCT = 0.50")],
            ),
        ]
        with patch("akash_llm.client.OllamaClient.ask_json", new=AsyncMock(side_effect=plans)):
            res = await dev.run(ectx)
        assert res.plan.edits[0].target == "STOP_PCT = 0.60"
        assert res.plan.reply == "Corrected edit"

    asyncio.run(_run())


def test_hybrid_memory_search_and_unified_multi_synthesis(tmp_path: Path):
    async def _run():
        mem_md = tmp_path / "mem.md"
        mem_md.write_text("# Profile\n- Weekend cricket on Sunday mornings at 07:00 IST\n", encoding="utf-8")
        db_path = tmp_path / "journal.db"
        db = StandaloneJournalDB(db_path)
        await db.connect()
        await db.append_journal("2026-12-06", "user", "Remember cricket kit needs new grip", session_id="life-1")
        await db.close()

        fabric = UnifiedMemoryFabric(memory_path=mem_md, db_path=db_path)
        fabric.add_scoped_fact("SIP runs on 5th of every month", scope="GENERAL")
        hits = fabric.search_memory("cricket")
        assert hits["count"] >= 2
        assert any("personal_memory.md" == m["source"] for m in hits["matches"])

        cfg = LLMConfig(ollama_host="http://localhost:11434", data_dir=tmp_path, logs_dir=tmp_path / "logs")
        with patch("akash_llm.client.OllamaClient.ask_text", new=AsyncMock(side_effect=["Trading note", "Astro note", "Unified Chief-of-Staff Answer"])):
            plan, used, meta = await run_personal_assistant(
                "Check BTC spread expiry timing and Saturn planetary transit",
                config=cfg,
            )
            assert meta["primary_entity"] == "MULTI"
            assert used is True
            assert "Unified Chief-of-Staff Answer" == plan.reply

    asyncio.run(_run())
