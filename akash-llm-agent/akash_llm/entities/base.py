"""Base specialist entity enforcing ground-truth injection, memory isolation, and RBAC tools."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from akash_llm.client import OllamaClient
from akash_llm.coding_agent import AgentActionPlan
from akash_llm.config import LLMConfig, PACKAGE_ROOT
from akash_llm.memory import UnifiedMemoryFabric, load_personal_memory, record_sft_example
from akash_llm.tools.registry import ToolRegistry, build_default_registry

IST = ZoneInfo("Asia/Kolkata")
PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"


@dataclass
class EntityContext:
    """Normalized execution context passed to specialist entities."""

    user_prompt: str
    config: LLMConfig
    client: OllamaClient
    registry: ToolRegistry = field(default_factory=build_default_registry)
    memory_fabric: Optional[UnifiedMemoryFabric] = None
    project_root: Path = PACKAGE_ROOT
    raw_context: Dict[str, Any] = field(default_factory=dict)
    history: List[Dict[str, Any]] = field(default_factory=list)
    domain_reference: str = ""
    extra_action_cues: tuple[str, ...] = ()
    keyword_map: Optional[Dict[tuple[str, ...], str]] = None
    yaml_config_path: Optional[Path] = None
    action_prompt_path: Optional[Path] = None
    chat_prompt_path: Optional[Path] = None
    memory_path: Optional[Path] = None
    sft_path: Optional[Path] = None
    include_raw_logs: bool = False
    memory_loader: Optional[Callable[[], str]] = None
    sft_recorder: Optional[Callable[[str, str, str], None]] = None


@dataclass
class EntityResult:
    """Structured result produced by a specialist entity."""

    domain: str
    plan: AgentActionPlan
    llm_used: bool
    live_state: Dict[str, Any] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)


class BaseEntity:
    """Shared execution lifecycle enforcing Priority-1 LIVE_STATE grounding for all entities."""

    domain: str = "GENERAL"
    prompt_filename: str = "general_system.txt"

    def _read_prompt(self, filename: str, fallback: str = "") -> str:
        path = PROMPTS_DIR / filename
        try:
            if path.exists():
                return path.read_text(encoding="utf-8").strip()
        except OSError:
            pass
        return fallback

    def load_domain_memory(self, ectx: EntityContext) -> str:
        """Load persistent core profile + episodic facts strictly isolated to this entity domain."""
        if ectx.memory_loader is not None:
            core = str(ectx.memory_loader() or "").strip()
        else:
            mpath = ectx.memory_path or ectx.config.memory_path
            core = load_personal_memory(mpath)
        if ectx.memory_fabric is not None:
            facts = ectx.memory_fabric.get_scoped_facts(self.domain, include_global=True, limit=10)
            if facts:
                fact_lines = "\n".join(f"- [{f['scope']}] {f['fact']}" for f in facts)
                scoped = f"Domain Episodic Memory ({self.domain}):\n{fact_lines}"
                return f"{core}\n\n{scoped}".strip() if core else scoped
        return core

    def build_system_prompt(self, ectx: EntityContext) -> str:
        """Combine mandatory base_grounding rules, entity prompt, and scoped memory."""
        base_grounding = self._read_prompt("base_grounding.txt")
        if ectx.chat_prompt_path is not None and ectx.chat_prompt_path.exists():
            domain_prompt = ectx.chat_prompt_path.read_text(encoding="utf-8").strip()
        else:
            domain_prompt = self._read_prompt(self.prompt_filename)
        mem = self.load_domain_memory(ectx)

        sections = [s for s in (base_grounding, domain_prompt) if s]
        if mem:
            sections.append(f"Persistent User Memory ({self.domain} Scope):\n{mem}")
        return "\n\n".join(sections)

    async def build_live_state(self, ectx: EntityContext) -> Dict[str, Any]:
        """Construct compact domain ground truth before prompt assembly."""
        now_utc = datetime.now(timezone.utc)
        return {
            "domain": self.domain,
            "now_utc": now_utc.isoformat(),
            "now_ist": now_utc.astimezone(IST).isoformat(),
        }

    def format_user_prompt(
        self,
        ectx: EntityContext,
        live_state: Dict[str, Any],
        extra_sections: Optional[List[str]] = None,
    ) -> str:
        """Place compact LIVE_STATE at the very top of the user message."""
        parts = [
            "LIVE_STATE (PRIORITY 1 GROUND TRUTH):\n" + json.dumps(live_state, default=str, ensure_ascii=False),
        ]
        if extra_sections:
            parts.extend(s for s in extra_sections if s)
        parts.append(f"User Question: {ectx.user_prompt.strip()}")
        return "\n\n".join(parts)

    def resolve_chat_model(self, ectx: EntityContext) -> str:
        profile = ectx.config.profile_for(self.domain)
        return profile.model or ectx.config.ollama_chat_model or ectx.config.ollama_model

    def record_sft(self, ectx: EntityContext, system_prompt: str, reply: str) -> None:
        if ectx.sft_recorder is not None:
            ectx.sft_recorder(system_prompt, ectx.user_prompt.strip(), reply)
        else:
            record_sft_example(
                system_prompt,
                ectx.user_prompt.strip(),
                reply,
                sft_path=ectx.sft_path or ectx.config.sft_path,
            )

    async def run(self, ectx: EntityContext) -> EntityResult:
        """Execute standard grounded entity Q&A flow."""
        profile = ectx.config.profile_for(self.domain)
        sys_prompt = self.build_system_prompt(ectx)
        live_state = await self.build_live_state(ectx)
        extra = [f"Domain Reference:\n{ectx.domain_reference}"] if ectx.domain_reference else []
        user_msg = self.format_user_prompt(ectx, live_state, extra_sections=extra)

        reply = await ectx.client.ask_text(
            sys_prompt,
            user_msg,
            role=f"{self.domain.lower()}_chat",
            model_override=self.resolve_chat_model(ectx),
            history=ectx.history,
            temperature=profile.temperature,
            num_ctx=profile.num_ctx,
            num_predict=profile.num_predict,
            repeat_penalty=profile.repeat_penalty,
            max_history=profile.history_window,
        )
        if reply:
            self.record_sft(ectx, sys_prompt, reply)
            return EntityResult(
                domain=self.domain,
                plan=AgentActionPlan(reply=reply, mode="answer"),
                llm_used=True,
                live_state=live_state,
            )
        fallback = self.offline_fallback(ectx, live_state)
        return EntityResult(
            domain=self.domain,
            plan=AgentActionPlan(reply=fallback, mode="answer"),
            llm_used=False,
            live_state=live_state,
        )

    def offline_fallback(self, ectx: EntityContext, live_state: Dict[str, Any]) -> str:
        return f"### Offline Ground-Truth Summary ({self.domain})\n```json\n{json.dumps(live_state, indent=2, default=str)}\n```"
