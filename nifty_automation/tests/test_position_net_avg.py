"""Broker-style net positions: average entry, mode isolation, PnL."""

from __future__ import annotations

import sqlite3

from gann.cockpit_view import build_position_block
from webapp import app as webapp_app


def test_weighted_avg_entry():
    assert webapp_app._weighted_avg_entry(100.0, 65, 120.0, 65) == 110.0
    assert abs(webapp_app._weighted_avg_entry(100.0, 130, 80.0, 65) - (100 * 130 + 80 * 65) / 195) < 1e-9


def test_consolidate_merges_same_strike_same_mode_only(tmp_path, monkeypatch):
    db = tmp_path / "pos.db"
    monkeypatch.setattr(webapp_app, "DB_PATH", str(db))
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE option_positions (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          symbol TEXT, option_type TEXT, strike REAL, security_id INTEGER,
          entry_ltp REAL, entry_time TEXT, exit_ltp REAL, exit_time TEXT,
          current_ltp REAL, lot_size INTEGER, num_lots INTEGER,
          status TEXT, outcome TEXT, pnl REAL, trade_mode TEXT
        )
        """
    )
    # Two paper CE 23500 + one live CE 23500 (must NOT merge across modes)
    cur.executemany(
        """
        INSERT INTO option_positions
        (symbol, option_type, strike, security_id, entry_ltp, entry_time, current_ltp,
         lot_size, num_lots, status, trade_mode, pnl)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        [
            ("NIFTY", "CE", 23500, 1, 100.0, "2026-01-01", 110.0, 65, 1, "OPEN", "paper", 0),
            ("NIFTY", "CE", 23500, 1, 120.0, "2026-01-01", 110.0, 65, 1, "OPEN", "paper", 0),
            ("NIFTY", "CE", 23500, 9, 90.0, "2026-01-01", 95.0, 65, 1, "OPEN", "live", 0),
        ],
    )
    conn.commit()
    n = webapp_app._consolidate_mode_open_nets(cur, symbol="NIFTY", trade_mode="paper")
    conn.commit()
    assert n == 1
    cur.execute(
        "SELECT COUNT(*) AS c FROM option_positions WHERE status='OPEN' AND trade_mode='paper'"
    )
    assert cur.fetchone()["c"] == 1
    cur.execute(
        "SELECT entry_ltp, lot_size, num_lots FROM option_positions WHERE status='OPEN' AND trade_mode='paper'"
    )
    row = dict(cur.fetchone())
    assert row["entry_ltp"] == 110.0
    assert row["lot_size"] == 130
    assert row["num_lots"] == 2
    cur.execute(
        "SELECT COUNT(*) AS c FROM option_positions WHERE status='OPEN' AND trade_mode='live'"
    )
    assert cur.fetchone()["c"] == 1  # live untouched
    conn.close()


def test_build_position_block_paper_pnl_and_no_invented_sl():
    block = build_position_block(
        {
            "id": 1,
            "symbol": "NIFTY",
            "option_type": "CE",
            "strike": 23500,
            "entry_ltp": 100.0,
            "current_ltp": 110.0,
            "lot_size": 130,
            "num_lots": 2,
            "trade_mode": "paper",
            "source": "local",
        }
    )
    assert block["avg"] == 100.0
    assert block["entry"] == 100.0
    assert block["mark"] == 110.0
    assert block["qty"] == 130
    assert block["pnl"] == 1300.0  # (110-100)*130
    assert block["trade_mode"] == "paper"
    assert block["sl"] is None
    assert block["target"] is None


def test_build_position_block_keeps_dhan_pnl():
    block = build_position_block(
        {
            "symbol": "NIFTY",
            "option_type": "PE",
            "strike": 23400,
            "entry_ltp": 50.0,
            "buy_avg": 50.0,
            "current_ltp": 45.0,
            "qty": 65,
            "lot_size": 65,
            "num_lots": 1,
            "pnl": -325.0,
            "pnl_source": "dhan",
            "source": "dhan",
            "trade_mode": "live",
        }
    )
    assert block["trade_mode"] == "live"
    assert block["pnl"] == -325.0
    assert block["pnl_source"] == "dhan"
    assert block["avg"] == 50.0


def test_build_position_block_explicit_sl_kept():
    block = build_position_block(
        {
            "symbol": "NIFTY",
            "option_type": "CE",
            "strike": 23500,
            "entry_ltp": 100.0,
            "current_ltp": 105.0,
            "lot_size": 65,
            "sl": 88.0,
            "target": 130.0,
            "trade_mode": "paper",
        }
    )
    assert block["sl"] == 88.0
    assert block["target"] == 130.0


def test_normalize_trade_mode_never_blends():
    assert webapp_app._normalize_trade_mode("LIVE") == "live"
    assert webapp_app._normalize_trade_mode("paper") == "paper"
    assert webapp_app._normalize_trade_mode("weird") == "paper"
