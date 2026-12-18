"""Role-Based Tool Registry with JSON Schemas for native Ollama ReAct tool calling."""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Set

from akash_llm.memory import UnifiedMemoryFabric
from akash_llm.tools.astro_tools import compute_birth_and_current_transits, compute_vedic_chart
from akash_llm.tools.code_tools import (
    apply_code_patch,
    apply_yaml_patch,
    git_status_diff,
    list_repo_files,
    read_project_file,
    run_tests,
    search_code,
)
from akash_llm.tools.desk_tools import (
    build_compact_live_state,
    fetch_atm_desk_state,
    propose_order_action,
    query_trade_db,
    tail_service_logs,
    verify_live_exchange_positions,
)
from akash_llm.tools.ticket_tools import create_ticket, list_tickets, update_ticket_status

ENTITY_ALLOWED_TOOLS: Dict[str, Set[str]] = {
    "TRADING": {
        "fetch_atm_desk_state",
        "build_compact_live_state",
        "verify_live_exchange_positions",
        "tail_service_logs",
        "query_trade_db",
        "propose_order_action",
    },
    "DEV": {
        "list_repo_files",
        "read_project_file",
        "search_code",
        "git_status_diff",
        "apply_code_patch",
        "apply_yaml_patch",
        "run_tests",
    },
    "ASTRO": {
        "compute_vedic_chart",
        "compute_birth_and_current_transits",
    },
    "GENERAL": {
        "search_memory",
        "save_memory_fact",
    },
    "SCRUM": {
        "list_tickets",
        "create_ticket",
        "update_ticket_status",
        "run_tests",
    },
}


