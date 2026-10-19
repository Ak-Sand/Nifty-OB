"""Local trade analytics ledger — fills, rounds, reset, and summaries.

Dhan broker fills are the source of truth for PnL. option_positions remain a
live mirror; trade_rounds drive analytics.
"""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

IST = timezone(timedelta(hours=5, minutes=30))
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = PROJECT_ROOT / "data" / "trading_metrics.db"
BACKUP_DIR = PROJECT_ROOT / "data" / "backups"
WEIGHTS_PATH = PROJECT_ROOT / "models" / "scalp_adaptive_weights.json"
POSITION_RISK_PATH = PROJECT_ROOT / "data" / "position_risk.json"
AUTO_FIRED_PATH = PROJECT_ROOT / "data" / "auto_cockpit_fired.json"

RESET_CONFIRM = "RESET_ANALYTICS"


def _db_path(path: Optional[str] = None) -> Path:
    if path:
        return Path(path)
    env = os.getenv("TRADE_ANALYTICS_DB", "").strip()
    if env:
        return Path(env)
    return DEFAULT_DB


def _connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    p = _db_path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    return conn


def _num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return float(default)
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _now_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


def init_trade_ledger(db_path: Optional[str] = None) -> None:
    """Create trade_fills / trade_rounds and extend option_positions columns."""
    with _connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trade_fills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fill_key TEXT NOT NULL UNIQUE,
                order_id TEXT DEFAULT '',
                security_id TEXT DEFAULT '',
                symbol TEXT DEFAULT '',
                option_type TEXT DEFAULT '',
                strike REAL DEFAULT 0,
                trading_symbol TEXT DEFAULT '',
                side TEXT NOT NULL,
                qty INTEGER DEFAULT 0,
                price REAL DEFAULT 0,
                value REAL DEFAULT 0,
                exchange_time TEXT DEFAULT '',
                product TEXT DEFAULT '',
                source TEXT DEFAULT 'dhan_tradebook',
                raw_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trade_fills_sec ON trade_fills(security_id, exchange_time)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trade_fills_sym ON trade_fills(symbol, exchange_time)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trade_rounds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                round_key TEXT NOT NULL UNIQUE,
                security_id TEXT DEFAULT '',
                symbol TEXT DEFAULT '',
                option_type TEXT DEFAULT '',
                strike REAL DEFAULT 0,
                trading_symbol TEXT DEFAULT '',
                product TEXT DEFAULT '',
                qty INTEGER DEFAULT 0,
                entry_avg REAL DEFAULT 0,
                exit_avg REAL DEFAULT 0,
                entry_time TEXT DEFAULT '',
                exit_time TEXT DEFAULT '',
                gross_pnl REAL DEFAULT 0,
                realized_pnl REAL DEFAULT 0,
                entry_order_ids TEXT DEFAULT '[]',
                exit_order_ids TEXT DEFAULT '[]',
                outcome TEXT DEFAULT '',
                position_id INTEGER,
                context_json TEXT,
                source TEXT DEFAULT 'dhan_reconcile',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trade_rounds_exit ON trade_rounds(exit_time)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trade_rounds_sym ON trade_rounds(symbol, exit_time)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trade_rounds_sec ON trade_rounds(security_id)"
        )
        # Extend option_positions with broker link columns
        for col, ddl in [
            ("entry_order_id", "TEXT DEFAULT ''"),
            ("exit_order_id", "TEXT DEFAULT ''"),
            ("trading_symbol", "TEXT DEFAULT ''"),
            ("product", "TEXT DEFAULT ''"),
            ("context_json", "TEXT"),
        ]:
            try:
                conn.execute(f"ALTER TABLE option_positions ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError:
                pass
        conn.commit()


def backup_db(db_path: Optional[str] = None) -> Path:
    src = _db_path(db_path)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    dest = BACKUP_DIR / f"trading_metrics_{stamp}.db"
    if src.exists():
        shutil.copy2(str(src), str(dest))
        logger.info(f"Analytics DB backed up → {dest}")
    else:
        dest.write_bytes(b"")
        logger.warning(f"No DB at {src}; wrote empty backup marker {dest}")
    return dest


def count_open_live(db_path: Optional[str] = None) -> int:
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM option_positions WHERE status='OPEN' AND trade_mode='live'"
        ).fetchone()
        return int(row["n"] if row else 0)


