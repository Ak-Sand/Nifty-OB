# Akash LLM Agent

Standalone, reusable local Ollama AI agent, personal memory store, daily chat journal (with two-way Ollama Desktop App sync), raw prompt/response tracer, and test-gated coding agent.

## Use as a Python Package (from any project)

```bash
pip install -e /Users/akash/Documents/Nifty-OB/akash-llm-agent
```

```python
from pathlib import Path
from akash_llm import LLMConfig, OllamaClient, run_personal_assistant

cfg = LLMConfig(ollama_model="qwen2.5-coder", ollama_chat_model="llama3.1")
client = OllamaClient(cfg)
plan, llm_used, _ = await run_personal_assistant(
    "Explain why we keep defined-risk spreads",
    client=client,
    project_root=Path("/path/to/your/project"),
)
```

## Run as a Standalone HTTP API + UI Server

```bash
uvicorn akash_llm.server:app --host 127.0.0.1 --port 8790
```

- Web UI: `http://127.0.0.1:8790`
- Endpoints: `GET /health`, `GET/POST /api/memory`, `GET /api/journal`, `POST /api/journal/new`, `POST /api/chat`, `GET /api/traces`

## Build Personal Model in Ollama Desktop App

```bash
ollama create akash-agent -f Modelfile.akash-agent
```
