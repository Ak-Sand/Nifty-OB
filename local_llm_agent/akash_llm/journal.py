"""Daily AI chat journal: standalone SQLite + Markdown + two-way Ollama Desktop db.sqlite sync."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol
from zoneinfo import ZoneInfo

import aiosqlite
from loguru import logger

from akash_llm.config import PACKAGE_ROOT

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_DAILY_DIR = PACKAGE_ROOT / "logs" / "daily"
OLLAMA_APP_DB = Path.home() / "Library" / "Application Support" / "Ollama" / "db.sqlite"

JOURNAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_journal (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day_ist TEXT NOT NULL,
  session_id TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL,
  title TEXT DEFAULT '',
  content TEXT NOT NULL,
  meta TEXT DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_journal_day ON chat_journal(day_ist);
CREATE INDEX IF NOT EXISTS idx_chat_journal_session ON chat_journal(session_id);
"""


class JournalStore(Protocol):
    async def get_kv(self, key: str) -> Optional[str]: ...
    async def set_kv(self, key: str, value: str) -> None: ...
    async def append_journal(
        self,
        day_ist: str,
        role: str,
        content: str,
        title: str = "",
        meta: Optional[Dict[str, Any]] = None,
        session_id: str = "",
    ) -> None: ...


class StandaloneJournalDB:
    """Self-contained SQLite store when akash-llm-agent runs standalone."""

    def __init__(self, path: Path):
        self.path = path
        self._db: Optional[aiosqlite.Connection] = None

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        await self._db.executescript(JOURNAL_SCHEMA)
        await self._db.commit()

    async def close(self) -> None:
        if self._db:
            await self._db.close()

    @property
    def db(self) -> aiosqlite.Connection:
        assert self._db is not None
        return self._db

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    async def get_kv(self, key: str) -> Optional[str]:
        cur = await self.db.execute("SELECT value FROM kv_state WHERE key=?", (key,))
        row = await cur.fetchone()
        return str(row[0]) if row else None

    async def set_kv(self, key: str, value: str) -> None:
        await self.db.execute(
            "INSERT INTO kv_state (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, self._now()),
        )
        await self.db.commit()

    async def append_journal(
        self,
        day_ist: str,
        role: str,
        content: str,
        title: str = "",
        meta: Optional[Dict[str, Any]] = None,
        session_id: str = "",
    ) -> None:
        sid = session_id or day_ist
        await self.db.execute(
            "INSERT INTO chat_journal (day_ist, session_id, role, title, content, meta, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (day_ist, sid, role, title, content, json.dumps(meta or {}, default=str), self._now()),
        )
        await self.db.commit()

    async def journal_sessions(self, limit: int = 40) -> List[Dict[str, Any]]:
        cur = await self.db.execute(
            """
            SELECT
              CASE WHEN session_id='' THEN day_ist ELSE session_id END AS sid,
              MAX(day_ist) AS day_ist,
              COUNT(*) AS cnt,
              MAX(created_at) AS last_at,
              MAX(CASE WHEN title != '' THEN title ELSE '' END) AS label
            FROM chat_journal
            GROUP BY sid
            ORDER BY last_at DESC
            LIMIT ?
            """,
            (limit,),
        )
        rows = await cur.fetchall()
        return [{"session_id": r[0], "day_ist": r[1], "count": r[2], "last_at": r[3], "label": r[4] or r[0]} for r in rows]

    async def journal_by_session(self, session_id: str, limit: int = 250) -> List[Dict[str, Any]]:
        cur = await self.db.execute(
            """
            SELECT id, day_ist, session_id, role, title, content, meta, created_at
            FROM chat_journal
            WHERE (CASE WHEN session_id='' THEN day_ist ELSE session_id END) = ?
            ORDER BY id ASC LIMIT ?
            """,
            (session_id, limit),
        )
        rows = await cur.fetchall()
        out = []
        for r in rows:
            try:
                m = json.loads(r[6] or "{}")
            except Exception:
                m = {}
            out.append({"id": r[0], "day_ist": r[1], "session_id": r[2] or r[1], "role": r[3], "title": r[4], "content": r[5], "meta": m, "created_at": r[7]})
        return out


