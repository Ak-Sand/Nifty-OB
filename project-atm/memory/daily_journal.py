"""Adapter delegating daily journal & two-way Ollama Desktop sync to akash_llm."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from akash_llm.journal import (
    IST,
    OLLAMA_APP_DB,
    append_daily_markdown as _append_md,
    record_daily_entry as _record_entry,
    sync_from_ollama_desktop,
    sync_to_ollama_desktop,
)
from config.settings import ROOT

DAILY_DIR = ROOT / "logs" / "daily"


def append_daily_markdown(
    day_ist: str,
    role: str,
    title: str,
    content: str,
    dt_ist: datetime,
    daily_dir: Path = DAILY_DIR,
) -> None:
    _append_md(day_ist, role, title, content, dt_ist, daily_dir=daily_dir)


async def record_daily_entry(
    db,
    role: str,
    content: str,
    *,
    title: str = "",
    meta: Optional[Dict[str, Any]] = None,
    session_id: str = "",
    model_name: str = "qwen2.5-coder",
    sync_ollama_app: bool = True,
    ollama_db_path: Optional[Path] = None,
    daily_dir: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
) -> str:
    return await _record_entry(
        db,
        role,
        content,
        title=title,
        meta=meta,
        session_id=session_id,
        model_name=model_name,
        project_prefix="Project ATM — ",
        sync_ollama_app=sync_ollama_app,
        ollama_db_path=ollama_db_path,
        daily_dir=daily_dir or DAILY_DIR,
        now_utc=now_utc,
    )


__all__ = [
    "DAILY_DIR",
    "IST",
    "OLLAMA_APP_DB",
    "append_daily_markdown",
    "record_daily_entry",
    "sync_from_ollama_desktop",
    "sync_to_ollama_desktop",
]
