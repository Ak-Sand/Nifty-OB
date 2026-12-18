import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from agents.dashboard_agent import (
    CodeEdit,
    DashboardAgentPlan,
    apply_verified_file_edit,
)
from agents.ollama_client import ask_json
from config.settings import get_settings
from dashboard.app import app
from memory.daily_journal import record_daily_entry
from quant.session_schedule import in_blackout_window
from schemas.contracts import StrategistSignal
from storage.database import Database


def test_updated_ist_triggers_avoid_blackout_windows():
    s = get_settings()
    assert s.trigger_times_ist == ["09:30", "13:50", "19:35"]
    # 09:30 IST = 04:00 UTC; 13:50 IST = 08:20 UTC; 19:35 IST = 14:05 UTC
    for h_utc, m_utc in [(4, 0), (8, 20), (14, 5)]:
        dt = datetime(2026, 11, 30, h_utc, m_utc, tzinfo=timezone.utc)
        blocked, reason = in_blackout_window(
            dt,
            us_cash_open_block_utc=s.us_cash_open_block_utc,
            funding_block_minutes=s.funding_block_minutes,
        )
        assert blocked is False, f"Unexpected blackout at {h_utc:02d}:{m_utc:02d} UTC: {reason}"


def test_daily_journal_and_ollama_desktop_sync(tmp_path: Path):
    async def _run():
        ollama_db = tmp_path / "ollama_desktop.db"
        con = sqlite3.connect(str(ollama_db))
        con.executescript(
            """
            CREATE TABLE chats (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, browser_state TEXT);
            CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL DEFAULT '', thinking TEXT NOT NULL DEFAULT '', stream BOOLEAN NOT NULL DEFAULT 0, model_name TEXT, model_cloud BOOLEAN, model_ollama_host BOOLEAN, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, thinking_time_start TIMESTAMP, thinking_time_end TIMESTAMP, tool_result TEXT);
            """
        )
        con.close()

        db = Database(tmp_path / "atm.db")
        await db.connect()
        daily_dir = tmp_path / "daily"
        now = datetime(2026, 11, 30, 4, 5, tzinfo=timezone.utc)  # 09:35 IST

        day = await record_daily_entry(
            db,
            "user",
            "Analyze BTC market",
            title="Market Trigger",
            ollama_db_path=ollama_db,
            daily_dir=daily_dir,
            now_utc=now,
        )
        await record_daily_entry(
            db,
            "assistant",
            "Condition: HIGH_IV_BEARISH",
            title="Strategist Analysis",
            model_name="qwen2.5-coder",
            ollama_db_path=ollama_db,
            daily_dir=daily_dir,
            now_utc=now,
        )

        assert day == "2026-11-30"
        days = await db.journal_days()
        assert days[0]["day_ist"] == "2026-11-30"
        assert days[0]["count"] == 2

        md_text = (daily_dir / "2026-11-30.md").read_text(encoding="utf-8")
        assert "Analyze BTC market" in md_text
        assert "HIGH_IV_BEARISH" in md_text

        con = sqlite3.connect(str(ollama_db))
        chats = con.execute("SELECT title FROM chats").fetchall()
        msgs = con.execute("SELECT role, content, model_name FROM messages ORDER BY id ASC").fetchall()
        con.close()
        assert chats == [("Project ATM — 2026-11-30",)]
        assert len(msgs) == 2
        assert msgs[0][0] == "user"
        assert msgs[1][0] == "assistant" and msgs[1][2] == "qwen2.5-coder"

        await db.close()

    asyncio.run(_run())


def test_code_edit_security_and_rollback(tmp_path: Path):
    # Reject .env path
    res_env = apply_verified_file_edit(".env", [CodeEdit(target="a", replacement="b")], run_tests_gate=False)
    assert res_env["ok"] is False

    # Test rollback on failing test gate
    with patch("agents.dashboard_agent._run_tests", return_value=(False, "1 failed")):
        res_fail = apply_verified_file_edit(
            "prompts/strategist_system.txt",
            [CodeEdit(target="Project ATM", replacement="Project ATM TEST")],
            run_tests_gate=True,
        )
        assert res_fail["ok"] is False
        assert res_fail.get("rolled_back") is True