def _ist_now(now_utc: Optional[datetime] = None) -> datetime:
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(IST)


def _ollama_ts(dt_ist: datetime) -> str:
    return dt_ist.strftime("%Y-%m-%d %H:%M:%S.%f") + "+05:30"


def sync_to_ollama_desktop(
    day_ist: str,
    role: str,
    content: str,
    *,
    model_name: str = "qwen2.5-coder:14b",
    chat_title: Optional[str] = None,
    db_path: Path = OLLAMA_APP_DB,
    now_utc: Optional[datetime] = None,
) -> Optional[int]:
    try:
        if not db_path.exists():
            return None
    except OSError:
        return None
    dt_ist = _ist_now(now_utc)
    ts = _ollama_ts(dt_ist)
    title = chat_title or f"Project ATM — {day_ist}"
    orm_role = "user" if role == "user" else "assistant"
    m_name = model_name if orm_role == "assistant" else ""

    try:
        con = sqlite3.connect(str(db_path), timeout=3.0)
        try:
            row = con.execute("SELECT id FROM chats WHERE title=? LIMIT 1", (title,)).fetchone()
            if row:
                chat_id = str(row[0])
            else:
                chat_id = str(uuid.uuid4())
                con.execute("INSERT INTO chats (id, title, created_at) VALUES (?, ?, ?)", (chat_id, title, ts))
            cur = con.execute(
                "INSERT INTO messages (chat_id, role, content, thinking, stream, model_name, created_at, updated_at) "
                "VALUES (?, ?, ?, '', 0, ?, ?, ?)",
                (chat_id, orm_role, content, m_name, ts, ts),
            )
            msg_id = int(cur.lastrowid or 0)
            con.commit()
            return msg_id
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Ollama Desktop DB sync skipped: {}", exc)
        return None


async def sync_from_ollama_desktop(
    db: JournalStore,
    *,
    db_path: Path = OLLAMA_APP_DB,
    project_prefix: str = "Project ATM — ",
) -> int:
    try:
        if not db_path.exists():
            return 0
    except OSError:
        return 0

    last_raw = await db.get_kv("ollama_last_synced_msg_id")
    last_id = int(last_raw) if (last_raw and last_raw.isdigit()) else 0

    try:
        con = sqlite3.connect(str(db_path), timeout=2.0)
        try:
            rows = con.execute(
                """
                SELECT m.id, m.chat_id, COALESCE(c.title, ''), m.role, m.content, m.model_name, m.created_at
                FROM messages m
                LEFT JOIN chats c ON c.id = m.chat_id
                WHERE m.id > ? AND TRIM(m.content) != ''
                ORDER BY m.id ASC
                LIMIT 100
                """,
                (last_id,),
            ).fetchall()
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Ollama Desktop DB read skipped: {}", exc)
        return 0

    if not rows:
        return 0

    imported = 0
    max_id = last_id
    for msg_id, chat_id, chat_title, role, content, model_name, created_at in rows:
        max_id = max(max_id, int(msg_id))
        if await db.get_kv(f"ollama_origin_msg_{msg_id}"):
            continue
        day_str = str(created_at or "")[:10]
        if len(day_str) != 10 or day_str[4] != "-":
            day_str = _ist_now().date().isoformat()

        if str(chat_title).startswith(project_prefix):
            sid = str(chat_title).replace(project_prefix, "").strip() or day_str
            lbl = "Ollama App"
        else:
            sid = f"ollama:{chat_id}"
            lbl = f"Ollama App · {chat_title or str(chat_id)[:8]}"

        await db.append_journal(
            day_str,
            "user" if role == "user" else "assistant",
            str(content),
            title=lbl,
            meta={"source": "ollama_desktop", "ollama_msg_id": msg_id, "model": model_name or ""},
            session_id=sid,
        )
        imported += 1

    if max_id > last_id:
        await db.set_kv("ollama_last_synced_msg_id", str(max_id))
    return imported


