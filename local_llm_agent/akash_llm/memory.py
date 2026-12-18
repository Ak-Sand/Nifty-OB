"""Unified Memory Fabric: Core Profile + Episodic SQLite + Domain Scopes + SFT collector."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from akash_llm.config import PACKAGE_ROOT

DEFAULT_MEMORY_PATH = PACKAGE_ROOT / "data" / "personal_memory.md"
DEFAULT_SFT_PATH = PACKAGE_ROOT / "logs" / "sft_dataset.jsonl"
DEFAULT_MEMORY_DB = PACKAGE_ROOT / "data" / "llm_journal.db"

VALID_MEMORY_SCOPES = ("GLOBAL", "TRADING", "DEV", "ASTRO", "GENERAL")

MEMORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS domain_memories (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scope TEXT NOT NULL,
  fact TEXT NOT NULL,
  source TEXT DEFAULT 'user',
  confidence REAL DEFAULT 1.0,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_domain_memories_scope ON domain_memories(scope);
"""


def load_personal_memory(memory_path: Path = DEFAULT_MEMORY_PATH) -> str:
    """Read the persistent core user profile Markdown file."""
    try:
        if memory_path.exists():
            return memory_path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def load_domain_memory_section(domain: str, memory_path: Path = DEFAULT_MEMORY_PATH) -> str:
    """Extract only Core Identity + the matching domain section to prevent cross-domain prompt bloat."""
    raw = load_personal_memory(memory_path)
    if not raw:
        return ""
    dom = domain.strip().upper()
    sections = raw.split("\n## ")
    if len(sections) <= 1:
        return raw

    kept: List[str] = []
    for idx, sec in enumerate(sections):
        block = sec if idx == 0 else ("## " + sec)
        header = block.splitlines()[0].upper() if block.splitlines() else ""
        if idx == 0 or "CORE IDENTITY" in header or f"({dom})" in header or f"(`{dom}`)" in header:
            kept.append(block.strip())
    return "\n\n".join(kept).strip() or raw


def append_personal_note(note: str, memory_path: Path = DEFAULT_MEMORY_PATH) -> str:
    """Append a dated personal note to the persistent core profile Markdown file."""
    clean = note.strip()
    if not clean:
        return ""
    memory_path.parent.mkdir(parents=True, exist_ok=True)
    if not memory_path.exists():
        memory_path.write_text("# Akash — Personal Profile & Preferences\n\n", encoding="utf-8")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    line = f"- **[{stamp}]** {clean}\n"
    with memory_path.open("a", encoding="utf-8") as fh:
        fh.write(line)
    return line.strip()


def record_sft_example(
    system_prompt: str,
    user_prompt: str,
    assistant_reply: str,
    *,
    sft_path: Path = DEFAULT_SFT_PATH,
) -> None:
    """Append a ChatML training sample ready for future MLX/LoRA fine-tuning."""
    if not user_prompt.strip() or not assistant_reply.strip():
        return
    try:
        sft_path.parent.mkdir(parents=True, exist_ok=True)
        messages: List[dict] = [
            {"role": "system", "content": system_prompt.strip()},
            {"role": "user", "content": user_prompt.strip()},
            {"role": "assistant", "content": assistant_reply.strip()},
        ]
        with sft_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"messages": messages}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def normalize_scope(scope: Optional[str]) -> str:
    """Normalize a domain memory scope into one of VALID_MEMORY_SCOPES."""
    up = str(scope or "GLOBAL").strip().upper()
    if up in VALID_MEMORY_SCOPES:
        return up
    if up in ("LIFE", "PERSONAL"):
        return "GENERAL"
    return "GLOBAL"


def infer_memory_scope(text: str) -> str:
    """Heuristically classify a remembered note into a domain scope."""
    q = text.lower()
    if any(k in q for k in ("spread", "trade", "btc", "nifty", "delta", "lot", "option", "stop", "tp", "margin", "blackout")):
        return "TRADING"
    if any(k in q for k in ("python", "sql", "snowflake", "databricks", "fastapi", "git", "pytest", "repo", "code")):
        return "DEV"
    if any(k in q for k in ("dasha", "natal", "lagna", "planet", "nakshatra", "transit", "coimbatore", "astro", "horoscope")):
        return "ASTRO"
    if any(k in q for k in ("cricket", "gym", "workout", "travel", "sip", "flight", "schedule")):
        return "GENERAL"
    return "GLOBAL"


