import asyncio
import json
from pathlib import Path
from unittest.mock import patch

from pydantic import BaseModel

from akash_llm.client import OllamaClient, read_traces
from akash_llm.config import LLMConfig
from akash_llm.memory import append_personal_note, load_personal_memory, record_sft_example


class _MiniOut(BaseModel):
    reply: str


def test_memory_and_sft(tmp_path: Path):
    mem = tmp_path / "mem.md"
    sft = tmp_path / "sft.jsonl"
    append_personal_note("Prefer tight spreads", memory_path=mem)
    assert "Prefer tight spreads" in load_personal_memory(mem)
    record_sft_example("SYS", "USR", "ANS", sft_path=sft)
    rows = sft.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1 and json.loads(rows[0])["messages"][2]["content"] == "ANS"


def test_ollama_client_trace(tmp_path: Path):
    async def _run():
        cfg = LLMConfig(ollama_host="http://localhost:11434", data_dir=tmp_path, logs_dir=tmp_path)
        client = OllamaClient(cfg)

        fake_resp = type(
            "Resp",
            (),
            {"status_code": 200, "json": lambda self: {"message": {"content": json.dumps({"reply": "ok"})}}},
        )()

        class _MockHttpx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                pass

            async def post(self, *a, **kw):
                return fake_resp

        with patch("akash_llm.client.httpx.AsyncClient", return_value=_MockHttpx()):
            res = await client.ask_json("S", "U", _MiniOut, role="unit")
            assert res is not None and res.reply == "ok"

        traces = read_traces(cfg.trace_path)
        assert len(traces) == 1 and traces[0]["role"] == "unit"

    asyncio.run(_run())
