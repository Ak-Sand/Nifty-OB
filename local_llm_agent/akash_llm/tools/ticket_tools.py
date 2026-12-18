"""ScrumMaster Kanban ticket storage, BACKLOG.md auto-sync, and pytest-gated DONE transitions."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from akash_llm.config import PACKAGE_ROOT
from akash_llm.tools.code_tools import run_tests

VALID_STATUSES = ("TODO", "IN_PROGRESS", "REVIEW", "DONE")
VALID_DOMAINS = ("DEV", "TRADING", "ASTRO", "GENERAL", "INFRA")
VALID_PRIORITIES = ("P0", "P1", "P2")

DEFAULT_TICKETS_PATH = PACKAGE_ROOT / "data" / "tickets.json"
DEFAULT_BACKLOG_PATH = PACKAGE_ROOT / "BACKLOG.md"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_tickets_raw(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def sync_backlog_markdown(tickets: List[Dict[str, Any]], backlog_path: Path) -> None:
    """Synchronize readable Kanban BACKLOG.md directly from tickets.json."""
    backlog_path.parent.mkdir(parents=True, exist_ok=True)
    done_cnt = sum(1 for t in tickets if t.get("status") == "DONE")
    total = len(tickets)
    pct = round(100.0 * done_cnt / total, 1) if total else 0.0
    lines = [
        "# Akash OS & Project ATM — Sprint Backlog",
        "",
        f"> **Sprint Progress:** {done_cnt}/{total} DONE ({pct}%) | Updated `{_now_iso()}`",
        "",
    ]
    for status in VALID_STATUSES:
        group = [t for t in tickets if t.get("status") == status]
        lines.append(f"## {status} ({len(group)})")
        if not group:
            lines.append("- _Empty_")
        else:
            for t in group:
                check = "x" if status == "DONE" else " "
                vtag = " `[pytest:OK]`" if t.get("pytest_verified") else ""
                lines.append(
                    f"- [{check}] **{t.get('id')}** [{t.get('priority', 'P1')}][{t.get('domain', 'DEV')}] "
                    f"{t.get('title')}{vtag}"
                )
        lines.append("")
    backlog_path.write_text("\n".join(lines), encoding="utf-8")


def _save_tickets_raw(tickets: List[Dict[str, Any]], tickets_path: Path, backlog_path: Optional[Path] = None) -> None:
    tickets_path.parent.mkdir(parents=True, exist_ok=True)
    tickets_path.write_text(json.dumps(tickets, indent=2, default=str, ensure_ascii=False), encoding="utf-8")
    sync_backlog_markdown(tickets, backlog_path or (tickets_path.resolve().parents[1] / "BACKLOG.md"))


def sprint_summary(tickets: List[Dict[str, Any]]) -> Dict[str, Any]:
    counts = {s: 0 for s in VALID_STATUSES}
    for t in tickets:
        st = str(t.get("status") or "TODO").upper()
        counts[st if st in counts else "TODO"] += 1
    total = len(tickets)
    completion_pct = round(100.0 * counts["DONE"] / total, 1) if total else 0.0
    return {"total": total, "counts": counts, "completion_pct": completion_pct}


def list_tickets(
    *,
    status: Optional[str] = None,
    domain: Optional[str] = None,
    tickets_path: Optional[Path] = None,
    backlog_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """List Kanban tickets and sprint completion metrics."""
    tpath = tickets_path or DEFAULT_TICKETS_PATH
    tickets = _load_tickets_raw(tpath)
    if backlog_path is not None or tpath.exists():
        sync_backlog_markdown(tickets, backlog_path or DEFAULT_BACKLOG_PATH)
    filtered = tickets
    if status:
        st = status.strip().upper()
        filtered = [t for t in filtered if str(t.get("status") or "").upper() == st]
    if domain:
        dm = domain.strip().upper()
        filtered = [t for t in filtered if str(t.get("domain") or "").upper() == dm]
    return {"ok": True, "tickets": filtered, "summary": sprint_summary(tickets)}


def create_ticket(
    *,
    title: str,
    description: str = "",
    domain: str = "DEV",
    priority: str = "P1",
    status: str = "TODO",
    tickets_path: Optional[Path] = None,
    backlog_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Create a new Scrum Kanban ticket and sync BACKLOG.md."""
    clean_title = (title or "").strip()
    if not clean_title:
        return {"ok": False, "error": "Ticket title cannot be empty"}
    tpath = tickets_path or DEFAULT_TICKETS_PATH
    bpath = backlog_path or DEFAULT_BACKLOG_PATH
    tickets = _load_tickets_raw(tpath)

    dm = domain.strip().upper()
    if dm not in VALID_DOMAINS:
        dm = "DEV"
    prio = priority.strip().upper()
    if prio not in VALID_PRIORITIES:
        prio = "P1"
    st = status.strip().upper()
    if st not in VALID_STATUSES or st == "DONE":
        st = "TODO"  # New tickets must pass QA before DONE

    next_num = 1 + max(
        [int(str(t.get("id", "ATM-0")).split("-")[-1]) for t in tickets if str(t.get("id", "")).startswith("ATM-") and str(t.get("id", "")).split("-")[-1].isdigit()],
        default=0,
    )
    tid = f"ATM-{next_num}" if next_num < 1000 else f"ATM-{uuid.uuid4().hex[:6]}"
    now = _now_iso()
    ticket = {
        "id": tid,
        "title": clean_title,
        "description": (description or "").strip(),
        "domain": dm,
        "priority": prio,
        "status": st,
        "pytest_verified": False,
        "test_summary": "",
        "created_at": now,
        "updated_at": now,
    }
    tickets.append(ticket)
    _save_tickets_raw(tickets, tpath, bpath)
    return {"ok": True, "ticket": ticket, "summary": sprint_summary(tickets)}


