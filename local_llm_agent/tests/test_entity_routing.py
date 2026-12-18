"""Tests for Akash OS ChiefOfStaffRouter, domain-isolated tools, Astro math, and endpoints."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from akash_llm.assistant import run_personal_assistant
from akash_llm.client import OllamaClient
from akash_llm.coding_agent import AgentActionPlan
from akash_llm.config import LLMConfig
from akash_llm.entities.base import EntityContext
from akash_llm.router import ChiefOfStaffRouter, heuristic_classify
from akash_llm.server import app
from akash_llm.tools.astro_tools import compute_birth_and_current_transits
from akash_llm.tools.registry import build_default_registry


def test_heuristic_and_prefix_routing():
    assert heuristic_classify("Check open BTC spread and MTM").primary_entity == "TRADING"
    assert heuristic_classify("the iron condor is not completely executed").primary_entity == "TRADING"
    assert heuristic_classify("can you check why portal shows profit when exchange shows loss?").primary_entity == "TRADING"
    assert heuristic_classify("Refactor FastAPI SQL Snowflake pipeline in python").primary_entity == "DEV"
    assert heuristic_classify("What is my current Saturn transit and Dasha?").primary_entity == "ASTRO"
    assert heuristic_classify("Plan my weekend cricket workout and mutual fund SIP").primary_entity == "GENERAL"

    multi = heuristic_classify("Check BTC spread expiry timing and Saturn planetary transit")
    assert multi.primary_entity == "MULTI"
    assert set(multi.entities) == {"TRADING", "ASTRO"}

    ov_trade = heuristic_classify("/trade plan my weekend workout")
    assert ov_trade.primary_entity == "TRADING" and ov_trade.explicit_prefix == "/trade"
    ov_astro = heuristic_classify("/astro tell me about Sep 19 1996")
    assert ov_astro.primary_entity == "ASTRO" and ov_astro.explicit_prefix == "/astro"
    ov_dev = heuristic_classify("/dev debug this pytest failure")
    assert ov_dev.primary_entity == "DEV" and ov_dev.explicit_prefix == "/dev"
    ov_life = heuristic_classify("/life schedule cricket practice")
    assert ov_life.primary_entity == "GENERAL" and ov_life.explicit_prefix == "/life"


def test_tool_registry_rbac_isolation():
    reg = build_default_registry()
    assert reg.can_call("TRADING", "build_compact_live_state") is True
    assert reg.can_call("TRADING", "apply_code_patch") is False
    assert reg.can_call("ASTRO", "compute_birth_and_current_transits") is True
    assert reg.can_call("ASTRO", "fetch_atm_desk_state") is False
    assert reg.can_call("DEV", "read_project_file") is True
    assert reg.can_call("GENERAL", "run_tests") is False

    with pytest.raises(PermissionError):
        reg.invoke("ASTRO", "run_tests", Path("."))


def test_astro_deterministic_chart_and_entity(tmp_path: Path):
    dt = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    chart = compute_birth_and_current_transits(target_dt=dt)
    assert chart["natal"]["birth_date"] == "1996-09-19"
    assert chart["vimshottari_dasha"]["mahadasha"]
    assert chart["current_transit"]["planets"]["Sun"]["sign"]
    assert 0.0 <= chart["current_transit"]["planets"]["Moon"]["longitude_deg"] < 360.0

    async def _run():
        cfg = LLMConfig(ollama_host="", data_dir=tmp_path / "d", logs_dir=tmp_path / "l")
        plan, used, meta = await run_personal_assistant(
            "What is my current Vimshottari Dasha and Moon transit?",
            config=cfg,
        )
        assert used is False
        assert meta["entity"] == "ASTRO"
        assert "Mahadasha" in plan.reply or "Dasha" in plan.reply

    asyncio.run(_run())


def test_multi_entity_synthesis_and_server_routes(tmp_path: Path):
    async def _run():
        cfg = LLMConfig(ollama_host="http://localhost:11434", data_dir=tmp_path / "d", logs_dir=tmp_path / "l")
        router = ChiefOfStaffRouter()
        ectx = EntityContext(
            user_prompt="Check BTC spread margin and current Jupiter transit",
            config=cfg,
            client=OllamaClient(cfg),
        )
        with patch("akash_llm.client.OllamaClient.ask_text", new=AsyncMock(return_value="Grounded reply.")):
            decision, res = await router.dispatch(ectx)
        assert decision.primary_entity == "MULTI"
        assert res.plan.reply == "Grounded reply."
        assert set(res.metadata.get("sub_entities") or []) == {"TRADING", "ASTRO"}

    asyncio.run(_run())

    cfg = LLMConfig(llm_server_token="tok-s", data_dir=tmp_path / "d2", logs_dir=tmp_path / "l2")
    with patch("akash_llm.server.get_config", return_value=cfg), \
         patch("akash_llm.server.run_personal_assistant", new=AsyncMock(return_value=(AgentActionPlan(reply="OK", mode="answer"), True, {"entity": "DEV", "entities": ["DEV"], "route_reason": "Matched DEV", "live_state": {"ok": True}}))):
        client = TestClient(app)
        assert client.get("/health").json()["os"] == "Akash OS"
        r_route = client.post("/route", json={"prompt": "/astro horoscope check"}, headers={"X-LLM-Token": "tok-s"})
        assert r_route.status_code == 200
        assert r_route.json()["primary_entity"] == "ASTRO"

        r_chat = client.post("/chat", json={"prompt": "Debug python FastAPI route"}, headers={"X-LLM-Token": "tok-s"})
        assert r_chat.status_code == 200
        assert r_chat.json()["entity"] == "DEV"
        assert r_chat.json()["live_state_used"] is True
