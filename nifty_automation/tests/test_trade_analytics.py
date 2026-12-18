"""Tests for local trade analytics ledger + reset + FIFO pairing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gann import trade_analytics as ta
from gann import trade_reconcile as tr


@pytest.fixture
def analytics_db(tmp_path, monkeypatch):
    db = tmp_path / "analytics.db"
    monkeypatch.setenv("TRADE_ANALYTICS_DB", str(db))
    # Also point module defaults used via path arg
    ta.init_trade_ledger(str(db))
    # Minimal option_positions for reset tests
    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS option_positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT, option_type TEXT, strike REAL, security_id INTEGER,
            entry_ltp REAL, entry_time TEXT, current_ltp REAL, exit_ltp REAL,
            exit_time TEXT, pnl REAL, lot_size INTEGER, num_lots INTEGER,
            status TEXT, outcome TEXT, trade_mode TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS scalp_offer_journal (
            id INTEGER PRIMARY KEY, symbol TEXT, trade_date TEXT, offer_key TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS trade_intelligence_journal (
            id INTEGER PRIMARY KEY, symbol TEXT, trade_date TEXT, event_key TEXT,
            lifecycle TEXT, decision_json TEXT, created_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS live_trade_journal (
            id INTEGER PRIMARY KEY, order_id TEXT UNIQUE, message TEXT
        )
        """
    )
    conn.commit()
    conn.close()
    return str(db)


def test_pair_fills_fifo_basic():
    fills = [
        {"id": 1, "security_id": "111", "symbol": "NIFTY", "option_type": "CE", "strike": 22650,
         "side": "BUY", "qty": 65, "price": 50.0, "exchange_time": "2026-10-06 10:00:00", "order_id": "B1"},
        {"id": 2, "security_id": "111", "symbol": "NIFTY", "option_type": "CE", "strike": 22650,
         "side": "SELL", "qty": 65, "price": 62.0, "exchange_time": "2026-10-06 10:15:00", "order_id": "S1"},
    ]
    rounds = ta.pair_fills_to_rounds(fills)
    assert len(rounds) == 1
    assert rounds[0]["qty"] == 65
    assert rounds[0]["entry_avg"] == 50.0
    assert rounds[0]["exit_avg"] == 62.0
    assert rounds[0]["realized_pnl"] == pytest.approx(780.0)


def test_pair_fills_partial_scale():
    fills = [
        {"id": 1, "security_id": "222", "symbol": "NIFTY", "option_type": "PE", "strike": 22700,
         "side": "BUY", "qty": 130, "price": 40.0, "exchange_time": "10:00", "order_id": "B1"},
        {"id": 2, "security_id": "222", "symbol": "NIFTY", "option_type": "PE", "strike": 22700,
         "side": "SELL", "qty": 65, "price": 48.0, "exchange_time": "10:10", "order_id": "S1"},
        {"id": 3, "security_id": "222", "symbol": "NIFTY", "option_type": "PE", "strike": 22700,
         "side": "SELL", "qty": 65, "price": 52.0, "exchange_time": "10:20", "order_id": "S2"},
    ]
    rounds = ta.pair_fills_to_rounds(fills)
    assert len(rounds) == 2
    assert rounds[0]["realized_pnl"] == pytest.approx(520.0)  # (48-40)*65
    assert rounds[1]["realized_pnl"] == pytest.approx(780.0)  # (52-40)*65


def test_ingest_and_rebuild(analytics_db):
    trades = [
        {
            "orderId": "O1", "securityId": "999", "tradingSymbol": "NIFTY-22650-CE",
            "transactionType": "BUY", "tradedQuantity": 65, "tradedPrice": 55,
            "drvOptionType": "CE", "drvStrikePrice": 22650, "exchangeTime": "2026-10-06 11:00:00",
        },
        {
            "orderId": "O2", "securityId": "999", "tradingSymbol": "NIFTY-22650-CE",
            "transactionType": "SELL", "tradedQuantity": 65, "tradedPrice": 70,
            "drvOptionType": "CE", "drvStrikePrice": 22650, "exchangeTime": "2026-10-06 11:20:00",
        },
    ]
    out = tr.ingest_dhan_trades(trades, db_path=analytics_db)
    assert out["fills_inserted"] == 2
    assert out["rounds_upserted"] >= 1
    # Idempotent
    out2 = tr.ingest_dhan_trades(trades, db_path=analytics_db)
    assert out2["fills_inserted"] == 0
    summary = ta.summary_from_rounds(db_path=analytics_db)
    assert summary["total"] == 1
    assert summary["total_pnl"] == pytest.approx(975.0)  # (70-55)*65


def test_reset_requires_confirm(analytics_db):
    with pytest.raises(ValueError):
        ta.reset_analytics(confirm="NOPE", db_path=analytics_db)