def count_open_paper(db_path: Optional[str] = None) -> int:
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM option_positions WHERE status='OPEN' AND trade_mode='paper'"
        ).fetchone()
        return int(row["n"] if row else 0)


def reset_analytics(
    *,
    confirm: str,
    keep_live_journal: bool = True,
    force: bool = False,
    db_path: Optional[str] = None,
    reset_weights: bool = True,
    reset_position_risk: bool = True,
    reset_auto_fired: bool = True,
    scope: str = "paper",
) -> Dict[str, Any]:
    """Reset analytics. scope=paper (default) clears paper only; scope=all also wipes Dhan ledger.

    Keeps live_trade_journal by default. Refuses if OPEN positions block the scope unless force.
    """
    if str(confirm or "") != RESET_CONFIRM:
        raise ValueError(f'confirm must be "{RESET_CONFIRM}"')

    scope_n = str(scope or "paper").strip().lower()
    if scope_n not in ("paper", "all"):
        raise ValueError('scope must be "paper" or "all"')

    init_trade_ledger(db_path)
    open_live = count_open_live(db_path)
    open_paper = count_open_paper(db_path)
    if scope_n == "paper":
        if open_paper > 0 and not force:
            raise RuntimeError(
                f"{open_paper} OPEN paper position(s) — pass force=true to reset anyway"
            )
    else:
        if open_live > 0 and not force:
            raise RuntimeError(
                f"{open_live} OPEN live position(s) — pass force=true to reset anyway"
            )

    backup = backup_db(db_path)
    counts: Dict[str, int] = {}
    with _connect(db_path) as conn:
        cur = conn.cursor()

        def _del(sql: str, key: str) -> None:
            try:
                cur.execute(sql)
                counts[key] = cur.rowcount if cur.rowcount >= 0 else 0
            except sqlite3.OperationalError as e:
                counts[key] = 0
                logger.debug(f"reset skip {key}: {e}")

        _del("DELETE FROM option_positions WHERE trade_mode = 'paper'", "paper_positions")
        _del("DELETE FROM scalp_offer_journal", "scalp_offer_journal")
        _del("DELETE FROM trade_intelligence_journal", "trade_intelligence_journal")
        # Paper ledger only by default — preserve Dhan-backed live rounds/fills
        _del("DELETE FROM trade_fills WHERE source = 'paper'", "paper_fills")
        _del("DELETE FROM trade_rounds WHERE source = 'paper'", "paper_rounds")
        if scope_n == "all":
            _del("DELETE FROM trade_fills", "trade_fills")
            _del("DELETE FROM trade_rounds", "trade_rounds")
        if not keep_live_journal:
            _del("DELETE FROM live_trade_journal", "live_trade_journal")
        else:
            counts["live_trade_journal"] = 0
        conn.commit()

    weights_reset = False
    if reset_weights:
        try:
            from gann.scalp_journal import DEFAULT_WEIGHTS, save_adaptive_weights

            w = dict(DEFAULT_WEIGHTS)
            w["updated_at"] = _now_ist()
            save_adaptive_weights(w)
            weights_reset = True
        except Exception as e:
            logger.warning(f"weights reset failed: {e}")

    risk_trimmed = 0
    if reset_position_risk:
        try:
            keep_ids: set = set()
            with _connect(db_path) as conn:
                rows = conn.execute(
                    "SELECT id FROM option_positions WHERE status='OPEN' AND trade_mode='live'"
                ).fetchall()
                keep_ids = {str(r["id"]) for r in rows}
            if POSITION_RISK_PATH.exists():
                data = json.loads(POSITION_RISK_PATH.read_text(encoding="utf-8") or "{}")
                if not isinstance(data, dict):
                    data = {}
                trimmed = {k: v for k, v in data.items() if str(k) in keep_ids}
                risk_trimmed = len(data) - len(trimmed)
                POSITION_RISK_PATH.write_text(json.dumps(trimmed, indent=2), encoding="utf-8")
            else:
                POSITION_RISK_PATH.parent.mkdir(parents=True, exist_ok=True)
                POSITION_RISK_PATH.write_text("{}", encoding="utf-8")
        except Exception as e:
            logger.warning(f"position_risk trim failed: {e}")

    auto_cleared = False
    if reset_auto_fired:
        try:
            path = Path(os.getenv("AUTO_LIVE_FIRED_PATH", "") or AUTO_FIRED_PATH)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {"keys": [], "day_locks": [], "records": [], "updated_at": _now_ist()},
                    indent=2,
                ),
                encoding="utf-8",
            )
            auto_cleared = True
        except Exception as e:
            logger.warning(f"auto_cockpit_fired clear failed: {e}")

    out = {
        "ok": True,
        "backup": str(backup),
        "deleted": counts,
        "scope": scope_n,
        "open_live_at_reset": open_live,
        "open_paper_at_reset": open_paper,
        "force": bool(force),
        "keep_live_journal": bool(keep_live_journal),
        "weights_reset": weights_reset,
        "position_risk_trimmed": risk_trimmed,
        "auto_fired_cleared": auto_cleared,
        "start_capital": float(os.getenv("TJ_START_CAPITAL", "10000") or 10000),
        "ts": _now_ist(),
    }
    logger.info(f"Analytics reset complete: {out}")
    return out