class UnifiedMemoryFabric:
    """Hybrid persistent memory uniting core Markdown profile + scoped SQLite episodic facts."""

    def __init__(self, memory_path: Path = DEFAULT_MEMORY_PATH, db_path: Path = DEFAULT_MEMORY_DB):
        self.memory_path = memory_path
        self.db_path = db_path

    def _connect_sync(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.db_path), timeout=3.0)
        con.executescript(MEMORY_SCHEMA)
        return con

    def add_scoped_fact(
        self,
        fact: str,
        *,
        scope: Optional[str] = None,
        source: str = "user",
        confidence: float = 1.0,
    ) -> Dict[str, Any]:
        """Store an episodic or domain-specific fact cleanly isolated by domain scope."""
        clean = fact.strip()
        if not clean:
            return {"ok": False, "error": "Empty fact"}
        chosen_scope = normalize_scope(scope) if scope else infer_memory_scope(clean)
        ts = datetime.now(timezone.utc).isoformat()
        con = self._connect_sync()
        try:
            existing = con.execute(
                "SELECT id FROM domain_memories WHERE scope=? AND fact=? LIMIT 1",
                (chosen_scope, clean),
            ).fetchone()
            if existing:
                return {"ok": True, "duplicate": True, "id": existing[0], "scope": chosen_scope, "fact": clean}
            cur = con.execute(
                "INSERT INTO domain_memories (scope, fact, source, confidence, created_at) VALUES (?, ?, ?, ?, ?)",
                (chosen_scope, clean, source, float(confidence), ts),
            )
            con.commit()
            return {"ok": True, "id": int(cur.lastrowid or 0), "scope": chosen_scope, "fact": clean, "created_at": ts}
        finally:
            con.close()

    def get_scoped_facts(self, scope: str, *, include_global: bool = True, limit: int = 12) -> List[Dict[str, Any]]:
        """Retrieve facts belonging strictly to the requested domain scope (plus GLOBAL if enabled)."""
        norm = normalize_scope(scope)
        scopes = [norm] + (["GLOBAL"] if include_global and norm != "GLOBAL" else [])
        placeholders = ",".join("?" for _ in scopes)
        if not self.db_path.exists():
            return []
        con = self._connect_sync()
        try:
            rows = con.execute(
                f"SELECT id, scope, fact, source, confidence, created_at FROM domain_memories "
                f"WHERE scope IN ({placeholders}) ORDER BY id DESC LIMIT ?",
                (*scopes, limit),
            ).fetchall()
            return [
                {"id": r[0], "scope": r[1], "fact": r[2], "source": r[3], "confidence": r[4], "created_at": r[5]}
                for r in rows
            ]
        finally:
            con.close()

    def build_domain_memory_block(self, domain: str) -> str:
        """Assemble core Markdown profile plus domain-isolated episodic facts without cross-domain noise."""
        parts: List[str] = []
        core = load_personal_memory(self.memory_path)
        if core:
            parts.append(core)
        facts = self.get_scoped_facts(domain, include_global=True, limit=10)
        if facts:
            lines = [f"- [{f['scope']}] {f['fact']}" for f in facts]
            parts.append(f"Domain Episodic Memory ({normalize_scope(domain)}):\n" + "\n".join(lines))
        return "\n\n".join(parts).strip()

    def search_memory(self, query: str, *, scope: Optional[str] = None, limit: int = 8) -> Dict[str, Any]:
        """Hybrid search across personal_memory.md, SQLite domain_memories, and chat_journal."""
        tokens = [t for t in query.lower().split() if len(t) >= 2]
        hits: List[Dict[str, Any]] = []

        core = load_personal_memory(self.memory_path)
        for line in core.splitlines():
            clean = line.strip()
            if not clean:
                continue
            score = sum(1 for tok in tokens if tok in clean.lower()) if tokens else 1
            if score > 0:
                hits.append({"source": "personal_memory.md", "scope": "CORE", "score": score, "text": clean})

        if self.db_path.exists():
            con = self._connect_sync()
            try:
                norm = normalize_scope(scope) if scope else None
                rows = (
                    con.execute(
                        "SELECT scope, fact, created_at FROM domain_memories WHERE scope IN (?, 'GLOBAL') ORDER BY id DESC LIMIT 100",
                        (norm,),
                    ).fetchall()
                    if norm
                    else con.execute("SELECT scope, fact, created_at FROM domain_memories ORDER BY id DESC LIMIT 100").fetchall()
                )
                for sc, fact, ts in rows:
                    score = sum(1 for tok in tokens if tok in fact.lower()) if tokens else 1
                    if score > 0:
                        hits.append({"source": "domain_memories", "scope": sc, "score": score + 1, "text": fact, "created_at": ts})

                has_journal = con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='chat_journal'").fetchone()
                if has_journal:
                    jrows = con.execute("SELECT role, title, content, created_at FROM chat_journal ORDER BY id DESC LIMIT 120").fetchall()
                    for role, title, content, ts in jrows:
                        txt = str(content or "")
                        score = sum(1 for tok in tokens if tok in txt.lower()) if tokens else 0
                        if score > 0:
                            hits.append({"source": f"chat_journal:{role}", "scope": title, "score": score, "text": txt[:260], "created_at": ts})
            finally:
                con.close()

        hits.sort(key=lambda h: h["score"], reverse=True)
        return {"ok": True, "query": query, "count": min(len(hits), limit), "matches": hits[:limit]}
