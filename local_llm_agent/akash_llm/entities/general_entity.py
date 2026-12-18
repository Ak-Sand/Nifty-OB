"""GeneralEntity: Chief-of-Staff life operations, fitness/cricket, travel, finance/SIP, and general Q&A."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict

from akash_llm.entities.base import IST, BaseEntity, EntityContext


class GeneralEntity(BaseEntity):
    """Specialist entity for everyday planning, cricket/fitness, travel, and personal finance."""

    domain: str = "GENERAL"
    prompt_filename: str = "general_system.txt"
    react_tool_names: tuple[str, ...] = ("search_memory", "save_memory_fact")

    async def build_live_state(self, ectx: EntityContext) -> Dict[str, Any]:
        now_utc = datetime.now(timezone.utc)
        return {
            "domain": self.domain,
            "now_utc": now_utc.isoformat(),
            "now_ist": now_utc.astimezone(IST).isoformat(),
            "timezone": "Asia/Kolkata",
        }
