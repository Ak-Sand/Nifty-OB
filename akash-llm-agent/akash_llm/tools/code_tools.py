"""Safe repository read, patch, YAML update, and pytest execution tools for DevEntity."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from akash_llm.coding_agent import (
    CodeEdit,
    apply_verified_file_edit,
    apply_yaml_config_updates,
    list_project_files,
    resolve_safe_path,
    run_project_tests,
)


def list_repo_files(project_root: Path, *, limit: int = 80) -> List[str]:
    """List editable non-secret repository files cleanly."""
    return list_project_files(project_root)[:limit]


def read_project_file(project_root: Path, rel_path: str, *, max_chars: int = 8000) -> Dict[str, Any]:
    """Read a repository file safely within project_root without touching secrets or artifacts."""
    safe = resolve_safe_path(project_root, rel_path)
    if safe is None or not safe.exists():
        return {"ok": False, "error": f"Path not accessible: {rel_path}"}
    return {
        "ok": True,
        "path": rel_path,
        "content": safe.read_text(encoding="utf-8")[:max_chars],
    }


def apply_code_patch(
    project_root: Path,
    rel_path: str,
    edits: List[CodeEdit],
    new_content: str = "",
    *,
    backup_dir: Optional[Path] = None,
    run_tests_gate: bool = True,
) -> Dict[str, Any]:
    """Apply a syntax- and test-gated code patch with automatic rollback."""
    return apply_verified_file_edit(
        project_root,
        rel_path,
        edits,
        new_content,
        backup_dir=backup_dir,
        run_tests_gate=run_tests_gate,
    )


def apply_yaml_patch(
    yaml_path: Path,
    backup_dir: Path,
    updates: Dict[str, Any],
    *,
    allowed_keys: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """Apply validated updates to a YAML config file with timestamped backup."""
    return apply_yaml_config_updates(yaml_path, backup_dir, updates, allowed_keys=allowed_keys)


def run_tests(project_root: Path) -> Dict[str, Any]:
    """Execute pytest inside the target workspace and return structured output."""
    passed, output = run_project_tests(project_root)
    return {"ok": passed, "output": output}