def test_llm_trace_logging(tmp_path: Path):
    async def _run():
        trace_file = tmp_path / "llm_trace.jsonl"
        settings = get_settings().model_copy(update={"ollama_host": "http://localhost:11434"})
        fake_resp = type(
            "Resp",
            (),
            {
                "status_code": 200,
                "json": lambda self: {
                    "message": {
                        "content": json.dumps(
                            {
                                "bias_accepted": "bear",
                                "backdrop": "risk_off",
                                "event_risk": "clear",
                                "narrative": "Bearish test",
                            }
                        )
                    }
                },
            },
        )()

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                pass

            async def post(self, *a, **kw):
                return fake_resp

        with patch("agents.ollama_client.TRACE_PATH", trace_file), \
             patch("akash_llm.client.httpx.AsyncClient", return_value=_Client()):
            res = await ask_json(settings, "SYS", "USR", StrategistSignal, role="test_role")
            assert res is not None
        lines = trace_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        rec = json.loads(lines[0])
        assert rec["role"] == "test_role"
        assert rec["system_prompt"] == "SYS"
        assert rec["user_prompt"] == "USR"

    asyncio.run(_run())


def test_dashboard_agent_endpoint(tmp_path: Path):
    s = get_settings().model_copy(update={"dashboard_token": "tok-1"})
    db_file = tmp_path / "dash_test.db"

    async def _init():
        d = Database(db_file)
        await d.connect()
        await d.close()

    asyncio.run(_init())
    s_with_db = type("S", (), {**s.model_dump(), "rest_base": s.rest_base, "ws_base": s.ws_base, "db_path": db_file})()

    with patch("dashboard.app.get_settings", return_value=s_with_db), \
         patch("dashboard.app.run_dashboard_agent", new=AsyncMock(return_value=(DashboardAgentPlan(reply="All good", mode="answer"), True, {}))), \
         patch("memory.daily_journal.OLLAMA_APP_DB", tmp_path / "missing_ollama.db"), \
         patch("memory.daily_journal.DAILY_DIR", tmp_path / "daily"):
        client = TestClient(app)
        r = client.post("/api/agent/chat", json={"prompt": "status?"}, headers={"X-Dashboard-Token": "tok-1"})
        assert r.status_code == 200
        assert r.json()["reply"] == "All good"

        j = client.get("/api/journal")
        assert j.status_code == 200
        assert len(j.json()["entries"]) >= 2

        st = client.get("/api/status")
        assert st.status_code == 200
        assert "market_summary" in st.json()


def test_desk_outcome_and_payoff_summary_saved(tmp_path: Path):
    async def _run():
        from agents.principal import Principal
        from main import try_deploy
        from schemas.contracts import StrategyName
        from tests.test_workflow_cycle import _FakeDeltaClient

        settings = get_settings().model_copy(
            update={"dry_run": True, "starting_capital": 50.0, "min_win_probability": 0.65}
        )
        db = Database(tmp_path / "outcome.db")
        await db.connect()
        principal = Principal(50.0, rearm_cooldown_minutes=30)

        from datetime import timedelta
        exp = (datetime.now(timezone.utc) + timedelta(days=14)).strftime("%d%m%y")
        client = _FakeDeltaClient(exp, spot=66000.0, decay_factor=1.0)

        # Case 1: Stand aside -> saves NOT_PLACED desk_outcome
        stand_aside_sig = StrategistSignal(
            market_condition="SHOCK_BLACKOUT",
            bias_accepted="conflict",
            backdrop="neutral",
            event_risk="blackout",
            candidate_strategies=[],
            narrative="Shock event blackout",
        )
        with patch("main.structure_signal", new=AsyncMock(return_value=(stand_aside_sig, {"llm_used": True, "source": "ollama"}))), \
             patch("memory.daily_journal.OLLAMA_APP_DB", tmp_path / "missing_ollama.db"), \
             patch("memory.daily_journal.DAILY_DIR", tmp_path / "daily"):
            ok = await try_deploy(db, client, principal, settings, force=False, bypass_schedule=True)
            assert ok is False

        cur = await db.db.execute("SELECT payload FROM agent_decisions WHERE agent='desk_outcome' ORDER BY id DESC LIMIT 1")
        row = await cur.fetchone()
        assert row is not None
        out1 = json.loads(row[0])
        assert out1["placed"] is False and out1["status"] == "NOT_PLACED"

        # Case 2: Placed -> saves plan legs + breakevens + PLACED desk_outcome
        bull_sig = StrategistSignal(
            market_condition="HIGH_IV_BEARISH",
            bias_accepted="bear",
            backdrop="risk_off",
            event_risk="clear",
            candidate_strategies=[StrategyName.BEAR_CALL_SPREAD],
            narrative="Bearish high IV",
        )
        with patch("main.structure_signal", new=AsyncMock(return_value=(bull_sig, {"llm_used": True, "source": "ollama"}))), \
             patch("main.entry_decision", new=AsyncMock(return_value=(True, "Confirmed", {"llm_used": True, "source": "ollama"}))), \
             patch("memory.daily_journal.OLLAMA_APP_DB", tmp_path / "missing_ollama.db"), \
             patch("memory.daily_journal.DAILY_DIR", tmp_path / "daily"):
            ok2 = await try_deploy(db, client, principal, settings, force=False, bypass_schedule=True)
            assert ok2 is True

        cur = await db.db.execute("SELECT payload FROM agent_decisions WHERE agent='probability_scorer' ORDER BY id DESC LIMIT 1")
        ps = json.loads((await cur.fetchone())[0])
        assert len(ps["evaluations"][0]["plan"]["legs"]) == 2
        assert len(ps["evaluations"][0]["plan"]["breakevens"]) == 1

        cur = await db.db.execute("SELECT payload FROM agent_decisions WHERE agent='desk_outcome' ORDER BY id DESC LIMIT 1")
        out2 = json.loads((await cur.fetchone())[0])
        assert out2["placed"] is True and out2["status"] == "PLACED"

        await db.close()

    asyncio.run(_run())