@dataclass(frozen=True)
class ToolSpec:
    """Descriptor for an isolated tool registered under Akash OS with Ollama JSON Schema."""

    name: str
    description: str
    fn: Callable[..., Any]
    parameters: Dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}, "required": []})

    def to_ollama_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    """Role-Based Access Control (RBAC) registry preventing cross-domain tool leaks."""

    def __init__(self, allowed_map: Dict[str, Iterable[str]] | None = None):
        self._tools: Dict[str, ToolSpec] = {}
        self._allowed: Dict[str, Set[str]] = {
            k.upper(): set(v) for k, v in (allowed_map or ENTITY_ALLOWED_TOOLS).items()
        }

    def register(
        self,
        name: str,
        fn: Callable[..., Any],
        description: str = "",
        parameters: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._tools[name] = ToolSpec(
            name=name,
            description=description,
            fn=fn,
            parameters=parameters or {"type": "object", "properties": {}, "required": []},
        )

    def allowed_for(self, entity_domain: str) -> List[str]:
        return sorted(self._allowed.get(entity_domain.upper(), set()))

    def ollama_schemas_for(self, entity_domain: str, *, include_names: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
        """Export Ollama-compatible function schemas strictly scoped to this entity."""
        allowed = self._allowed.get(entity_domain.upper(), set())
        filter_set = set(include_names) if include_names is not None else allowed
        out: List[Dict[str, Any]] = []
        for name in sorted(allowed & filter_set):
            spec = self._tools.get(name)
            if spec is not None:
                out.append(spec.to_ollama_schema())
        return out

    def can_call(self, entity_domain: str, tool_name: str) -> bool:
        return tool_name in self._allowed.get(entity_domain.upper(), set()) and tool_name in self._tools

    def invoke(self, entity_domain: str, tool_name: str, *args: Any, **kwargs: Any) -> Any:
        if not self.can_call(entity_domain, tool_name):
            raise PermissionError(f"Entity '{entity_domain}' is not authorized to invoke tool '{tool_name}'.")
        return self._tools[tool_name].fn(*args, **kwargs)

    async def invoke_async(self, entity_domain: str, tool_name: str, *args: Any, **kwargs: Any) -> Any:
        res = self.invoke(entity_domain, tool_name, *args, **kwargs)
        if inspect.isawaitable(res):
            return await res
        return res


def build_default_registry(*, memory_fabric: Optional[UnifiedMemoryFabric] = None) -> ToolRegistry:
    """Construct default Akash OS registry with strict domain permissions and Ollama schemas."""
    fabric = memory_fabric or UnifiedMemoryFabric()
    reg = ToolRegistry()

    # TRADING tools
    reg.register(
        "fetch_atm_desk_state",
        fetch_atm_desk_state,
        "Fetch compact live Project ATM status from local dashboard API.",
        {"type": "object", "properties": {"include_raw": {"type": "boolean"}}, "required": []},
    )
    reg.register(
        "build_compact_live_state",
        build_compact_live_state,
        "Build normalized compact LIVE_STATE header.",
        {"type": "object", "properties": {}, "required": []},
    )
    reg.register(
        "verify_live_exchange_positions",
        verify_live_exchange_positions,
        "Directly query Delta Exchange live option positions, open unfilled orders, and USD wallet (read-only).",
        {"type": "object", "properties": {}, "required": []},
    )
    reg.register(
        "tail_service_logs",
        tail_service_logs,
        "Read recent lines from factory.log, dashboard.log, or llm_trace.jsonl.",
        {
            "type": "object",
            "properties": {
                "log_name": {"type": "string", "enum": ["factory", "dashboard", "llm_trace"]},
                "lines": {"type": "integer"},
                "grep_filter": {"type": "string"},
            },
            "required": [],
        },
    )
    reg.register(
        "query_trade_db",
        query_trade_db,
        "Query local atm.db for open spread, closed trades, recent cycles, and broker sync status.",
        {
            "type": "object",
            "properties": {
                "section": {"type": "string", "enum": ["summary", "open_spread", "closed_trades", "cycles"]},
                "limit": {"type": "integer"},
            },
            "required": [],
        },
    )
    reg.register(
        "propose_order_action",
        propose_order_action,
        "Create a confirmation-gated action proposal (cancel_order, close_orphan_leg, flatten_spread, scan_now, pause, resume).",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "reason": {"type": "string"},
                "order_id": {"type": "string"},
                "symbol": {"type": "string"},
            },
            "required": ["action", "reason"],
        },
    )

    # DEV tools
    reg.register(
        "list_repo_files",
        list_repo_files,
        "List editable non-secret repository files.",
        {"type": "object", "properties": {"limit": {"type": "integer"}}, "required": []},
    )
    reg.register(
        "read_project_file",
        read_project_file,
        "Read lines from a source/config file inside the repository.",
        {
            "type": "object",
            "properties": {
                "rel_path": {"type": "string"},
                "start_line": {"type": "integer"},
                "end_line": {"type": "integer"},
            },
            "required": ["rel_path"],
        },
    )
    reg.register(
        "search_code",
        search_code,
        "Search repository files for a function, symbol, error string, or regex.",
        {
            "type": "object",
            "properties": {"query": {"type": "string"}, "max_matches": {"type": "integer"}},
            "required": ["query"],
        },
    )
    reg.register(
        "git_status_diff",
        git_status_diff,
        "Inspect git status and diff stat in the workspace.",
        {"type": "object", "properties": {}, "required": []},
    )
    reg.register("apply_code_patch", apply_code_patch, "Apply pytest-verified code patch with rollback.")
    reg.register("apply_yaml_patch", apply_yaml_patch, "Update validated YAML config.")
    reg.register(
        "run_tests",
        run_tests,
        "Execute pytest test suite inside the workspace.",
        {"type": "object", "properties": {}, "required": []},
    )

    # ASTRO tools
    reg.register(
        "compute_vedic_chart",
        compute_vedic_chart,
        "Compute Sidereal Lahiri planetary chart for a given UTC/IST date.",
        {"type": "object", "properties": {}, "required": []},
    )
    reg.register(
        "compute_birth_and_current_transits",
        compute_birth_and_current_transits,
        "Compute Akash's natal chart baseline, Vimshottari Dasha, and Sidereal transits for now or a target IST date.",
        {
            "type": "object",
            "properties": {"target_date_ist": {"type": "string", "description": "Optional YYYY-MM-DD or YYYY-MM-DD HH:MM in IST"}},
            "required": [],
        },
    )

    # GENERAL tools
    reg.register(
        "search_memory",
        fabric.search_memory,
        "Search personal_memory.md, scoped domain memories, and past chat journal entries.",
        {
            "type": "object",
            "properties": {"query": {"type": "string"}, "scope": {"type": "string"}},
            "required": ["query"],
        },
    )
    reg.register(
        "save_memory_fact",
        fabric.add_scoped_fact,
        "Persist an important user preference or life/ops fact into UnifiedMemoryFabric.",
        {
            "type": "object",
            "properties": {"fact": {"type": "string"}, "scope": {"type": "string"}},
            "required": ["fact"],
        },
    )

    # SCRUM tools
    reg.register(
        "list_tickets",
        list_tickets,
        "List Kanban sprint tickets (TODO, IN_PROGRESS, REVIEW, DONE) and completion progress.",
        {
            "type": "object",
            "properties": {"status": {"type": "string"}, "domain": {"type": "string"}},
            "required": [],
        },
    )
    reg.register(
        "create_ticket",
        create_ticket,
        "Create a new sprint Kanban ticket and auto-sync BACKLOG.md.",
        {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "description": {"type": "string"},
                "domain": {"type": "string", "enum": ["DEV", "TRADING", "ASTRO", "GENERAL", "INFRA"]},
                "priority": {"type": "string", "enum": ["P0", "P1", "P2"]},
                "status": {"type": "string", "enum": ["TODO", "IN_PROGRESS", "REVIEW"]},
            },
            "required": ["title"],
        },
    )
    reg.register(
        "update_ticket_status",
        update_ticket_status,
        "Move a Kanban ticket across columns; DEV/TRADING DONE transitions enforce passing pytest.",
        {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "status": {"type": "string", "enum": ["TODO", "IN_PROGRESS", "REVIEW", "DONE"]},
                "pytest_verified": {"type": "boolean"},
                "test_summary": {"type": "string"},
            },
            "required": ["ticket_id", "status"],
        },
    )
    return reg
