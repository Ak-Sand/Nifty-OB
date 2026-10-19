"""Shared fixtures: import the real app module against a throwaway database."""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

os.environ.setdefault("DHAN_CLIENT_ID", "test-client")
os.environ.setdefault("DHAN_ACCESS_TOKEN", "test-token")


@pytest.fixture(scope="session")
def app_module():
    try:
        import webapp.app as app_module  # noqa: PLC0415 — heavy import, session scoped
    except Exception as exc:  # pragma: no cover - environment guard
        # The dashboard pulls in native deps (TA-Lib, xgboost). Skip rather than
        # fail where they are unavailable; the trading machine always has them.
        pytest.skip(f"webapp.app unavailable in this environment: {exc}")

    return app_module


@pytest.fixture
def temp_db(tmp_path, app_module, monkeypatch):
    """Point the app at an isolated positions DB so tests never touch live data."""
    db_path = tmp_path / "test_positions.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE option_positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT, option_type TEXT, strike REAL, security_id INTEGER,
            entry_ltp REAL, entry_time TEXT, current_ltp REAL, exit_ltp REAL,
            exit_time TEXT, pnl REAL, lot_size INTEGER, num_lots INTEGER,
            status TEXT, outcome TEXT, trade_mode TEXT
        )
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(app_module, "DB_PATH", str(db_path))
    monkeypatch.setattr(app_module, "_POSITION_RISK_FILE", tmp_path / "position_risk.json")
    monkeypatch.setattr(app_module, "_POSITION_RISK", {}, raising=False)
    app_module.OPTION_LTP_CACHE.clear()
    app_module.OPTION_TICK_TS.clear()
    app_module._oc_subscribed_ids.clear()
    app_module._oc_sec_id_meta.clear()
    with app_module._EXIT_CLAIMS_LOCK:
        app_module._EXIT_CLAIMS.clear()
        if hasattr(app_module, "_EXIT_CLAIM_TS"):
            app_module._EXIT_CLAIM_TS.clear()
    app_module._EXIT_RETRY_AFTER.clear()
    return str(db_path)


@pytest.fixture
def open_position(temp_db, app_module):
    """Insert one OPEN live position and return its id."""

    def _insert(
        symbol: str = "NIFTY",
        option_type: str = "CE",
        strike: float = 24500.0,
        security_id: int = 111111,
        entry_ltp: float = 100.0,
        current_ltp: float = 100.0,
        lot_size: int = 75,
        num_lots: int = 1,
        trade_mode: str = "live",
    ) -> int:
        conn = sqlite3.connect(temp_db)
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO option_positions
              (symbol, option_type, strike, security_id, entry_ltp, entry_time,
               current_ltp, lot_size, num_lots, status, trade_mode)
            VALUES (?, ?, ?, ?, ?, '2026-08-17 10:00:00', ?, ?, ?, 'OPEN', ?)
            """,
            (symbol, option_type, strike, security_id, entry_ltp, current_ltp,
             lot_size, num_lots, trade_mode),
        )
        pos_id = cur.lastrowid
        conn.commit()
        conn.close()
        return int(pos_id)

    return _insert