def test_two_way_ollama_sync_and_new_chat_session(tmp_path: Path):
    async def _run():
        from memory.daily_journal import sync_from_ollama_desktop

        ollama_db = tmp_path / "ollama_desktop.db"
        con = sqlite3.connect(str(ollama_db))
        con.executescript(
            """
            CREATE TABLE chats (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, browser_state TEXT);
            CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL DEFAULT '', thinking TEXT NOT NULL DEFAULT '', stream BOOLEAN NOT NULL DEFAULT 0, model_name TEXT, model_cloud BOOLEAN, model_ollama_host BOOLEAN, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, thinking_time_start TIMESTAMP, thinking_time_end TIMESTAMP, tool_result TEXT);
            INSERT INTO chats (id, title, created_at) VALUES ('cid-1', 'Project ATM — 2026-11-30', '2026-11-30 22:00:00+05:30');
            INSERT INTO messages (chat_id, role, content, model_name, created_at) VALUES ('cid-1', 'user', 'What is blackout?', '', '2026-11-30 22:01:00+05:30');
            INSERT INTO messages (chat_id, role, content, model_name, created_at) VALUES ('cid-1', 'assistant', 'Blackout pauses entries around funding/US open.', 'qwen2.5-coder', '2026-11-30 22:01:05+05:30');
            """
        )
        con.close()

        db = Database(tmp_path / "sync.db")
        await db.connect()

        # First sync imports the 2 Ollama desktop messages
        imported = await sync_from_ollama_desktop(db, db_path=ollama_db)
        assert imported == 2
        entries = await db.journal_by_session("2026-11-30")
        assert len(entries) == 2
        assert entries[0]["content"] == "What is blackout?"

        # Second sync is idempotent (0 duplicates)
        assert await sync_from_ollama_desktop(db, db_path=ollama_db) == 0

        # New custom chat session stays isolated from daily log
        await record_daily_entry(
            db,
            "user",
            "Fresh question",
            session_id="chat-20261130-230000",
            ollama_db_path=ollama_db,
            daily_dir=tmp_path / "daily",
        )
        new_entries = await db.journal_by_session("chat-20261130-230000")
        assert len(new_entries) == 1
        # Sync back from Ollama must NOT duplicate Project ATM's own synced message
        assert await sync_from_ollama_desktop(db, db_path=ollama_db) == 0

        await db.close()

    asyncio.run(_run())

    # Test /api/journal/new endpoint
    s = get_settings().model_copy(update={"dashboard_token": "tok-1"})
    db_file = tmp_path / "newchat_api.db"

    async def _init():
        d = Database(db_file)
        await d.connect()
        await d.close()

    asyncio.run(_init())
    s_obj = type("S", (), {**s.model_dump(), "rest_base": s.rest_base, "ws_base": s.ws_base, "db_path": db_file})()
    with patch("dashboard.app.get_settings", return_value=s_obj), \
         patch("dashboard.app.OLLAMA_APP_DB", tmp_path / "missing_ollama.db"), \
         patch("memory.daily_journal.DAILY_DIR", tmp_path / "daily"):
        client = TestClient(app)
        res = client.post("/api/journal/new", headers={"X-Dashboard-Token": "tok-1"})
        assert res.status_code == 200
        assert res.json()["session_id"].startswith("chat-")