def record_paper_round(
    *,
    position_id: Optional[int],
    symbol: str,
    option_type: str,
    strike: float,
    qty: int,
    entry_avg: float,
    exit_avg: float,
    entry_time: str,
    exit_time: str,
    realized_pnl: float,
    outcome: str = "MANUAL_EXIT",
    security_id: str = "",
    trading_symbol: str = "",
    context: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> bool:
    """Upsert a closed paper round-trip into trade_rounds (source=paper)."""
    init_trade_ledger(db_path)
    qty_i = int(qty or 0)
    if qty_i <= 0:
        return False
    pid = int(position_id or 0)
    round_key = f"paper|{pid}|{entry_time}|{exit_time}|{qty_i}|{entry_avg}|{exit_avg}"
    ctx_json = json.dumps(context, default=str) if context else None
    rnd = {
        "round_key": round_key,
        "security_id": str(security_id or ""),
        "symbol": str(symbol or "").upper(),
        "option_type": str(option_type or "").upper(),
        "strike": _num(strike),
        "trading_symbol": str(trading_symbol or ""),
        "product": "PAPER",
        "qty": qty_i,
        "entry_avg": _num(entry_avg),
        "exit_avg": _num(exit_avg),
        "entry_time": str(entry_time or ""),
        "exit_time": str(exit_time or ""),
        "gross_pnl": round(_num(realized_pnl), 2),
        "realized_pnl": round(_num(realized_pnl), 2),
        "entry_order_ids": "[]",
        "exit_order_ids": "[]",
        "outcome": str(outcome or ""),
        "position_id": pid or None,
        "context_json": ctx_json,
        "source": "paper",
    }
    with _connect(db_path) as conn:
        ok = upsert_round(conn, rnd)
        conn.commit()
        return ok


def fill_key_from_trade(t: Dict[str, Any]) -> str:
    """Stable unique key for a Dhan trade-book row."""
    order_id = str(t.get("orderId") or t.get("order_id") or "").strip()
    sec = str(t.get("securityId") or t.get("security_id") or "").strip()
    side = str(t.get("transactionType") or t.get("txnType") or t.get("side") or "").upper()
    qty = int(_num(t.get("tradedQuantity") or t.get("quantity") or t.get("filledQty")))
    price = round(_num(t.get("tradedPrice") or t.get("price") or t.get("averageTradedPrice")), 4)
    et = str(
        t.get("exchangeTime")
        or t.get("exchange_time")
        or t.get("createTime")
        or t.get("orderTime")
        or ""
    ).strip()
    trade_id = str(t.get("exchangeTradeId") or t.get("tradeId") or t.get("trade_id") or "").strip()
    if trade_id:
        return f"{order_id}|{trade_id}|{sec}|{side}|{qty}|{price}"
    return f"{order_id}|{sec}|{side}|{qty}|{price}|{et}"


def normalize_dhan_trade(t: Dict[str, Any]) -> Dict[str, Any]:
    """Map a raw Dhan trade-book dict into fill fields."""
    side = str(t.get("transactionType") or t.get("txnType") or t.get("side") or "").upper()
    if side in ("B", "BUY"):
        side = "BUY"
    elif side in ("S", "SELL"):
        side = "SELL"
    qty = int(_num(t.get("tradedQuantity") or t.get("quantity") or t.get("filledQty")))
    price = round(_num(t.get("tradedPrice") or t.get("price") or t.get("averageTradedPrice")), 2)
    opt = str(t.get("drvOptionType") or t.get("option_type") or "").upper()
    if opt not in ("CE", "PE"):
        # try trading symbol suffix
        ts = str(t.get("tradingSymbol") or "")
        if ts.endswith("-CE") or ts.upper().endswith("CE"):
            opt = "CE"
        elif ts.endswith("-PE") or ts.upper().endswith("PE"):
            opt = "PE"
    try:
        strike = float(t.get("drvStrikePrice") or t.get("strike") or 0)
    except Exception:
        strike = 0.0
    trading_symbol = str(t.get("tradingSymbol") or "").strip()
    symbol = ""
    for known in ("BANKNIFTY", "NIFTY", "SENSEX"):
        if trading_symbol.upper().startswith(known):
            symbol = known
            break
    if not symbol:
        symbol = str(t.get("symbol") or "").strip().upper()
    return {
        "fill_key": fill_key_from_trade(t),
        "order_id": str(t.get("orderId") or t.get("order_id") or "").strip(),
        "security_id": str(t.get("securityId") or t.get("security_id") or "").strip(),
        "symbol": symbol,
        "option_type": opt,
        "strike": strike,
        "trading_symbol": trading_symbol,
        "side": side,
        "qty": qty,
        "price": price,
        "value": round(qty * price, 2),
        "exchange_time": str(
            t.get("exchangeTime")
            or t.get("exchange_time")
            or t.get("createTime")
            or t.get("orderTime")
            or ""
        ).strip(),
        "product": str(t.get("productType") or t.get("product") or "").strip(),
        "raw_json": json.dumps(t, default=str),
    }


def upsert_fill(conn: sqlite3.Connection, fill: Dict[str, Any], source: str = "dhan_tradebook") -> bool:
    """Insert or update a fill. Returns True if inserted."""
    now = _now_ist()
    key = str(fill.get("fill_key") or "")
    if not key or fill.get("side") not in ("BUY", "SELL") or int(fill.get("qty") or 0) <= 0:
        return False
    cur = conn.execute("SELECT id FROM trade_fills WHERE fill_key = ?", (key,))
    exists = cur.fetchone() is not None
    conn.execute(
        """
        INSERT INTO trade_fills (
            fill_key, order_id, security_id, symbol, option_type, strike,
            trading_symbol, side, qty, price, value, exchange_time, product,
            source, raw_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(fill_key) DO UPDATE SET
            order_id = excluded.order_id,
            security_id = excluded.security_id,
            symbol = excluded.symbol,
            option_type = excluded.option_type,
            strike = excluded.strike,
            trading_symbol = excluded.trading_symbol,
            side = excluded.side,
            qty = excluded.qty,
            price = excluded.price,
            value = excluded.value,
            exchange_time = excluded.exchange_time,
            product = excluded.product,
            source = excluded.source,
            raw_json = excluded.raw_json,
            updated_at = excluded.updated_at
        """,
        (
            key,
            fill.get("order_id") or "",
            fill.get("security_id") or "",
            fill.get("symbol") or "",
            fill.get("option_type") or "",
            _num(fill.get("strike")),
            fill.get("trading_symbol") or "",
            fill["side"],
            int(fill.get("qty") or 0),
            _num(fill.get("price")),
            _num(fill.get("value")),
            fill.get("exchange_time") or "",
            fill.get("product") or "",
            source,
            fill.get("raw_json"),
            now if not exists else now,
            now,
        ),
    )
    return not exists


def pair_fills_to_rounds(
    fills: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """FIFO pair BUY then SELL fills per security_id into closed rounds."""
    by_sec: Dict[str, List[Dict[str, Any]]] = {}
    for f in fills:
        sec = str(f.get("security_id") or "").strip() or f"sym:{f.get('symbol')}:{f.get('option_type')}:{f.get('strike')}"
        by_sec.setdefault(sec, []).append(dict(f))

    rounds: List[Dict[str, Any]] = []
    for sec, rows in by_sec.items():
        rows.sort(key=lambda r: (str(r.get("exchange_time") or ""), int(r.get("id") or 0)))
        # queue of open buy lots: {qty_left, price, order_id, time, meta}
        open_buys: List[Dict[str, Any]] = []
        for row in rows:
            side = str(row.get("side") or "").upper()
            qty = int(row.get("qty") or 0)
            if qty <= 0:
                continue
            if side == "BUY":
                open_buys.append(
                    {
                        "qty_left": qty,
                        "price": _num(row.get("price")),
                        "order_id": str(row.get("order_id") or ""),
                        "time": str(row.get("exchange_time") or ""),
                        "meta": row,
                    }
                )
                continue
            if side != "SELL":
                continue
            sell_left = qty
            sell_price = _num(row.get("price"))
            sell_order = str(row.get("order_id") or "")
            sell_time = str(row.get("exchange_time") or "")
            while sell_left > 0 and open_buys:
                buy = open_buys[0]
                take = min(sell_left, int(buy["qty_left"]))
                entry_avg = _num(buy["price"])
                exit_avg = sell_price
                gross = round((exit_avg - entry_avg) * take, 2)
                meta = buy["meta"]
                entry_oids = [buy["order_id"]] if buy["order_id"] else []
                exit_oids = [sell_order] if sell_order else []
                round_key = (
                    f"{sec}|{buy['time']}|{sell_time}|{take}|{entry_avg}|{exit_avg}|"
                    f"{buy['order_id']}|{sell_order}"
                )
                rounds.append(
                    {
                        "round_key": round_key,
                        "security_id": str(meta.get("security_id") or sec if not sec.startswith("sym:") else ""),
                        "symbol": str(meta.get("symbol") or row.get("symbol") or ""),
                        "option_type": str(meta.get("option_type") or row.get("option_type") or ""),
                        "strike": _num(meta.get("strike") or row.get("strike")),
                        "trading_symbol": str(
                            meta.get("trading_symbol") or row.get("trading_symbol") or ""
                        ),
                        "product": str(meta.get("product") or row.get("product") or ""),
                        "qty": take,
                        "entry_avg": entry_avg,
                        "exit_avg": exit_avg,
                        "entry_time": buy["time"],
                        "exit_time": sell_time,
                        "gross_pnl": gross,
                        "realized_pnl": gross,
                        "entry_order_ids": json.dumps(entry_oids),
                        "exit_order_ids": json.dumps(exit_oids),
                        "outcome": "",
                        "position_id": None,
                        "context_json": None,
                        "source": "dhan_reconcile",
                    }
                )
                buy["qty_left"] -= take
                sell_left -= take
                if buy["qty_left"] <= 0:
                    open_buys.pop(0)
    return rounds


def upsert_round(conn: sqlite3.Connection, rnd: Dict[str, Any]) -> bool:
    now = _now_ist()
    key = str(rnd.get("round_key") or "")
    if not key:
        return False
    cur = conn.execute("SELECT id, context_json, outcome, position_id FROM trade_rounds WHERE round_key = ?", (key,))
    existing = cur.fetchone()
    # Preserve app-enriched fields on update
    context = rnd.get("context_json")
    outcome = rnd.get("outcome") or ""
    position_id = rnd.get("position_id")
    if existing:
        if not context and existing["context_json"]:
            context = existing["context_json"]
        if not outcome and existing["outcome"]:
            outcome = existing["outcome"]
        if position_id is None and existing["position_id"] is not None:
            position_id = existing["position_id"]
    conn.execute(
        """
        INSERT INTO trade_rounds (
            round_key, security_id, symbol, option_type, strike, trading_symbol,
            product, qty, entry_avg, exit_avg, entry_time, exit_time,
            gross_pnl, realized_pnl, entry_order_ids, exit_order_ids,
            outcome, position_id, context_json, source, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(round_key) DO UPDATE SET
            security_id = excluded.security_id,
            symbol = excluded.symbol,
            option_type = excluded.option_type,
            strike = excluded.strike,
            trading_symbol = excluded.trading_symbol,
            product = excluded.product,
            qty = excluded.qty,
            entry_avg = excluded.entry_avg,
            exit_avg = excluded.exit_avg,
            entry_time = excluded.entry_time,
            exit_time = excluded.exit_time,
            gross_pnl = excluded.gross_pnl,
            realized_pnl = excluded.realized_pnl,
            entry_order_ids = excluded.entry_order_ids,
            exit_order_ids = excluded.exit_order_ids,
            outcome = COALESCE(NULLIF(excluded.outcome, ''), trade_rounds.outcome),
            position_id = COALESCE(excluded.position_id, trade_rounds.position_id),
            context_json = COALESCE(excluded.context_json, trade_rounds.context_json),
            source = excluded.source,
            updated_at = excluded.updated_at
        """,
        (
            key,
            rnd.get("security_id") or "",
            rnd.get("symbol") or "",
            rnd.get("option_type") or "",
            _num(rnd.get("strike")),
            rnd.get("trading_symbol") or "",
            rnd.get("product") or "",
            int(rnd.get("qty") or 0),
            _num(rnd.get("entry_avg")),
            _num(rnd.get("exit_avg")),
            rnd.get("entry_time") or "",
            rnd.get("exit_time") or "",
            _num(rnd.get("gross_pnl")),
            _num(rnd.get("realized_pnl")),
            rnd.get("entry_order_ids") or "[]",
            rnd.get("exit_order_ids") or "[]",
            outcome or "",
            position_id,
            context,
            rnd.get("source") or "dhan_reconcile",
            now,
            now,
        ),
    )
    return existing is None


def rebuild_rounds_from_fills(db_path: Optional[str] = None, *, replace: bool = False) -> Dict[str, int]:
    """Re-pair all fills into rounds (idempotent upserts).

    If replace=True, delete existing rounds first (full rebuild from fills).
    """
    init_trade_ledger(db_path)
    with _connect(db_path) as conn:
        if replace:
            conn.execute("DELETE FROM trade_rounds")
            conn.commit()
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM trade_fills ORDER BY exchange_time ASC, id ASC"
            ).fetchall()
        ]
        rounds = pair_fills_to_rounds(rows)
        inserted = 0
        for rnd in rounds:
            if upsert_round(conn, rnd):
                inserted += 1
        conn.commit()
    return {"fills": len(rows), "rounds_upserted": len(rounds), "rounds_inserted": inserted}


