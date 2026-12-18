"""Hardened local Ollama client with schema enforcement, native ReAct tool-calling loop, retry, and traces."""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple, Type, TypeVar

import httpx
from loguru import logger
from pydantic import BaseModel, ValidationError

from akash_llm.config import LLMConfig

T = TypeVar("T", bound=BaseModel)
ToolExecutor = Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]]

_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\}|\[.*?\])\s*</tool_call>", re.DOTALL)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.DOTALL)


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
    """Trim conversation history and stamp older turns with timestamps to prevent stale-state anchoring."""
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
            prefix = f"[HISTORICAL ASSISTANT TURN @ {stamp or 'earlier'} — BACKGROUND ONLY, VERIFY LIVE_STATE] "
            snippet = prefix + snippet
        elif stamp:
            snippet = f"[USER TURN @ {stamp}] {snippet}"
        formatted.append({"role": role, "content": snippet})
    return formatted


def _extract_tool_objs(obj: Any, valid_names: Optional[set[str]]) -> List[Dict[str, Any]]:
    """Normalize a single JSON dict or JSON array of tool call dicts into structured calls."""
    items = obj if isinstance(obj, list) else [obj]
    extracted: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        nm = item["name"].strip()
        if not nm or (valid_names is not None and nm not in valid_names):
            continue
        args = item.get("arguments")
        if args is None and "arguments" not in item:
            continue
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {}
        extracted.append({"name": nm, "arguments": args if isinstance(args, dict) else {}})
    return extracted


def _parse_tool_calls(
    msg: Dict[str, Any],
    *,
    valid_names: Optional[set[str]] = None,
) -> Tuple[List[Dict[str, Any]], str]:
    """Extract native Ollama tool_calls, <tool_call> tags, or raw/fenced JSON tool-call blocks cleanly."""
    native = msg.get("tool_calls")
    content = str(msg.get("content") or "").strip()
    if isinstance(native, list) and native:
        parsed: List[Dict[str, Any]] = []
        for tc in native:
            fn = tc.get("function") if isinstance(tc, dict) else None
            if not isinstance(fn, dict):
                continue
            name = str(fn.get("name") or "").strip()
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args)
                except json.JSONDecodeError:
                    args = {}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {}
            if name and (valid_names is None or name in valid_names):
                parsed.append({"name": name, "arguments": args})
        if parsed:
            return parsed, content

    if content:
        inline: List[Dict[str, Any]] = []
        for match in _TOOL_CALL_RE.findall(content):
            try:
                inline.extend(_extract_tool_objs(json.loads(match), valid_names))
            except (json.JSONDecodeError, TypeError):
                continue
        if inline:
            cleaned = _TOOL_CALL_RE.sub("", content).strip()
            return inline, cleaned

        # Fallback: qwen2.5-coder sometimes emits fenced ```json {...} ``` or JSON arrays [...]
        candidates = _JSON_FENCE_RE.findall(content)
        stripped = content.strip()
        if not candidates and ((stripped.startswith("{") and stripped.endswith("}")) or (stripped.startswith("[") and stripped.endswith("]"))):
            candidates = [stripped]
        fenced_calls: List[Dict[str, Any]] = []
        for raw_json in candidates:
            try:
                fenced_calls.extend(_extract_tool_objs(json.loads(raw_json), valid_names))
            except (json.JSONDecodeError, TypeError):
                continue
        if fenced_calls:
            cleaned = _JSON_FENCE_RE.sub("", content).strip() if _JSON_FENCE_RE.search(content) else ""
            return fenced_calls, cleaned

    return [], content


