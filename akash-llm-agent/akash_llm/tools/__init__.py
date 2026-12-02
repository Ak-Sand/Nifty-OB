"""Role-isolated tool suite for Akash OS specialist entities."""

from akash_llm.tools.astro_tools import AKASH_NATAL_DEFAULTS, compute_birth_and_current_transits, compute_vedic_chart
from akash_llm.tools.code_tools import apply_code_patch, apply_yaml_patch, list_repo_files, read_project_file, run_tests
from akash_llm.tools.desk_tools import (
    build_compact_live_state,
    compute_blackout_status,
    fetch_atm_desk_state,
    format_live_state_header,
)
from akash_llm.tools.registry import ENTITY_ALLOWED_TOOLS, ToolRegistry, ToolSpec, build_default_registry

__all__ = [
    "AKASH_NATAL_DEFAULTS",
    "ENTITY_ALLOWED_TOOLS",
    "ToolRegistry",
    "ToolSpec",
    "apply_code_patch",
    "apply_yaml_patch",
    "build_compact_live_state",
    "build_default_registry",
    "compute_blackout_status",
    "compute_birth_and_current_transits",
    "compute_vedic_chart",
    "fetch_atm_desk_state",
    "format_live_state_header",
    "list_repo_files",
    "read_project_file",
    "run_tests",
]
