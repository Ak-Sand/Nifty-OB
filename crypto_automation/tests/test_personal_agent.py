import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agents.dashboard_agent import run_dashboard_agent
from config.settings import get_settings
from memory.personal_memory import append_personal_note, load_personal_memory, record_sft_example


def test_personal_memory_and_sft_dataset(tmp_path: Path):
    mem_file = tmp_path / "personal_memory.md"
    sft_file = tmp_path / "sft.jsonl"

    line = append_personal_note("Prefer weekly Friday spreads", memory_path=mem_file)
    assert "Prefer weekly Friday spreads" in line
    loaded = load_personal_memory(memory_path=mem_file)
    assert "Prefer weekly Friday spreads" in loaded

    record_sft_example("SYS", "USR", "### Answer\n- Point 1", sft_path=sft_file)
    rows = sft_file.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1
    obj = json.loads(rows[0])
    assert [m["role"] for m in obj["messages"]] == ["system", "user", "assistant"]


def test_dashboard_agent_remember_and_markdown_qa(tmp_path: Path):
    async def _run():
        mem_file = tmp_path / "mem.md"
        sft_file = tmp_path / "sft.jsonl"
        settings = get_settings().model_copy(update={"ollama_chat_model": "llama3.1"})

        with patch("akash_llm.assistant.append_personal_note", side_effect=lambda *a, **kw: append_personal_note(*a, **{**kw, "memory_path": mem_file})), \
             patch("akash_llm.assistant.load_personal_memory", side_effect=lambda *a, **kw: load_personal_memory(*a, **{**kw, "memory_path": mem_file})), \
             patch("akash_llm.assistant.record_sft_example", side_effect=lambda *a, **kw: record_sft_example(*a, **{**kw, "sft_path": sft_file})):
            # 1) Remember command saves note
            p1, _, _ = await run_dashboard_agent("Remember that I trade 1 lot max on Mondays", {"equity": 17.94}, settings)
            assert "Saved to Personal Memory" in p1.reply
            assert "1 lot max on Mondays" in mem_file.read_text(encoding="utf-8")

            # 2) Analytical Q&A routes to ask_text with ollama_chat_model & logs SFT
            mock_ask_text = AsyncMock(return_value="### Shock Blackout\n- Pauses entries around funding.")
            with patch("akash_llm.client.OllamaClient.ask_text", mock_ask_text):
                p2, used, _ = await run_dashboard_agent("What is shock blackout?", {"equity": 17.94}, settings)
                assert used is True
                assert p2.mode == "answer"
                assert "### Shock Blackout" in p2.reply
                assert mock_ask_text.call_args.kwargs["model_override"] == "llama3.1"
                assert sft_file.exists()

    asyncio.run(_run())
