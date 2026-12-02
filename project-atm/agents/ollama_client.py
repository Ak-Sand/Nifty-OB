"""Thin adapter delegating Ollama calls & tracing to standalone akash_llm package."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Type, TypeVar

from pydantic import BaseModel

from akash_llm.client import OllamaClient
from akash_llm.config import LLMConfig, PACKAGE_ROOT
from config.settings import Settings

T = TypeVar("T", bound=BaseModel)
TRACE_PATH: Path = PACKAGE_ROOT / "logs" / "llm_trace.jsonl"


def _to_llm_config(settings: Settings) -> LLMConfig:
    return LLMConfig(
        ollama_host=settings.ollama_host,
        ollama_model=settings.ollama_model,
        ollama_chat_model=settings.ollama_chat_model,
        ollama_num_ctx=settings.ollama_num_ctx,
        ollama_num_predict=settings.ollama_num_predict,
    )


async def ask_json(
    settings: Settings,
    system: str,
    user: str,
    model_cls: Type[T],
    *,
    role: str = "",
    model_override: Optional[str] = None,
) -> Optional[T]:
    client = OllamaClient(_to_llm_config(settings), trace_path=TRACE_PATH)
    return await client.ask_json(system, user, model_cls, role=role, model_override=model_override)


async def ask_text(
    settings: Settings,
    system: str,
    user: str,
    *,
    role: str = "chat_text",
    model_override: Optional[str] = None,
    history: Optional[List[Dict[str, str]]] = None,
    temperature: float = 0.35,
) -> Optional[str]:
    client = OllamaClient(_to_llm_config(settings), trace_path=TRACE_PATH)
    return await client.ask_text(
        system,
        user,
        role=role,
        model_override=model_override,
        history=history,
        temperature=temperature,
    )