def test_reset_paper_blocks_open_paper(analytics_db, tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(ta, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(ta, "WEIGHTS_PATH", tmp_path / "weights.json")
    monkeypatch.setattr(ta, "POSITION_RISK_PATH", tmp_path / "position_risk.json")
    monkeypatch.setattr(ta, "AUTO_FIRED_PATH", tmp_path / "auto_fired.json")
    conn = sqlite3.connect(analytics_db)
    conn.execute(
        """INSERT INTO option_positions
           (symbol, option_type, strike, security_id, entry_ltp, entry_time, lot_size, num_lots, status, trade_mode)
           VALUES ('NIFTY','CE',22650,1,50,'2026-10-06 10:00:00',65,1,'OPEN','paper')"""
    )
    conn.execute(
        """INSERT INTO option_positions
           (symbol, option_type, strike, security_id, entry_ltp, entry_time, lot_size, num_lots, status, trade_mode)
           VALUES ('NIFTY','PE',22700,2,40,'2026-10-05 10:00:00',65,1,'CLOSED','paper')"""
    )
    conn.execute("INSERT INTO live_trade_journal (order_id, message) VALUES ('KEEP','x')")
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError):
        ta.reset_analytics(confirm=ta.RESET_CONFIRM, db_path=analytics_db, force=False, scope="paper")

    out = ta.reset_analytics(
        confirm=ta.RESET_CONFIRM,
        db_path=analytics_db,
        force=True,
        scope="paper",
        reset_weights=False,
    )
    assert out["ok"] is True
    assert out["scope"] == "paper"
    assert Path(out["backup"]).exists()
    assert out["deleted"]["paper_positions"] >= 1
    assert out["start_capital"] == 10000.0
    # live journal kept
    import sqlite3 as sq

    c = sq.connect(analytics_db)
    n = c.execute("SELECT COUNT(*) FROM live_trade_journal").fetchone()[0]
    paper_left = c.execute(
        "SELECT COUNT(*) FROM option_positions WHERE trade_mode='paper'"
    ).fetchone()[0]
    c.close()
    assert n == 1
    assert paper_left == 0


def test_reset_paper_keeps_dhan_rounds(analytics_db, tmp_path, monkeypatch):
    monkeypatch.setattr(ta, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(ta, "POSITION_RISK_PATH", tmp_path / "position_risk.json")
    monkeypatch.setattr(ta, "AUTO_FIRED_PATH", tmp_path / "auto_fired.json")
    # Seed a dhan round + a paper round
    with ta._connect(analytics_db) as conn:
        conn.execute(
            """INSERT INTO trade_rounds
               (round_key, security_id, symbol, option_type, strike, qty, entry_avg, exit_avg,
                entry_time, exit_time, gross_pnl, realized_pnl, source, created_at, updated_at)
               VALUES ('dhan1','1','NIFTY','CE',22000,65,10,12,'t1','t2',130,130,'dhan_reconcile','now','now')"""
        )
        conn.execute(
            """INSERT INTO trade_rounds
               (round_key, security_id, symbol, option_type, strike, qty, entry_avg, exit_avg,
                entry_time, exit_time, gross_pnl, realized_pnl, source, created_at, updated_at)
               VALUES ('paper1','2','NIFTY','PE',22100,65,20,18,'t1','t2',-130,-130,'paper','now','now')"""
        )
        conn.commit()
    out = ta.reset_analytics(
        confirm=ta.RESET_CONFIRM,
        db_path=analytics_db,
        scope="paper",
        reset_weights=False,
        reset_auto_fired=False,
    )
    assert out["ok"] is True
    rows = ta.list_rounds(db_path=analytics_db, limit=50)
    assert len(rows) == 1
    assert rows[0]["source"] == "dhan_reconcile"


def test_record_paper_round(analytics_db):
    ok = ta.record_paper_round(
        position_id=99,
        symbol="NIFTY",
        option_type="CE",
        strike=22650,
        qty=65,
        entry_avg=50.0,
        exit_avg=60.0,
        entry_time="2026-10-06 10:00:00",
        exit_time="2026-10-06 10:30:00",
        realized_pnl=650.0,
        outcome="MANUAL_EXIT",
        context={"active_engine": "gann_square", "tag": "manual_paper"},
        db_path=analytics_db,
    )
    assert ok is True
    rows = ta.list_rounds(source="paper", db_path=analytics_db)
    assert len(rows) == 1
    assert rows[0]["realized_pnl"] == 650.0
    assert rows[0]["source"] == "paper"
    sm = ta.summary_from_rounds(source="paper", db_path=analytics_db)
    assert sm["total"] == 1
    assert sm["total_pnl"] == 650.0


def test_csv_export(analytics_db):
    trades = [
        {
            "orderId": "A", "securityId": "1", "tradingSymbol": "NIFTY-CE",
            "transactionType": "BUY", "tradedQuantity": 65, "tradedPrice": 10,
            "drvOptionType": "CE", "drvStrikePrice": 22000, "exchangeTime": "t1",
        },
        {
            "orderId": "B", "securityId": "1", "tradingSymbol": "NIFTY-CE",
            "transactionType": "SELL", "tradedQuantity": 65, "tradedPrice": 12,
            "drvOptionType": "CE", "drvStrikePrice": 22000, "exchangeTime": "t2",
        },
    ]
    tr.ingest_dhan_trades(trades, db_path=analytics_db)
    csv_text = ta.export_rounds_csv(db_path=analytics_db)
    assert "realized_pnl" in csv_text
    assert "NIFTY" in csv_text
