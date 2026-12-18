"""Generic test-gated coding & config agent operating safely inside any target project root."""

from __future__ import annotations

import difflib
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

import yaml
from pydantic import BaseModel, Field

FORBIDDEN_PREFIXES = (".env", "data/", "logs/", ".venv/", "venv/", ".git/")


class CodeEdit(BaseModel):
    target: str
    replacement: str


class AgentActionPlan(BaseModel):
    reply: str
    mode: str = "answer"  # answer | desk_command | config_update | prompt_update | code_edit
    desk_command: str = ""
    config_updates: Dict[str, Any] = Field(default_factory=dict)
    target_file: str = ""
    edits: List[CodeEdit] = Field(default_factory=list)
    new_content: str = ""


def list_project_files(project_root: Path) -> List[str]:
    out: List[str] = []
    for p in sorted(project_root.rglob("*")):
        if not p.is_file():
            continue
        rel = str(p.relative_to(project_root))
        if rel.startswith(FORBIDDEN_PREFIXES) or "__pycache__" in rel or ".pytest_cache" in rel:
            continue
        if p.suffix in (".py", ".yaml", ".yml", ".txt", ".md", ".json", ".toml"):
            out.append(rel)
    return out


def select_relevant_files(
    user_prompt: str,
    all_files: List[str],
    keyword_map: Optional[Dict[tuple[str, ...], str]] = None,
    limit: int = 3,
) -> List[str]:
    q = user_prompt.lower()
    picks: List[str] = []
    for rel in all_files:
        stem = Path(rel).stem.lower()
        if rel.lower() in q or stem in q:
            picks.append(rel)
    for keys, rel in (keyword_map or {}).items():
        if any(k in q for k in keys) and rel in all_files and rel not in picks:
            picks.append(rel)
    return picks[:limit]


def resolve_safe_path(project_root: Path, rel_path: str) -> Optional[Path]:
    clean = rel_path.strip().lstrip("/")
    if not clean or clean.startswith(FORBIDDEN_PREFIXES):
        return None
    root_res = project_root.resolve()
    full = (project_root / clean).resolve()
    try:
        full.relative_to(root_res)
    except ValueError:
        return None
    rel_norm = str(full.relative_to(root_res))
    if rel_norm.startswith(FORBIDDEN_PREFIXES):
        return None
    return full


def backup_file(path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    bpath = backup_dir / f"{path.name}.{ts}.bak"
    if path.exists():
        bpath.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    return bpath


def run_project_tests(project_root: Path) -> tuple[bool, str]:
    py = project_root / ".venv" / "bin" / "pytest"
    cmd = [str(py), "-q"] if py.exists() else [sys.executable, "-m", "pytest", "-q"]
    try:
        proc = subprocess.run(cmd, cwd=str(project_root), capture_output=True, text=True, timeout=60)
        out = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode == 0, out[-1200:]
    except Exception as exc:
        return False, str(exc)


def apply_yaml_config_updates(
    yaml_path: Path,
    backup_dir: Path,
    updates: Dict[str, Any],
    allowed_keys: Optional[Set[str]] = None,
    validator: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    if not updates:
        return {"ok": False, "error": "No config_updates provided."}
    if allowed_keys is not None:
        bad = [k for k in updates if k not in allowed_keys]
        if bad:
            return {"ok": False, "error": f"Disallowed config key(s): {bad}"}

    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    merged = {**raw, **updates}
    if validator is not None:
        validator(merged)

    backup = backup_file(yaml_path, backup_dir)
    old_txt = yaml_path.read_text(encoding="utf-8")
    new_txt = yaml.safe_dump(merged, sort_keys=False)
    yaml_path.write_text(new_txt, encoding="utf-8")
    diff = "".join(
        difflib.unified_diff(
            old_txt.splitlines(True),
            new_txt.splitlines(True),
            fromfile=f"{yaml_path.name} (before)",
            tofile=f"{yaml_path.name} (after)",
        )
    )
    return {"ok": True, "diff": diff, "backup": str(backup)}


def apply_verified_file_edit(
    project_root: Path,
    rel_path: str,
    edits: List[CodeEdit],
    new_content: str = "",
    *,
    backup_dir: Optional[Path] = None,
    run_tests_gate: bool = True,
    test_runner: Optional[Callable[[Path], tuple[bool, str]]] = None,
) -> Dict[str, Any]:
    path = resolve_safe_path(project_root, rel_path)
    if path is None or not path.exists():
        return {"ok": False, "error": f"Invalid or non-existent path inside {project_root.name}: {rel_path}"}

    old_txt = path.read_text(encoding="utf-8")
    updated = old_txt
    if edits:
        for e in edits:
            if not e.target or e.target not in updated:
                return {"ok": False, "error": f"Target snippet not found in {rel_path}"}
            updated = updated.replace(e.target, e.replacement, 1)
    elif new_content.strip():
        updated = new_content
    else:
        return {"ok": False, "error": "No edits or new_content supplied."}

    if updated == old_txt:
        return {"ok": False, "error": "No changes produced."}

    bdir = backup_dir or (project_root / "logs" / "backups")
    backup = backup_file(path, bdir)
    path.write_text(updated, encoding="utf-8")

    if path.suffix == ".py":
        chk = subprocess.run([sys.executable, "-m", "py_compile", str(path)], capture_output=True, text=True)
        if chk.returncode != 0:
            path.write_text(old_txt, encoding="utf-8")
            return {"ok": False, "rolled_back": True, "error": f"Syntax error (rolled back): {chk.stderr}"}

    test_out = "skipped"
    if run_tests_gate:
        runner = test_runner or run_project_tests
        passed, test_out = runner(project_root)
        if not passed:
            path.write_text(old_txt, encoding="utf-8")
            return {
                "ok": False,
                "rolled_back": True,
                "error": "Tests failed — changes automatically rolled back.",
                "test_output": test_out,
            }

    diff = "".join(
        difflib.unified_diff(
            old_txt.splitlines(True),
            updated.splitlines(True),
            fromfile=f"{rel_path} (before)",
            tofile=f"{rel_path} (after)",
        )
    )
    return {
        "ok": True,
        "file": rel_path,
        "diff": diff,
        "backup": str(backup),
        "test_output": test_out,
        "restart_recommended": path.suffix == ".py",
    }