def attach_context_to_round(
    *,
    position_id: Optional[int] = None,
    entry_order_id: str = "",
    exit_order_id: str = "",
    security_id: str = "",
    outcome: str = "",
    context: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> int:
    """Attach outcome/context to the best-matching trade_round. Returns rows updated."""
    init_trade_ledger(db_path)
    ctx_json = json.dumps(context, default=str) if context else None
    with _connect(db_path) as conn:
        # Prefer match by position_id, then by order ids
        if position_id:
            cur = conn.execute(
                """
                UPDATE trade_rounds SET
                    outcome = CASE WHEN ? <> '' THEN ? ELSE outcome END,
                    context_json = COALESCE(?, context_json),
                    position_id = ?,
                    updated_at = ?
                WHERE position_id = ? OR (
                    position_id IS NULL AND security_id = ? AND ? <> '' AND security_id = ?
                )
                """,
                (
                    outcome, outcome, ctx_json, position_id, _now_ist(),
                    position_id, security_id, security_id, security_id,
                ),
            )
            if cur.rowcount:
                conn.commit()
                return cur.rowcount
        # Match by exit/entry order id in JSON arrays (simple LIKE)
        if exit_order_id:
            cur = conn.execute(
                """
                UPDATE trade_rounds SET
                    outcome = CASE WHEN ? <> '' THEN ? ELSE outcome END,
                    context_json = COALESCE(?, context_json),
                    position_id = COALESCE(?, position_id),
                    updated_at = ?
                WHERE exit_order_ids LIKE ?
                """,
                (outcome, outcome, ctx_json, position_id, _now_ist(), f'%"{exit_order_id}"%'),
            )
            if cur.rowcount:
                conn.commit()
                return cur.rowcount
        if entry_order_id:
            row = conn.execute(
                """
                SELECT id FROM trade_rounds
                WHERE entry_order_ids LIKE ?
                ORDER BY id DESC LIMIT 1
                """,
                (f'%"{entry_order_id}"%',),
            ).fetchone()
            if row:
                conn.execute(
                    """
                    UPDATE trade_rounds SET
                        outcome = CASE WHEN ? <> '' THEN ? ELSE outcome END,
                        context_json = COALESCE(?, context_json),
                        position_id = COALESCE(?, position_id),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (outcome, outcome, ctx_json, position_id, _now_ist(), row["id"]),
                )
                conn.commit()
                return 1
        # Last resort: latest round for security_id
        if security_id:
            row = conn.execute(
                """
                SELECT id FROM trade_rounds WHERE security_id = ?
                ORDER BY datetime(exit_time) DESC, id DESC LIMIT 1
                """,
                (security_id,),
            ).fetchone()
            if row:
                conn.execute(
                    """
                    UPDATE trade_rounds SET
                        outcome = CASE WHEN ? <> '' THEN ? ELSE outcome END,
                        context_json = COALESCE(?, context_json),
                        position_id = COALESCE(?, position_id),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (outcome, outcome, ctx_json, position_id, _now_ist(), row["id"]),
                )
                conn.commit()
                return 1
        conn.commit()
    return 0


def list_rounds(
    *,
    symbol: Optional[str] = None,
    option_type: Optional[str] = None,
    outcome: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    engine: Optional[str] = None,
    source: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    init_trade_ledger(db_path)
    clauses = ["1=1"]
    params: List[Any] = []
    if symbol:
        clauses.append("UPPER(symbol) = ?")
        params.append(str(symbol).upper())
    if option_type:
        clauses.append("UPPER(option_type) = ?")
        params.append(str(option_type).upper())
    if outcome:
        clauses.append("UPPER(outcome) = ?")
        params.append(str(outcome).upper())
    if date_from:
        clauses.append("date(exit_time) >= date(?)")
        params.append(date_from)
    if date_to:
        clauses.append("date(exit_time) <= date(?)")
        params.append(date_to)
    if engine:
        clauses.append("context_json LIKE ?")
        params.append(f'%"{engine}"%')
    if source:
        clauses.append("LOWER(source) = ?")
        params.append(str(source).lower())
    params.extend([max(1, min(int(limit), 500)), max(0, int(offset))])
    sql = f"""
        SELECT * FROM trade_rounds
        WHERE {' AND '.join(clauses)}
        ORDER BY datetime(exit_time) DESC, id DESC
        LIMIT ? OFFSET ?
    """
    with _connect(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def list_fills(
    *,
    symbol: Optional[str] = None,
    source: Optional[str] = None,
    limit: int = 200,
    offset: int = 0,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    init_trade_ledger(db_path)
    clauses = ["1=1"]
    params: List[Any] = []
    if symbol:
        clauses.append("UPPER(symbol) = ?")
        params.append(str(symbol).upper())
    if source:
        clauses.append("LOWER(source) = ?")
        params.append(str(source).lower())
    params.extend([max(1, min(int(limit), 1000)), max(0, int(offset))])
    with _connect(db_path) as conn:
        return [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT * FROM trade_fills
                WHERE {' AND '.join(clauses)}
                ORDER BY datetime(exchange_time) DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                params,
            ).fetchall()
        ]


def summary_from_rounds(
    *,
    symbol: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    source: Optional[str] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    init_trade_ledger(db_path)
    clauses = ["1=1"]
    params: List[Any] = []
    if symbol:
        clauses.append("UPPER(symbol) = ?")
        params.append(str(symbol).upper())
    if date_from:
        clauses.append("date(exit_time) >= date(?)")
        params.append(date_from)
    if date_to:
        clauses.append("date(exit_time) <= date(?)")
        params.append(date_to)
    if source:
        clauses.append("LOWER(source) = ?")
        params.append(str(source).lower())
    where = " AND ".join(clauses)
    with _connect(db_path) as conn:
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN realized_pnl <= 0 THEN 1 ELSE 0 END) AS losses,
                   COALESCE(SUM(realized_pnl), 0) AS total_pnl,
                   MAX(realized_pnl) AS best_trade,
                   MIN(realized_pnl) AS worst_trade,
                   AVG(CASE WHEN realized_pnl > 0 THEN realized_pnl END) AS avg_win,
                   AVG(CASE WHEN realized_pnl < 0 THEN realized_pnl END) AS avg_loss,
                   SUM(CASE WHEN realized_pnl > 0 THEN realized_pnl ELSE 0 END) AS total_wins_pnl,
                   SUM(CASE WHEN realized_pnl < 0 THEN ABS(realized_pnl) ELSE 0 END) AS total_losses_pnl,
                   AVG(
                     CASE WHEN exit_time <> '' AND entry_time <> ''
                     THEN (julianday(exit_time) - julianday(entry_time)) * 24 * 60
                     END
                   ) AS avg_duration_mins
            FROM trade_rounds
            WHERE {where}
            """,
            params,
        ).fetchone()
        pnls = [
            _num(r["realized_pnl"])
            for r in conn.execute(
                f"SELECT realized_pnl FROM trade_rounds WHERE {where} ORDER BY id ASC",
                params,
            ).fetchall()
        ]
    d = dict(row) if row else {}
    total = int(d.get("total") or 0)
    wins = int(d.get("wins") or 0)
    wr = (wins / total) if total else 0.0
    avg_win = _num(d.get("avg_win"))
    avg_loss = abs(_num(d.get("avg_loss")))
    total_wins_pnl = _num(d.get("total_wins_pnl"))
    total_losses_pnl = _num(d.get("total_losses_pnl"))
    profit_factor = round(total_wins_pnl / total_losses_pnl, 2) if total_losses_pnl > 0 else 0.0
    expectancy = round(wr * avg_win - (1 - wr) * avg_loss, 2)

    max_dd = 0.0
    peak = 0.0
    cumulative = 0.0
    max_win_streak = 0
    current_streak = 0
    for p in pnls:
        cumulative += p
        if cumulative > peak:
            peak = cumulative
        dd = peak - cumulative
        if dd > max_dd:
            max_dd = dd
        if p > 0:
            current_streak += 1
            max_win_streak = max(max_win_streak, current_streak)
        else:
            current_streak = 0

    return {
        "source": source or "trade_rounds",
        "total": total,
        "wins": wins,
        "losses": int(d.get("losses") or 0),
        "total_pnl": round(_num(d.get("total_pnl")), 2),
        "best_trade": d.get("best_trade"),
        "worst_trade": d.get("worst_trade"),
        "win_rate": round(wr * 100, 1),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(-avg_loss, 2) if avg_loss else 0,
        "profit_factor": profit_factor,
        "expectancy": expectancy,
        "avg_duration_mins": round(_num(d.get("avg_duration_mins")), 1) if d.get("avg_duration_mins") else None,
        "max_drawdown": round(max_dd, 2),
        "max_win_streak": max_win_streak,
    }


def export_rounds_csv(
    *,
    symbol: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    source: Optional[str] = None,
    db_path: Optional[str] = None,
) -> str:
    rows = list_rounds(
        symbol=symbol,
        date_from=date_from,
        date_to=date_to,
        source=source,
        limit=5000,
        offset=0,
        db_path=db_path,
    )
    buf = io.StringIO()
    fields = [
        "id", "symbol", "option_type", "strike", "trading_symbol", "qty",
        "entry_avg", "exit_avg", "entry_time", "exit_time",
        "gross_pnl", "realized_pnl", "outcome", "entry_order_ids", "exit_order_ids",
        "security_id", "product", "source", "position_id",
    ]
    w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue()


def snapshot_trade_context(
    *,
    active_engine: str = "",
    cockpit: Optional[Dict[str, Any]] = None,
    packet: Optional[Dict[str, Any]] = None,
    risk: Optional[Dict[str, Any]] = None,
    tag: str = "",
) -> Dict[str, Any]:
    """Build context_json payload for a fill/round."""
    ck = cockpit if isinstance(cockpit, dict) else {}
    pkt = packet if isinstance(packet, dict) else {}
    ticket = ck.get("ticket") if isinstance(ck.get("ticket"), dict) else {}
    plan = ck.get("premium_plan") if isinstance(ck.get("premium_plan"), dict) else {}
    return {
        "active_engine": active_engine or pkt.get("active_engine") or ck.get("active_engine") or "",
        "tag": tag,
        "setup_score": ck.get("setup_score") or pkt.get("setup_score"),
        "confidence_pct": ck.get("confidence_pct") or pkt.get("live_confidence_pct"),
        "ticket": {
            "entry": ticket.get("entry") or plan.get("entry"),
            "target": ticket.get("target") or plan.get("target"),
            "sl": ticket.get("sl") or plan.get("sl"),
            "setup_label": ticket.get("setup_label"),
            "engine": ticket.get("engine") or plan.get("engine"),
        },
        "risk": {
            "sl": (risk or {}).get("sl"),
            "target": (risk or {}).get("target"),
            "source": (risk or {}).get("source") or (risk or {}).get("sl_source"),
        } if risk else None,
        "ts": _now_ist(),
    }
