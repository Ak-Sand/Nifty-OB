from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from akash_llm.coding_agent import AgentActionPlan
from akash_llm.config import LLMConfig
from akash_llm.server import app


def test_standalone_server_endpoints(tmp_path: Path):
    cfg = LLMConfig(
        llm_server_token="tok-s",
        data_dir=tmp_path / "data",
        logs_dir=tmp_path / "logs",
    )
    with patch("akash_llm.server.get_config", return_value=cfg), \
         patch("akash_llm.server.OLLAMA_APP_DB", tmp_path / "missing_ollama.db"), \
         patch("akash_llm.server.run_personal_assistant", new=AsyncMock(return_value=(AgentActionPlan(reply="Standalone OK", mode="answer"), True, {}))):
        client = TestClient(app)
        assert client.get("/health").json()["ok"] is True

        r_new = client.post("/api/journal/new", headers={"X-LLM-Token": "tok-s"})
        assert r_new.status_code == 200
        sid = r_new.json()["session_id"]

        r_chat = client.post(
            "/api/chat",
            json={"prompt": "hi", "session_id": sid},
            headers={"X-LLM-Token": "tok-s"},
        )
        assert r_chat.status_code == 200
        assert r_chat.json()["reply"] == "Standalone OK"

        r_mem = client.post("/api/memory", json={"note": "Use 16K ctx"}, headers={"X-LLM-Token": "tok-s"})
        assert r_mem.status_code == 200
        assert "Use 16K ctx" in client.get("/api/memory").json()["memory"]
