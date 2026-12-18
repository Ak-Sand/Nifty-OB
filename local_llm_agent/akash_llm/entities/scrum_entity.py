"""ScrumMasterEntity: sprint backlog orchestration, Kanban tickets, and pytest-gated DONE transitions."""

from __future__ import annotations

import json
from typing import Any, Dict

from akash_llm.entities.base import BaseEntity, EntityContext


class ScrumMasterEntity(BaseEntity):
    """Specialist entity managing sprint Kanban board and pytest-enforced DONE quality gates."""

    domain: str = "SCRUM"
    prompt_filename: str = "scrum_system.txt"
    react_tool_names: tuple[str, ...] = (
        "list_tickets",
        "create_ticket",
        "update_ticket_status",
        "run_tests",
    )

    async def build_live_state(self, ectx: EntityContext) -> Dict[str, Any]:
        base = await super().build_live_state(ectx)
        board = ectx.registry.invoke(
            self.domain,
            "list_tickets",
            tickets_path=ectx.config.tickets_path,
            backlog_path=ectx.config.backlog_path,
        )
        base.update(
            {
                "sprint_summary": board.get("summary") or {},
                "recent_tickets": [
                    {k: t.get(k) for k in ("id", "title", "domain", "priority", "status", "pytest_verified")}
                    for t in (board.get("tickets") or [])[:12]
                ],
            }
        )
        return base

    def offline_fallback(self, ectx: EntityContext, live_state: Dict[str, Any]) -> str:
        s = live_state.get("sprint_summary") or {}
        tickets = live_state.get("recent_tickets") or []
        lines = [
            "### Sprint Board Summary",
            f"- Completion: **{s.get('completion_pct', 0)}%** | Counts: `{json.dumps(s.get('counts', {}))}`",
        ]
        for t in tickets:
            lines.append(f"- `{t.get('id')}` [{t.get('status')}][{t.get('domain')}] {t.get('title')}")
        return "\n".join(lines)
