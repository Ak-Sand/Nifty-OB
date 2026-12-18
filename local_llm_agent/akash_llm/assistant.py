"""Unified Akash OS assistant facade routing through ChiefOfStaffRouter & domain entities."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from akash_llm.client import OllamaClient
from akash_llm.coding_agent import AgentActionPlan
from akash_llm.config import LLMConfig, PACKAGE_ROOT
from akash_llm.entities.base import EntityContext
from akash_llm.memory import (
    UnifiedMemoryFabric,
    append_personal_note,
    infer_memory_scope,
    load_personal_memory,
    record_sft_example,
)
from akash_llm.router import ChiefOfStaffRouter
from akash_llm.tools.registry import build_default_registry

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


async def run_personal_assistant(
    user_prompt: str,
    *,
    client: Optional[OllamaClient] = None,
    config: Optional[LLMConfig] = None,
    project_root: Optional[Path] = None,
    context: Optional[Dict[str, Any]] = None,
    history: Optional[List[Dict[str, Any]]] = None,
    domain_reference: str = "",
    extra_action_cues: tuple[str, ...] = (),
    keyword_map: Optional[Dict[tuple[str, ...], str]] = None,
    yaml_config_path: Optional[Path] = None,
    chat_prompt_path: Optional[Path] = None,
    action_prompt_path: Optional[Path] = None,
    memory_path: Optional[Path] = None,
    sft_path: Optional[Path] = None,
    use_llm_router: bool = False,
) -> Tuple[AgentActionPlan, bool, Dict[str, Any]]:
    """Route incoming prompt through ChiefOfStaffRouter into isolated Akash OS specialist entities."""
    cfg = config or (client.config if client else LLMConfig())
    llm = client or OllamaClient(cfg)
    mem_file = memory_path or cfg.memory_path
    sft_file = sft_path or cfg.sft_path
    fabric = UnifiedMemoryFabric(memory_path=mem_file, db_path=cfg.journal_db_path)
    q_strip = user_prompt.strip()

    if q_strip.lower().startswith("remember"):
        note = q_strip.split(" ", 1)[1].strip() if " " in q_strip else ""
        if note.lower().startswith("that "):
            note = note[5:].strip()
        if note:
            saved = append_personal_note(note, memory_path=mem_file)
            scope = infer_memory_scope(note)
            fabric.add_scoped_fact(note, scope=scope, source="remember_command")
            return (
                AgentActionPlan(
                    reply=f"### Saved to Personal Memory ({scope})\n- {saved}\n\nI'll apply this across all future sessions and projects.",
                    mode="answer",
                ),
                False,
                {"entity": scope, "entities": [scope], "route_reason": "Memory persistence command"},
            )

    ectx = EntityContext(
        user_prompt=q_strip,
        config=cfg,
        client=llm,
        registry=build_default_registry(),
        memory_fabric=fabric,
        project_root=project_root or PACKAGE_ROOT,
        raw_context=context or {},
        history=history or [],
        domain_reference=domain_reference,
        extra_action_cues=extra_action_cues,
        keyword_map=keyword_map,
        yaml_config_path=yaml_config_path,
        action_prompt_path=action_prompt_path,
        chat_prompt_path=chat_prompt_path,
        memory_path=mem_file,
        sft_path=sft_file,
        memory_loader=lambda: load_personal_memory(memory_path=mem_file),
        sft_recorder=lambda sys_p, usr_p, rep: record_sft_example(sys_p, usr_p, rep, sft_path=sft_file),
    )

    router = ChiefOfStaffRouter()
    decision, result = await router.dispatch(ectx, use_llm_router=use_llm_router)
    meta: Dict[str, Any] = {
        "entity": result.domain,
        "entities": list(decision.entities),
        "primary_entity": decision.primary_entity,
        "route_reason": decision.reason,
        "live_state": result.live_state,
        "tools_used": result.metadata.get("tools_used", []),
        "proposed_actions": result.metadata.get("proposed_actions", []),
        "trading_state": result.metadata.get("trading_state"),
    }
    return result.plan, result.llm_used, meta
