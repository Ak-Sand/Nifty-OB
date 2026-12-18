"""Tests for ScrumMasterEntity routing, BACKLOG.md sync, Kanban pytest gate, and /api/tickets."""

import asyncio
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from akash_llm.config import LLMConfig
from akash_llm.entities.base import EntityContext
from akash_llm.client import OllamaClient
from akash_llm.router import ChiefOfStaffRouter
from akash_llm.server import app, get_config
from akash_llm.tools.ticket_tools import create_ticket, list_tickets, update_ticket_status


def test_scrum_routing_and_backlog_pytest_gate(tmp_path: Path):
    async def _run():
        cfg = LLMConfig(ollama_host="", data_dir=tmp_path / "data", logs_dir=tmp_path / "logs")
        router = ChiefOfStaffRouter()
        for prefix in ("/scrum", "/sprint", "/board"):
            dec = await router.classify(f"{prefix} show tickets", EntityContext(user_prompt=f"{prefix} show tickets", config=cfg, client=OllamaClient(cfg)), allow_llm_fallback=False)
            assert dec.primary_entity == "SCRUM"

        tpath = tmp_path / "data" / "tickets.json"
        bpath = tmp_path / "BACKLOG.md"
        created = create_ticket(
            title="Enforce atomic 4-leg IC rollback",
            description="Must unwind filled wings if short fails",
            domain="TRADING",
            priority="P0",
            tickets_path=tpath,
            backlog_path=bpath,
        )
        assert created["ok"] is True
        tid = created["ticket"]["id"]
        assert tid == "ATM-1"
        assert bpath.exists() and "Enforce atomic 4-leg IC rollback" in bpath.read_text(encoding="utf-8")

        # Move to IN_PROGRESS & REVIEW cleanly
        r1 = update_ticket_status(ticket_id=tid, status="IN_PROGRESS", tickets_path=tpath, backlog_path=bpath)
        assert r1["ok"] is True and r1["ticket"]["status"] == "IN_PROGRESS"

        # Blocked transitioning TRADING ticket to DONE when pytest fails
        with patch("akash_llm.tools.ticket_tools.run_tests", return_value={"ok": False, "returncode": 1, "output": "1 failed"}):
            blocked = update_ticket_status(ticket_id=tid, status="DONE", run_pytest_gate=True, tickets_path=tpath, backlog_path=bpath)
        assert blocked["ok"] is False
        assert "Quality gate blocked" in blocked["error"]

        # Allowed once pytest passes
        with patch("akash_llm.tools.ticket_tools.run_tests", return_value={"ok": True, "returncode": 0, "output": "17 passed"}):
            done = update_ticket_status(ticket_id=tid, status="DONE", run_pytest_gate=True, tickets_path=tpath, backlog_path=bpath)
        assert done["ok"] is True
        assert done["ticket"]["pytest_verified"] is True
        assert done["summary"]["completion_pct"] == 100.0
        assert "[x] **ATM-1**" in bpath.read_text(encoding="utf-8")

        board = list_tickets(tickets_path=tpath, backlog_path=bpath)
        assert board["summary"]["counts"]["DONE"] == 1

    asyncio.run(_run())


def test_server_tickets_endpoints(tmp_path: Path):
    cfg = LLMConfig(ollama_host="", data_dir=tmp_path / "data", logs_dir=tmp_path / "logs", llm_server_token="tkn-123")
    with patch("akash_llm.server.get_config", return_value=cfg):
        client = TestClient(app)
        res_post = client.post(
            "/api/tickets",
            headers={"X-LLM-Token": "tkn-123"},
            json={"title": "Wire Sprint Board UI", "domain": "DEV", "priority": "P1"},
        )
        assert res_post.status_code == 200
        tid = res_post.json()["ticket"]["id"]

        res_get = client.get("/api/tickets")
        assert res_get.status_code == 200
        assert any(t["id"] == tid for t in res_get.json()["tickets"])

        res_patch = client.patch(
            f"/api/tickets/{tid}",
            headers={"X-LLM-Token": "tkn-123"},
            json={"status": "DONE", "pytest_verified": True, "test_summary": "passed"},
        )
        assert res_patch.status_code == 200
        assert res_patch.json()["ticket"]["status"] == "DONE"
