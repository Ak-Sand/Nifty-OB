"""Role-Based Tool Registry enforcing strict per-entity tool isolation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Set

from akash_llm.tools.astro_tools import compute_birth_and_current_transits, compute_vedic_chart
from akash_llm.tools.code_tools import apply_code_patch, apply_yaml_patch, list_repo_files, read_project_file, run_tests
from akash_llm.tools.desk_tools import build_compact_live_state, fetch_atm_desk_state

ENTITY_ALLOWED_TOOLS: Dict[str, Set[str]] = {
    "TRADING": {"fetch_atm_desk_state", "build_compact_live_state"},
    "DEV": {"list_repo_files", "read_project_file", "apply_code_patch", "apply_yaml_patch", "run_tests"},
    "ASTRO": {"compute_vedic_chart", "compute_birth_and_current_transits"},
    "GENERAL": set(),
}


@dataclass(frozen=True)
class ToolSpec:
    """Descriptor for an isolated tool registered under Akash OS."""

    name: str
    description: str
    fn: Callable[..., Any]


class ToolRegistry:
    """Role-Based Access Control (RBAC) registry preventing cross-domain tool leaks."""

    def __init__(self, allowed_map: Dict[str, Iterable[str]] | None = None):
        self._tools: Dict[str, ToolSpec] = {}
        self._allowed: Dict[str, Set[str]] = {
            k.upper(): set(v) for k, v in (allowed_map or ENTITY_ALLOWED_TOOLS).items()
        }

    def register(self, name: str, fn: Callable[..., Any], description: str = "") -> None:
        self._tools[name] = ToolSpec(name=name, description=description, fn=fn)

    def allowed_for(self, entity_domain: str) -> List[str]:
        return sorted(self._allowed.get(entity_domain.upper(), set()))

    def can_call(self, entity_domain: str, tool_name: str) -> bool:
        return tool_name in self._allowed.get(entity_domain.upper(), set()) and tool_name in self._tools

    def invoke(self, entity_domain: str, tool_name: str, *args: Any, **kwargs: Any) -> Any:
        if not self.can_call(entity_domain, tool_name):
            raise PermissionError(f"Entity '{entity_domain}' is not authorized to invoke tool '{tool_name}'.")
        return self._tools[tool_name].fn(*args, **kwargs)


def build_default_registry() -> ToolRegistry:
    """Construct default Akash OS registry with strict domain permissions."""
    reg = ToolRegistry()
    reg.register("fetch_atm_desk_state", fetch_atm_desk_state, "Read compact live ATM Desk state")
    reg.register("build_compact_live_state", build_compact_live_state, "Build compact desk LIVE_STATE header")
    reg.register("list_repo_files", list_repo_files, "List non-secret workspace files")
    reg.register("read_project_file", read_project_file, "Read safe workspace file contents")
    reg.register("apply_code_patch", apply_code_patch, "Apply pytest-verified code patch with rollback")
    reg.register("apply_yaml_patch", apply_yaml_patch, "Update validated YAML config")
    reg.register("run_tests", run_tests, "Run project pytest suite")
    reg.register("compute_vedic_chart", compute_vedic_chart, "Compute Lahiri sidereal planetary chart")
    reg.register(
        "compute_birth_and_current_transits",
        compute_birth_and_current_transits,
        "Compute natal baseline, Vimshottari Dasha, and current IST transits",
    )
    return reg
