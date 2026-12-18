"""DevEntity: Principal Data & Software Engineer with ReAct repo tools and self-correcting patch validation."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List

from akash_llm.coding_agent import AgentActionPlan, resolve_safe_path, select_relevant_files
from akash_llm.entities.base import IST, BaseEntity, EntityContext, EntityResult

DEV_ACTION_CUES = (
    "set",
    "change",
    "update",
    "modify",
    "edit",
    "fix",
    "add",
    "remove",
    "refactor",
    "configure",
    "code edit",
    "prompt",
)

DEV_EXT_CUES = (".py", ".yaml", ".txt", ".json")


def is_dev_action_prompt(prompt: str, extra_cues: tuple[str, ...] = ()) -> bool:
    """Match whole-word code/config edit cues so words like 'credit' or 'exchange' never false-trigger."""
    q = prompt.lower()
    if any(ext in q for ext in DEV_EXT_CUES):
        return True
    for cue in DEV_ACTION_CUES + extra_cues:
        clean = cue.strip()
        if not clean:
            continue
        if re.search(rf"\b{re.escape(clean)}\b", q):
            return True
    return False


class DevEntity(BaseEntity):
    """Specialist entity for Python, SQL, Snowflake, Databricks, FastAPI, Git, and self-correcting edits."""

    domain: str = "DEV"
    prompt_filename: str = "dev_system.txt"
    react_tool_names: tuple[str, ...] = (
        "list_repo_files",
        "read_project_file",
        "search_code",
        "git_status_diff",
        "run_tests",
    )

    async def build_live_state(self, ectx: EntityContext) -> Dict[str, Any]:
        now_utc = datetime.now(timezone.utc)
        all_files = ectx.registry.invoke(self.domain, "list_repo_files", ectx.project_root, limit=80)
        rel_files = select_relevant_files(ectx.user_prompt, all_files, keyword_map=ectx.keyword_map, limit=3)
        return {
            "domain": self.domain,
            "now_utc": now_utc.isoformat(),
            "now_ist": now_utc.astimezone(IST).isoformat(),
            "project_root": ectx.project_root.name,
            "editable_file_count": len(all_files),
            "relevant_files": rel_files,
        }

    def _validate_plan_targets(self, ectx: EntityContext, plan: AgentActionPlan) -> str:
        """Verify planned edits locate cleanly before handing to test-gated patch applicator."""
        if plan.mode not in ("code_edit", "prompt_update") or not plan.target_file:
            return ""
        safe = resolve_safe_path(ectx.project_root, plan.target_file)
        if safe is None or not safe.exists():
            return f"target_file '{plan.target_file}' does not exist inside {ectx.project_root.name}"
        content = safe.read_text(encoding="utf-8", errors="replace")
        for idx, edit in enumerate(plan.edits):
            if not edit.target or edit.target not in content:
                return f"Edit #{idx + 1} target snippet not found verbatim in '{plan.target_file}'"
        return ""

    async def run(self, ectx: EntityContext) -> EntityResult:
        live_state = await self.build_live_state(ectx)
        profile = ectx.config.profile_for(self.domain)
        all_files = ectx.registry.invoke(self.domain, "list_repo_files", ectx.project_root, limit=120)
        rel_files = live_state.get("relevant_files") or []

        loaded_files: Dict[str, str] = {}
        for rel in rel_files:
            res = ectx.registry.invoke(self.domain, "read_project_file", ectx.project_root, rel, max_chars=8000)
            if res.get("ok"):
                loaded_files[rel] = res["content"]

        if is_dev_action_prompt(ectx.user_prompt, ectx.extra_action_cues):
            action_prompt = self._read_prompt("code_action.txt")
            if ectx.action_prompt_path is not None and ectx.action_prompt_path.exists():
                action_prompt = ectx.action_prompt_path.read_text(encoding="utf-8").strip()
            base_grounding = self._read_prompt("base_grounding.txt")
            mem = self.load_domain_memory(ectx)
            sys_prompt = "\n\n".join(s for s in (base_grounding, action_prompt, mem) if s)

            extra_parts: List[str] = []
            if ectx.yaml_config_path and ectx.yaml_config_path.exists():
                extra_parts.append(f"Current {ectx.yaml_config_path.name}:\n" + ectx.yaml_config_path.read_text(encoding="utf-8"))
            if all_files:
                extra_parts.append("Editable Project Files:\n" + ", ".join(all_files[:60]))
            if loaded_files:
                extra_parts.append("Loaded File Contents:\n" + json.dumps(loaded_files, ensure_ascii=False))
            user_msg = self.format_user_prompt(ectx, live_state, extra_sections=extra_parts)

            plan = await ectx.client.ask_json(
                sys_prompt,
                user_msg,
                AgentActionPlan,
                role="dev_action",
                model_override=ectx.config.ollama_model,
                temperature=profile.temperature,
                num_ctx=profile.num_ctx,
                num_predict=profile.num_predict,
                repeat_penalty=profile.repeat_penalty,
            )
            if plan is not None:
                # Self-correction retry if LLM emitted a non-matching edit target
                err = self._validate_plan_targets(ectx, plan)
                if err and plan.target_file:
                    fresh = ectx.registry.invoke(self.domain, "read_project_file", ectx.project_root, plan.target_file, max_chars=8000)
                    retry_ctx = (
                        f"{user_msg}\n\nPrevious edit validation failed: {err}\n"
                        f"Actual contents of {plan.target_file}:\n{fresh.get('content', '')}\n"
                        "Retry with an exact matching substring."
                    )
                    corrected = await ectx.client.ask_json(
                        sys_prompt,
                        retry_ctx,
                        AgentActionPlan,
                        role="dev_action_retry",
                        model_override=ectx.config.ollama_model,
                        temperature=profile.temperature,
                        num_ctx=profile.num_ctx,
                        num_predict=profile.num_predict,
                        repeat_penalty=profile.repeat_penalty,
                    )
                    if corrected is not None:
                        plan = corrected
                return EntityResult(domain=self.domain, plan=plan, llm_used=True, live_state=live_state)

        sys_prompt = self.build_system_prompt(ectx)
        extra_sections: List[str] = []
        if ectx.domain_reference:
            extra_sections.append(f"Domain Reference:\n{ectx.domain_reference}")
        if loaded_files:
            extra_sections.append("Loaded File Contents:\n" + json.dumps(loaded_files, ensure_ascii=False))
        user_msg = self.format_user_prompt(ectx, live_state, extra_sections=extra_sections)

        meta_sink: Dict[str, Any] = {}
        schemas = self.tool_schemas(ectx)
        executor = self.make_tool_executor(ectx, meta_sink)

        ask_kwargs: Dict[str, Any] = {
            "role": "dev_chat",
            "model_override": self.resolve_chat_model(ectx),
            "history": ectx.history,
            "temperature": profile.temperature,
            "num_ctx": profile.num_ctx,
            "num_predict": profile.num_predict,
            "repeat_penalty": profile.repeat_penalty,
            "max_history": profile.history_window,
        }
        if schemas and executor is not None:
            ask_kwargs["tools"] = schemas
            ask_kwargs["tool_executor"] = executor
            ask_kwargs["max_steps"] = int(getattr(ectx.config, "max_tool_steps", 6) or 6)

        reply = await ectx.client.ask_text(sys_prompt, user_msg, **ask_kwargs)
        if reply:
            self.record_sft(ectx, sys_prompt, reply)
            return EntityResult(
                domain=self.domain,
                plan=AgentActionPlan(reply=reply, mode="answer"),
                llm_used=True,
                live_state=live_state,
                metadata=meta_sink,
            )
        return EntityResult(
            domain=self.domain,
            plan=AgentActionPlan(reply=self.offline_fallback(ectx, live_state), mode="answer"),
            llm_used=False,
            live_state=live_state,
            metadata=meta_sink,
        )