class OllamaClient:
    """Reusable async Ollama `/api/chat` client supporting schema JSON and native multi-turn ReAct tool loops."""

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
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_executor: Optional[ToolExecutor] = None,
        max_steps: int = 6,
        required_tools: Optional[Sequence[str]] = None,
    ) -> Optional[str]:
        """Run single-shot or multi-turn ReAct tool-calling inference with mandatory pre-condition enforcement."""
        if not self.config.ollama_host:
            return None
        model = model_override or self.config.ollama_chat_model or self.config.ollama_model
        url = f"{self.config.ollama_host.rstrip('/')}/api/chat"
        window = max_history if max_history is not None else self.config.history_window

        messages: List[Dict[str, Any]] = [{"role": "system", "content": system}]
        messages.extend(format_history_messages(history, max_turns=window))
        messages.append({"role": "user", "content": user})

        use_tools = bool(tools and tool_executor is not None)
        valid_names = {
            str((t.get("function") or {}).get("name") or "")
            for t in (tools or [])
            if isinstance(t, dict)
        } - {""}
        required_list = [r for r in (required_tools or ()) if r in valid_names] if use_tools else []
        executed_names: set[str] = set()
        steps_limit = max(1, max_steps) if use_tools else 1
        t0 = time.monotonic()
        raw_content = ""
        status_code = None
        err_txt = ""
        tool_events: List[Dict[str, Any]] = []
        seen_calls: Dict[str, str] = {}

        async def _run_and_record(step_idx: int, name: str, arguments: Dict[str, Any]) -> str:
            call_key = f"{name}::{json.dumps(arguments, sort_keys=True, default=str)}"
            t_start = time.monotonic()
            if call_key in seen_calls:
                tool_str = json.dumps(
                    {
                        "deduplicated": True,
                        "note": "Identical tool call already ran this turn; synthesize your final answer now.",
                        "previous_output": seen_calls[call_key][:1500],
                    },
                    ensure_ascii=False,
                )
            else:
                try:
                    tool_out = await tool_executor(name, arguments)  # type: ignore[misc]
                except Exception as exc:
                    tool_out = {"ok": False, "error": str(exc)}
                tool_str = json.dumps(tool_out, default=str, ensure_ascii=False)[:6000]
                seen_calls[call_key] = tool_str
            executed_names.add(name)
            tool_events.append(
                {
                    "step": step_idx,
                    "tool": name,
                    "args": arguments,
                    "latency_ms": round((time.monotonic() - t_start) * 1000, 1),
                    "output_preview": tool_str[:400],
                }
            )
            return tool_str

        try:
            # Tool-Before-Thought gate: pre-execute mandatory live grounding tools before LLM thinks
            if use_tools and required_list:
                pre_calls = [{"function": {"name": rn, "arguments": {}}} for rn in required_list]
                messages.append({"role": "assistant", "content": "", "tool_calls": pre_calls})
                for rn in required_list:
                    out_str = await _run_and_record(0, rn, {})
                    messages.append({"role": "tool", "content": out_str})

            for step in range(steps_limit):
                payload: Dict[str, Any] = {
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
                if use_tools and step < steps_limit - 1:
                    payload["tools"] = tools

                resp = await self._post_with_retry(url, payload, retries=1)
                status_code = resp.status_code
                if resp.status_code >= 400:
                    err_txt = resp.text[:300]
                    logger.warning("Ollama chat HTTP {}: {}", resp.status_code, err_txt)
                    return None

                msg = resp.json().get("message") or {}
                calls, text_body = _parse_tool_calls(msg, valid_names=valid_names if use_tools else None)
                if use_tools and calls and step < steps_limit - 1:
                    messages.append(
                        {
                            "role": "assistant",
                            "content": text_body,
                            "tool_calls": [{"function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls],
                        }
                    )
                    for call in calls:
                        tool_str = await _run_and_record(step + 1, call["name"], call["arguments"])
                        messages.append({"role": "tool", "content": tool_str})
                    continue

                # Second guard: block ungrounded prose if a required tool somehow did not run
                missing_req = [rn for rn in required_list if rn not in executed_names]
                if use_tools and missing_req and step < steps_limit - 1:
                    messages.append(
                        {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{"function": {"name": rn, "arguments": {}}} for rn in missing_req],
                        }
                    )
                    for rn in missing_req:
                        tool_str = await _run_and_record(step + 1, rn, {})
                        messages.append({"role": "tool", "content": tool_str})
                    continue

                raw_content = text_body
                if raw_content:
                    logger.info("Ollama chat OK via {} ({} chars, {} tool call(s))", model, len(raw_content), len(tool_events))
                return raw_content or None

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
                    "tool_calls": tool_events,
                    "system_prompt": system,
                    "user_prompt": user,
                    "raw_response": raw_content,
                    "error": err_txt,
                },
            )

    async def run_tool_loop(
        self,
        system: str,
        user: str,
        *,
        tools: List[Dict[str, Any]],
        tool_executor: ToolExecutor,
        role: str = "tool_loop",
        model_override: Optional[str] = None,
        history: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.20,
        num_ctx: Optional[int] = None,
        num_predict: Optional[int] = None,
        repeat_penalty: Optional[float] = None,
        max_history: Optional[int] = None,
        max_steps: int = 6,
    ) -> Optional[str]:
        """Explicit alias running native multi-step ReAct tool calling via ask_text."""
        return await self.ask_text(
            system,
            user,
            role=role,
            model_override=model_override,
            history=history,
            temperature=temperature,
            num_ctx=num_ctx,
            num_predict=num_predict,
            repeat_penalty=repeat_penalty,
            max_history=max_history,
            tools=tools,
            tool_executor=tool_executor,
            max_steps=max_steps,
        )
