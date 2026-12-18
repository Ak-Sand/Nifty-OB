"""Safe repository read, search, git inspection, patch, YAML update, and pytest tools for DevEntity."""

from __future__ import annotations

import re
import subprocess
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


def read_project_file(
    project_root: Path,
    rel_path: str,
    *,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
    max_chars: int = 8000,
) -> Dict[str, Any]:
    """Read a repository file (or targeted line range) safely within project_root."""
    safe = resolve_safe_path(project_root, rel_path)
    if safe is None or not safe.exists():
        return {"ok": False, "error": f"Path not accessible: {rel_path}"}
    txt = safe.read_text(encoding="utf-8", errors="replace")
    if start_line is not None or end_line is not None:
        lines = txt.splitlines()
        lo = max(1, int(start_line or 1))
        hi = min(len(lines), int(end_line or (lo + 149)))
        numbered = [f"{idx}: {lines[idx - 1]}" for idx in range(lo, hi + 1)]
        return {
            "ok": True,
            "path": rel_path,
            "start_line": lo,
            "end_line": hi,
            "content": "\n".join(numbered)[:max_chars],
        }
    return {
        "ok": True,
        "path": rel_path,
        "content": txt[:max_chars],
    }


def search_code(project_root: Path, query: str, *, max_matches: int = 30) -> Dict[str, Any]:
    """Search non-secret project files for matching lines using case-insensitive regex or substring."""
    q = query.strip()
    if not q:
        return {"ok": False, "error": "Empty search query"}
    try:
        pat = re.compile(q, re.IGNORECASE)
    except re.error:
        pat = re.compile(re.escape(q), re.IGNORECASE)

    matches: List[Dict[str, Any]] = []
    for rel in list_project_files(project_root):
        full = resolve_safe_path(project_root, rel)
        if full is None or not full.exists():
            continue
        for idx, line in enumerate(full.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
            if pat.search(line):
                matches.append({"path": rel, "line": idx, "text": line.strip()[:180]})
                if len(matches) >= max_matches:
                    return {"ok": True, "query": q, "truncated": True, "matches": matches}
    return {"ok": True, "query": q, "truncated": False, "matches": matches}


def git_status_diff(project_root: Path, *, max_chars: int = 3000) -> Dict[str, Any]:
    """Inspect git status and diff summary cleanly inside workspace."""
    try:
        st = subprocess.run(["git", "status", "-s"], cwd=str(project_root), capture_output=True, text=True, timeout=5)
        df = subprocess.run(["git", "diff", "--stat"], cwd=str(project_root), capture_output=True, text=True, timeout=5)
        return {
            "ok": st.returncode == 0,
            "status": (st.stdout + st.stderr).strip()[:max_chars],
            "diff_stat": (df.stdout + df.stderr).strip()[:max_chars],
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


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
