"""DevEntity: Principal Data & Software Engineer wired cleanly to coding_agent and code_tools."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict

from akash_llm.coding_agent import AgentActionPlan, select_relevant_files
from akash_llm.entities.base import IST, BaseEntity, EntityContext, EntityResult

DEV_ACTION_CUES = (
    "set ",
    "change ",
    "update ",
    "modify ",
    "edit ",
    "fix ",
    "add ",
    "remove ",
    "refactor ",
    "configure ",
    ".py",
    ".yaml",
    ".txt",
    "code edit",
    "prompt ",
)


def is_dev_action_prompt(prompt: str, extra_cues: tuple[str, ...] = ()) -> bool:
    q = prompt.lower()
    return any(c in q for c in (DEV_ACTION_CUES + extra_cues))


class DevEntity(BaseEntity):
    """Specialist entity for Python, SQL, Snowflake, Databricks, FastAPI, Git, and test-gated edits."""

    domain: str = "DEV"
    prompt_filename: str = "dev_system.txt"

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

            extra_parts: list[str] = []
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
                return EntityResult(domain=self.domain, plan=plan, llm_used=True, live_state=live_state)

        sys_prompt = self.build_system_prompt(ectx)
        extra_sections: list[str] = []
        if ectx.domain_reference:
            extra_sections.append(f"Domain Reference:\n{ectx.domain_reference}")
        if loaded_files:
            extra_sections.append("Loaded File Contents:\n" + json.dumps(loaded_files, ensure_ascii=False))
        user_msg = self.format_user_prompt(ectx, live_state, extra_sections=extra_sections)

        reply = await ectx.client.ask_text(
            sys_prompt,
            user_msg,
            role="dev_chat",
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
        return EntityResult(
            domain=self.domain,
            plan=AgentActionPlan(reply=self.offline_fallback(ectx, live_state), mode="answer"),
            llm_used=False,
            live_state=live_state,
        )
