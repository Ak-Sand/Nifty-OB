"""Hardened local Ollama client with schema enforcement, retry, history hygiene, and trace logging."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Type, TypeVar

import httpx
from loguru import logger
from pydantic import BaseModel, ValidationError

from akash_llm.config import LLMConfig

T = TypeVar("T", bound=BaseModel)


def append_trace(trace_path: Path, record: dict) -> None:
    """Append a single JSONL trace record to disk without crashing callers on I/O errors."""
    try:
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        with trace_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_traces(trace_path: Path, limit: int = 20) -> List[dict]:
    """Read the most recent trace records in reverse chronological order."""
    if not trace_path.exists():
        return []
    lines = trace_path.read_text(encoding="utf-8").splitlines()[-max(1, min(limit, 200)) :]
    out: List[dict] = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    return out


def format_history_messages(
    history: Optional[List[Dict[str, Any]]],
    *,
    max_turns: int = 4,
    max_chars_per_turn: int = 1200,
) -> List[Dict[str, str]]:
    """Trim conversation history and stamp older turns with timestamps to avoid stale-state anchoring."""
    if not history or max_turns <= 0:
        return []
    trimmed = history[-max_turns:]
    formatted: List[Dict[str, str]] = []
    for item in trimmed:
        role_raw = str(item.get("role") or "").strip().lower()
        role = "user" if role_raw == "user" else "assistant"
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        snippet = content[:max_chars_per_turn]
        stamp = str(item.get("created_at") or item.get("ts") or "").strip()
        if role == "assistant":
            prefix = f"[HISTORICAL ASSISTANT TURN @ {stamp or 'earlier'} — MAY BE OUTDATED] "
            snippet = prefix + snippet
        elif stamp:
            snippet = f"[USER TURN @ {stamp}] {snippet}"
        formatted.append({"role": role, "content": snippet})
    return formatted


class OllamaClient:
    """Reusable async Ollama `/api/chat` client with timeout, retry, and full JSONL trace logging."""

    def __init__(self, config: Optional[LLMConfig] = None, trace_path: Optional[Path] = None):
        self.config = config or LLMConfig()
        self.trace_path = trace_path or self.config.trace_path

    async def _post_with_retry(self, url: str, payload: Dict[str, Any], *, retries: int = 1) -> httpx.Response:
        timeout = float(getattr(self.config, "ollama_timeout_seconds", 120.0) or 120.0)
        last_exc: Optional[Exception] = None
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt in range(retries + 1):
                try:
                    return await client.post(url, json=payload)
                except (httpx.HTTPError, OSError) as exc:
                    last_exc = exc
                    if attempt < retries:
                        await asyncio.sleep(0.6 * (attempt + 1))
                        continue
                    raise
        assert last_exc is not None
        raise last_exc

    async def ask_json(
        self,
        system: str,
        user: str,
        model_cls: Type[T],
        *,
        role: str = "",
        model_override: Optional[str] = None,
        temperature: float = 0.15,
        num_ctx: Optional[int] = None,
        num_predict: Optional[int] = None,
        repeat_penalty: Optional[float] = None,
    ) -> Optional[T]:
        """Request schema-constrained JSON output validated into a Pydantic model."""
        if not self.config.ollama_host:
            logger.warning("OLLAMA_HOST empty — skip LLM")
            return None
        model = model_override or self.config.ollama_model
        url = f"{self.config.ollama_host.rstrip('/')}/api/chat"
        payload = {
            "model": model,
            "stream": False,
            "format": model_cls.model_json_schema(),
            "options": {
                "temperature": temperature,
                "num_ctx": num_ctx or self.config.ollama_num_ctx,
                "num_predict": num_predict or self.config.ollama_num_predict,
                "repeat_penalty": repeat_penalty if repeat_penalty is not None else self.config.ollama_repeat_penalty,
            },
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        t0 = time.monotonic()
        raw_content = ""
        status_code = None
        err_txt = ""
        try:
            resp = await self._post_with_retry(url, payload, retries=1)
            status_code = resp.status_code
            if resp.status_code >= 400:
                err_txt = resp.text[:300]
                logger.warning("Ollama HTTP {}: {}", resp.status_code, err_txt)
                return None
            raw_content = resp.json().get("message", {}).get("content", "{}")
            data = json.loads(raw_content)
            parsed = model_cls.model_validate(data)
            logger.info("Ollama {} OK via {}", model_cls.__name__, model)
            return parsed
        except (httpx.HTTPError, json.JSONDecodeError, ValidationError, OSError) as exc:
            err_txt = repr(exc)
            logger.warning("Ollama ask_json failed: {!r}", exc)
            return None
        finally:
            append_trace(
                self.trace_path,
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "role": role or model_cls.__name__,
                    "model": model,
                    "status": status_code,
                    "latency_ms": round((time.monotonic() - t0) * 1000, 1),
                    "system_prompt": system,
                    "user_prompt": user,
                    "raw_response": raw_content,
                    "error": err_txt,
                },
            )

    async def ask_text(
        self,
        system: str,
        user: str,
        *,
        role: str = "chat_text",
        model_override: Optional[str] = None,
        history: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.25,
        num_ctx: Optional[int] = None,
        num_predict: Optional[int] = None,
        repeat_penalty: Optional[float] = None,
        max_history: Optional[int] = None,
    ) -> Optional[str]:
        """Request conversational text with trimmed, timestamped history and full trace logging."""
        if not self.config.ollama_host:
            return None
        model = model_override or self.config.ollama_chat_model or self.config.ollama_model
        url = f"{self.config.ollama_host.rstrip('/')}/api/chat"
        window = max_history if max_history is not None else self.config.history_window

        messages: List[Dict[str, str]] = [{"role": "system", "content": system}]
        messages.extend(format_history_messages(history, max_turns=window))
        messages.append({"role": "user", "content": user})

        payload = {
            "model": model,
            "stream": False,
            "options": {
                "temperature": temperature,
                "num_ctx": num_ctx or self.config.ollama_num_ctx,
                "num_predict": num_predict or self.config.ollama_num_predict,
                "repeat_penalty": repeat_penalty if repeat_penalty is not None else self.config.ollama_repeat_penalty,
            },
            "messages": messages,
        }
        t0 = time.monotonic()
        raw_content = ""
        status_code = None
        err_txt = ""
        try:
            resp = await self._post_with_retry(url, payload, retries=1)
            status_code = resp.status_code
            if resp.status_code >= 400:
                err_txt = resp.text[:300]
                logger.warning("Ollama chat HTTP {}: {}", resp.status_code, err_txt)
                return None
            raw_content = str(resp.json().get("message", {}).get("content", "")).strip()
            if raw_content:
                logger.info("Ollama chat OK via {} ({} chars)", model, len(raw_content))
            return raw_content or None
        except (httpx.HTTPError, ValueError, OSError) as exc:
            err_txt = repr(exc)
            logger.warning("Ollama ask_text failed: {!r}", exc)
            return None
        finally:
            append_trace(
                self.trace_path,
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "role": role,
                    "model": model,
                    "status": status_code,
                    "latency_ms": round((time.monotonic() - t0) * 1000, 1),
                    "system_prompt": system,
                    "user_prompt": user,
                    "raw_response": raw_content,
                    "error": err_txt,
                },
            )
