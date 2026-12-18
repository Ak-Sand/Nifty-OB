"""SQLite persistence for decisions, spreads, equity, and commands."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cycle_id TEXT NOT NULL,
  agent TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS active_spreads (
  id TEXT PRIMARY KEY,
  payload TEXT NOT NULL,
  status TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS closed_trades (
  id TEXT PRIMARY KEY,
  payload TEXT NOT NULL,
  closed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS equity_curve (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  equity REAL NOT NULL,
  drawdown REAL NOT NULL,
  note TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS principal_commands (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  command TEXT NOT NULL,
  payload TEXT DEFAULT '',
  status TEXT NOT NULL,
  result TEXT DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lessons (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trade_id TEXT,
  what_to_repeat TEXT,
  what_to_avoid TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chain_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  expiry TEXT,
  spot REAL,
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL
);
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
CREATE TABLE IF NOT EXISTS execution_incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  spread_id TEXT DEFAULT '',
  strategy TEXT DEFAULT '',
  incident_type TEXT NOT NULL,
  detail_json TEXT NOT NULL,
  resolved INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_actions (
  action_id TEXT PRIMARY KEY,
  action_type TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'PENDING',
  decision_note TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  resolved_at TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_pending_actions_status ON pending_actions(status);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: Path):
        self.path = path
        self._db: Optional[aiosqlite.Connection] = None

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        await self._db.executescript(SCHEMA)
        # Safe migration for existing databases lacking session_id
        cur = await self._db.execute("PRAGMA table_info(chat_journal)")
        cols = {r[1] for r in await cur.fetchall()}
        if "session_id" not in cols:
            await self._db.execute("ALTER TABLE chat_journal ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
        await self._db.execute("CREATE INDEX IF NOT EXISTS idx_chat_journal_session ON chat_journal(session_id)")
        await self._db.commit()

    async def close(self) -> None:
        if self._db:
            await self._db.close()

    @property
    def db(self) -> aiosqlite.Connection:
        assert self._db is not None
        return self._db

    async def emit(self, kind: str, payload: Dict[str, Any]) -> None:
        await self.db.execute(
            "INSERT INTO events (kind, payload, created_at) VALUES (?, ?, ?)",
            (kind, json.dumps(payload, default=str), _now()),
        )
        await self.db.commit()

    async def save_decision(self, cycle_id: str, agent: str, payload: Dict[str, Any]) -> None:
        await self.db.execute(
            "INSERT INTO agent_decisions (cycle_id, agent, payload, created_at) VALUES (?, ?, ?, ?)",
            (cycle_id, agent, json.dumps(payload, default=str), _now()),
        )
        await self.db.commit()

    async def upsert_active_spread(self, spread_id: str, payload: Dict[str, Any], status: str) -> None:
        await self.db.execute(
            """
            INSERT INTO active_spreads (id, payload, status, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, status=excluded.status, updated_at=excluded.updated_at
            """,
            (spread_id, json.dumps(payload, default=str), status, _now()),
        )
        await self.db.commit()

    async def get_open_spread(self) -> Optional[Dict[str, Any]]:
        cur = await self.db.execute(
            "SELECT payload FROM active_spreads WHERE status='open' ORDER BY updated_at DESC LIMIT 1"
        )
        row = await cur.fetchone()
        return json.loads(row[0]) if row else None

    async def close_spread(self, trade: Dict[str, Any]) -> None:
        tid = trade["id"]
        await self.db.execute(
            "UPDATE active_spreads SET status='closed', payload=?, updated_at=? WHERE id=?",
            (json.dumps(trade, default=str), _now(), tid),
        )
        await self.db.execute(
            "INSERT OR REPLACE INTO closed_trades (id, payload, closed_at) VALUES (?, ?, ?)",
            (tid, json.dumps(trade, default=str), _now()),
        )
        await self.db.commit()

    async def record_equity(self, equity: float, drawdown: float, note: str = "") -> None:
        await self.db.execute(
            "INSERT INTO equity_curve (equity, drawdown, note, created_at) VALUES (?, ?, ?, ?)",
            (equity, drawdown, note, _now()),
        )
        await self.db.commit()

    async def latest_equity(self, default: float) -> float:
        cur = await self.db.execute("SELECT equity FROM equity_curve ORDER BY id DESC LIMIT 1")
        row = await cur.fetchone()
        return float(row[0]) if row else default

    async def save_lesson(self, trade_id: str, repeat: str, avoid: str) -> None:
        await self.db.execute(
            "INSERT INTO lessons (trade_id, what_to_repeat, what_to_avoid, created_at) VALUES (?, ?, ?, ?)",
            (trade_id, repeat, avoid, _now()),
        )
        await self.db.commit()

    async def recent_lessons(self, limit: int = 5) -> List[Dict[str, str]]:
        cur = await self.db.execute(
            "SELECT what_to_repeat, what_to_avoid FROM lessons ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        return [{"what_to_repeat": r[0], "what_to_avoid": r[1]} for r in rows]

    async def save_chain_snapshot(self, expiry: str, spot: float, payload: Dict[str, Any]) -> None:
        await self.db.execute(
            "INSERT INTO chain_snapshots (expiry, spot, payload, created_at) VALUES (?, ?, ?, ?)",
            (expiry, spot, json.dumps(payload, default=str), _now()),
        )
        await self.db.commit()

    async def pending_commands(self) -> List[Dict[str, Any]]:
        cur = await self.db.execute(
            "SELECT id, command, payload FROM principal_commands WHERE status='pending' ORDER BY id ASC"
        )
        rows = await cur.fetchall()
        return [{"id": r[0], "command": r[1], "payload": r[2]} for r in rows]

    async def resolve_command(self, cmd_id: int, status: str, result: str) -> None:
        await self.db.execute(
            "UPDATE principal_commands SET status=?, result=? WHERE id=?",
            (status, result, cmd_id),
        )
        await self.db.commit()

    async def enqueue_command(self, command: str, payload: str = "") -> int:
        cur = await self.db.execute(
            "INSERT INTO principal_commands (command, payload, status, created_at) VALUES (?, ?, 'pending', ?)",
            (command, payload, _now()),
        )
        await self.db.commit()
        return int(cur.lastrowid)

    async def get_kv(self, key: str) -> Optional[str]:
        cur = await self.db.execute("SELECT value FROM kv_state WHERE key=?", (key,))
        row = await cur.fetchone()
        return str(row[0]) if row else None

    async def set_kv(self, key: str, value: str) -> None:
        await self.db.execute(
            """
            INSERT INTO kv_state (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, value, _now()),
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
            (day_ist, sid, role, title, content, json.dumps(meta or {}, default=str), _now()),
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
        return [
            {
                "session_id": r[0],
                "day_ist": r[1],
                "count": r[2],
                "last_at": r[3],
                "label": r[4] or r[0],
            }
            for r in rows
        ]

    async def journal_days(self, limit: int = 30) -> List[Dict[str, Any]]:
        cur = await self.db.execute(
            "SELECT day_ist, COUNT(*) as cnt, MAX(created_at) as last_at FROM chat_journal GROUP BY day_ist ORDER BY day_ist DESC LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        return [{"day_ist": r[0], "count": r[1], "last_at": r[2]} for r in rows]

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
        return self._decode_journal_rows(rows)

    async def journal_by_day(self, day_ist: str, limit: int = 200) -> List[Dict[str, Any]]:
        cur = await self.db.execute(
            "SELECT id, day_ist, session_id, role, title, content, meta, created_at FROM chat_journal WHERE day_ist=? ORDER BY id ASC LIMIT ?",
            (day_ist, limit),
        )
        rows = await cur.fetchall()
        return self._decode_journal_rows(rows)

    @staticmethod
    def _decode_journal_rows(rows) -> List[Dict[str, Any]]:
        out = []
        for r in rows:
            try:
                m = json.loads(r[6] or "{}")
            except Exception:
                m = {}
            out.append(
                {
                    "id": r[0],
                    "day_ist": r[1],
                    "session_id": r[2] or r[1],
                    "role": r[3],
                    "title": r[4],
                    "content": r[5],
                    "meta": m,
                    "created_at": r[7],
                }
            )
        return out

    async def load_principal_snapshot(self, default_capital: float) -> Dict[str, Any]:
        cur = await self.db.execute("SELECT equity FROM equity_curve ORDER BY id DESC LIMIT 1")
        eq_row = await cur.fetchone()
        cur = await self.db.execute("SELECT MAX(equity) FROM equity_curve")
        pk_row = await cur.fetchone()
        equity = float(eq_row[0]) if eq_row else default_capital
        peak_equity = max(float(pk_row[0]) if pk_row and pk_row[0] is not None else default_capital, equity)

        today_prefix = datetime.now(timezone.utc).date().isoformat()
        cur = await self.db.execute(
            "SELECT payload, closed_at FROM closed_trades ORDER BY closed_at DESC LIMIT 50"
        )
        rows = await cur.fetchall()
        day_pnl = 0.0
        last_close_at: Optional[str] = None
        for idx, (payload_raw, closed_at) in enumerate(rows):
            if idx == 0:
                last_close_at = closed_at
            if str(closed_at).startswith(today_prefix):
                try:
                    day_pnl += float(json.loads(payload_raw).get("pnl") or 0.0)
                except (ValueError, TypeError, json.JSONDecodeError):
                    pass

        return {
            "has_history": eq_row is not None,
            "equity": equity,
            "peak_equity": peak_equity,
            "day_pnl": day_pnl,
            "last_close_at": last_close_at,
        }

    async def log_execution_incident(
        self,
        incident_type: str,
        detail: Dict[str, Any],
        *,
        spread_id: str = "",
        strategy: str = "",
        resolved: bool = False,
    ) -> int:
        cur = await self.db.execute(
            "INSERT INTO execution_incidents (spread_id, strategy, incident_type, detail_json, resolved, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (spread_id, strategy, incident_type, json.dumps(detail, default=str), int(resolved), _now()),
        )
        await self.db.commit()
        return int(cur.lastrowid)

    async def recent_execution_incidents(self, limit: int = 20) -> List[Dict[str, Any]]:
        cur = await self.db.execute(
            "SELECT id, spread_id, strategy, incident_type, detail_json, resolved, created_at "
            "FROM execution_incidents ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        rows = await cur.fetchall()
        return [
            {
                "id": r[0],
                "spread_id": r[1],
                "strategy": r[2],
                "incident_type": r[3],
                "detail": json.loads(r[4] or "{}"),
                "resolved": bool(r[5]),
                "created_at": r[6],
            }
            for r in rows
        ]

    async def enqueue_pending_action(
        self,
        action_id: str,
        action_type: str,
        payload: Dict[str, Any],
        *,
        expires_at: str,
    ) -> str:
        await self.db.execute(
            "INSERT OR REPLACE INTO pending_actions (action_id, action_type, payload_json, status, decision_note, created_at, expires_at, resolved_at) "
            "VALUES (?, ?, ?, 'PENDING', '', ?, ?, '')",
            (action_id, action_type, json.dumps(payload, default=str), _now(), expires_at),
        )
        await self.db.commit()
        return action_id

    async def expire_stale_pending_actions(self) -> int:
        now_iso = _now()
        cur = await self.db.execute(
            "UPDATE pending_actions SET status='EXPIRED', resolved_at=? WHERE status='PENDING' AND expires_at <= ?",
            (now_iso, now_iso),
        )
        await self.db.commit()
        return int(cur.rowcount or 0)

    async def list_pending_actions(self, status: Optional[str] = "PENDING", limit: int = 20) -> List[Dict[str, Any]]:
        await self.expire_stale_pending_actions()
        if status:
            cur = await self.db.execute(
                "SELECT action_id, action_type, payload_json, status, decision_note, created_at, expires_at, resolved_at "
                "FROM pending_actions WHERE status=? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            )
        else:
            cur = await self.db.execute(
                "SELECT action_id, action_type, payload_json, status, decision_note, created_at, expires_at, resolved_at "
                "FROM pending_actions ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        rows = await cur.fetchall()
        return [
            {
                "action_id": r[0],
                "action_type": r[1],
                "payload": json.loads(r[2] or "{}"),
                "status": r[3],
                "decision_note": r[4],
                "created_at": r[5],
                "expires_at": r[6],
                "resolved_at": r[7],
            }
            for r in rows
        ]

    async def get_pending_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        await self.expire_stale_pending_actions()
        cur = await self.db.execute(
            "SELECT action_id, action_type, payload_json, status, decision_note, created_at, expires_at, resolved_at "
            "FROM pending_actions WHERE action_id=?",
            (action_id,),
        )
        r = await cur.fetchone()
        if not r:
            return None
        return {
            "action_id": r[0],
            "action_type": r[1],
            "payload": json.loads(r[2] or "{}"),
            "status": r[3],
            "decision_note": r[4],
            "created_at": r[5],
            "expires_at": r[6],
            "resolved_at": r[7],
        }

    async def resolve_pending_action(self, action_id: str, status: str, note: str = "") -> None:
        await self.db.execute(
            "UPDATE pending_actions SET status=?, decision_note=?, resolved_at=? WHERE action_id=?",
            (status, note, _now(), action_id),
        )
        await self.db.commit()