def update_ticket_status(
    *,
    ticket_id: str,
    status: str,
    pytest_verified: Optional[bool] = None,
    test_summary: str = "",
    run_pytest_gate: bool = True,
    project_root: Optional[Path] = None,
    tickets_path: Optional[Path] = None,
    backlog_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Transition a Kanban ticket across TODO -> IN_PROGRESS -> REVIEW -> DONE with pytest DONE gate."""
    tpath = tickets_path or DEFAULT_TICKETS_PATH
    bpath = backlog_path or DEFAULT_BACKLOG_PATH
    tickets = _load_tickets_raw(tpath)
    target = next((t for t in tickets if str(t.get("id") or "").upper() == ticket_id.strip().upper()), None)
    if not target:
        return {"ok": False, "error": f"Ticket '{ticket_id}' not found"}

    new_st = status.strip().upper()
    if new_st not in VALID_STATUSES:
        return {"ok": False, "error": f"Invalid status '{status}'. Valid: {VALID_STATUSES}"}

    domain = str(target.get("domain") or "DEV").upper()
    if new_st == "DONE" and domain in ("DEV", "TRADING"):
        verified = bool(pytest_verified) if pytest_verified is not None else bool(target.get("pytest_verified"))
        summary_txt = test_summary or str(target.get("test_summary") or "")
        if not verified and run_pytest_gate:
            root = project_root or PACKAGE_ROOT
            res = run_tests(root)
            verified = bool(res.get("ok"))
            summary_txt = str(res.get("output") or "").splitlines()[-1] if res.get("output") else f"rc={res.get('returncode')}"
        if not verified:
            return {
                "ok": False,
                "error": f"Quality gate blocked DONE transition for {target['id']} ({domain}): passing pytest verification required.",
                "ticket": target,
            }
        target["pytest_verified"] = True
        target["test_summary"] = summary_txt

    target["status"] = new_st
    if test_summary and new_st != "DONE":
        target["test_summary"] = test_summary
    target["updated_at"] = _now_iso()
    _save_tickets_raw(tickets, tpath, bpath)
    return {"ok": True, "ticket": target, "summary": sprint_summary(tickets)}