def append_daily_markdown(
    day_ist: str,
    role: str,
    title: str,
    content: str,
    dt_ist: datetime,
    daily_dir: Path = DEFAULT_DAILY_DIR,
) -> None:
    try:
        daily_dir.mkdir(parents=True, exist_ok=True)
        path = daily_dir / f"{day_ist}.md"
        if not path.exists():
            path.write_text(f"# Daily AI Log ({day_ist})\n\n", encoding="utf-8")
        stamp = dt_ist.strftime("%H:%M:%S IST")
        who = "User / Trigger" if role == "user" else "Ollama Agent"
        header = f"### [{stamp}] {who}" + (f" — {title}" if title else "")
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{header}\n\n{content.strip()}\n\n---\n\n")
    except OSError as exc:
        logger.debug("Daily markdown write skipped: {}", exc)


async def record_daily_entry(
    db: JournalStore,
    role: str,
    content: str,
    *,
    title: str = "",
    meta: Optional[Dict[str, Any]] = None,
    session_id: str = "",
    model_name: str = "qwen2.5-coder:14b",
    project_prefix: str = "Project ATM — ",
    sync_ollama_app: bool = True,
    ollama_db_path: Optional[Path] = None,
    daily_dir: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
) -> str:
    dt_ist = _ist_now(now_utc)
    day_ist = dt_ist.date().isoformat()
    sid = session_id or day_ist
    await db.append_journal(day_ist, role, content, title=title, meta=meta, session_id=sid)
    append_daily_markdown(day_ist, role, title, content, dt_ist, daily_dir=daily_dir or DEFAULT_DAILY_DIR)
    if sync_ollama_app:
        chat_title = f"{project_prefix}{day_ist}" if sid == day_ist else f"{project_prefix}{title or sid}"
        msg_id = sync_to_ollama_desktop(
            day_ist,
            role,
            f"[{title}]\n{content}" if title else content,
            model_name=model_name,
            chat_title=chat_title,
            db_path=ollama_db_path or OLLAMA_APP_DB,
            now_utc=now_utc,
        )
        if msg_id:
            await db.set_kv(f"ollama_origin_msg_{msg_id}", "1")
    return day_ist


def extract_session_facts(entries: List[Dict[str, Any]], *, max_facts: int = 5) -> List[Dict[str, str]]:
    """Deterministically extract durable preferences, constraints, and post-mortem facts from session logs."""
    from akash_llm.memory import infer_memory_scope

    cues = ("remember", "always", "never", "prefer", "rule", "lesson", "avoid", "limit", "max ", "only ")
    facts: List[Dict[str, str]] = []
    seen: set[str] = set()
    for entry in entries:
        content = str(entry.get("content") or "").strip()
        if not content:
            continue
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        explicit_scope = str(meta.get("entity") or "").strip().upper()
        for line in content.splitlines():
            clean = line.strip(" -*•\t")
            if len(clean) < 12 or len(clean) > 220:
                continue
            low = clean.lower()
            if any(c in low for c in cues) and clean not in seen:
                seen.add(clean)
                scope = explicit_scope if explicit_scope in ("TRADING", "DEV", "ASTRO", "GENERAL") else infer_memory_scope(clean)
                facts.append({"scope": scope, "fact": clean})
                if len(facts) >= max_facts:
                    return facts
    return facts


async def record_postmortem_and_extract_facts(
    db: StandaloneJournalDB,
    *,
    session_id: str,
    summary_markdown: str,
    entity_domain: str = "GENERAL",
    memory_fabric: Optional[Any] = None,
    daily_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Log an end-of-session post-mortem entry and persist extracted domain facts into UnifiedMemoryFabric."""
    from akash_llm.memory import UnifiedMemoryFabric

    fabric = memory_fabric or UnifiedMemoryFabric()
    entries = await db.journal_by_session(session_id, limit=100)
    extracted = extract_session_facts(entries)
    persisted: List[Dict[str, Any]] = []
    for item in extracted:
        res = fabric.add_scoped_fact(
            item["fact"],
            scope=item["scope"] if item["scope"] != "GLOBAL" else entity_domain,
            source=f"session:{session_id}",
        )
        if res.get("ok"):
            persisted.append(res)

    await record_daily_entry(
        db,
        "assistant",
        summary_markdown.strip(),
        title=f"Session Post-Mortem ({entity_domain})",
        meta={"entity": entity_domain, "extracted_facts": len(persisted)},
        session_id=session_id,
        daily_dir=daily_dir,
        sync_ollama_app=False,
    )
    return persisted
