"""
Scalp offer journal + adaptive weights
======================================
Persists every actionable CE/PE scalp offer (strike, entry, T1/T2/SL, levels)
and links closed-trade P&L so the decision engine can refine over time.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from loguru import logger

IST = timezone(timedelta(hours=5, minutes=30))
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = PROJECT_ROOT / "data" / "trading_metrics.db"
WEIGHTS_PATH = PROJECT_ROOT / "models" / "scalp_adaptive_weights.json"

DEFAULT_WEIGHTS: Dict[str, Any] = {
    "version": 1,
    "updated_at": None,
    "samples": 0,
    "win_rate": 0.0,
    "avg_pnl": 0.0,
    "now_index_max": 25.0,
    "scalp_index_max": 55.0,
    "premium_t1": 20.0,
    "premium_t2": 50.0,
    "min_confidence_boost": 0.0,
    "prefer_itm": False,
    "by_side": {
        "CE": {"n": 0, "wins": 0, "avg_pnl": 0.0},
        "PE": {"n": 0, "wins": 0, "avg_pnl": 0.0},
    },
    "by_symbol": {},
}

# Index-aware scalp targets (premium points) + nearby index windows.
# NIFTY keeps the original +20/+50 plan; SENSEX/BANKNIFTY use tighter premium
# captures because those option premiums typically move with smaller rupee swings
# for the same style of scalp.
SYMBOL_SCALP_PROFILES: Dict[str, Dict[str, Any]] = {
    "NIFTY": {
        "premium_t1": 20.0,
        "premium_t2": 50.0,
        "now_index_max": 25.0,
        "scalp_index_max": 55.0,
        "premium_ltp_min": 20.0,
        "premium_ltp_max": 150.0,
        "label": "20-50",
    },
    "SENSEX": {
        "premium_t1": 12.0,
        "premium_t2": 30.0,
        "now_index_max": 40.0,
        "scalp_index_max": 100.0,
        "premium_ltp_min": 15.0,
        "premium_ltp_max": 180.0,
        "label": "12-30",
    },
    "BANKNIFTY": {
        "premium_t1": 15.0,
        "premium_t2": 40.0,
        "now_index_max": 35.0,
        "scalp_index_max": 80.0,
        "premium_ltp_min": 18.0,
        "premium_ltp_max": 160.0,
        "label": "15-40",
    },
}


def scalp_profile_for(symbol: str) -> Dict[str, Any]:
    """Return the base scalp profile for the monitored index."""
    sym = str(symbol or "NIFTY").strip().upper()
    base = dict(SYMBOL_SCALP_PROFILES.get("NIFTY") or {})
    profile = SYMBOL_SCALP_PROFILES.get(sym)
    if profile:
        base.update(profile)
    base["symbol"] = sym if sym in SYMBOL_SCALP_PROFILES else "NIFTY"
    return base


def load_adaptive_weights(symbol: Optional[str] = None) -> Dict[str, Any]:
    """
    Load adaptive knobs merged on top of the active index scalp profile.
    Adaptive file may contain global stats and optional per-symbol overrides.
    """
    profile = scalp_profile_for(symbol or "NIFTY")
    weights = dict(DEFAULT_WEIGHTS)
    weights.update(
        {
            "premium_t1": profile["premium_t1"],
            "premium_t2": profile["premium_t2"],
            "now_index_max": profile["now_index_max"],
            "scalp_index_max": profile["scalp_index_max"],
            "premium_ltp_min": profile["premium_ltp_min"],
            "premium_ltp_max": profile["premium_ltp_max"],
            "scalp_label": profile["label"],
            "symbol": profile["symbol"],
        }
    )
    try:
        if WEIGHTS_PATH.exists():
            data = json.loads(WEIGHTS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                # Keep global learning stats
                for key in ("samples", "win_rate", "avg_pnl", "updated_at", "by_side", "by_symbol", "prefer_itm", "min_confidence_boost"):
                    if key in data:
                        weights[key] = data[key]
                # Per-symbol learned overrides win global NIFTY defaults
                sym = profile["symbol"]
                by_sym = data.get("by_symbol") if isinstance(data.get("by_symbol"), dict) else {}
                sym_row = by_sym.get(sym) if isinstance(by_sym, dict) else None
                if isinstance(sym_row, dict):
                    for key in (
                        "premium_t1",
                        "premium_t2",
                        "now_index_max",
                        "scalp_index_max",
                        "prefer_itm",
                        "min_confidence_boost",
                        "samples",
                        "win_rate",
                        "avg_pnl",
                    ):
                        if key in sym_row and sym_row[key] is not None:
                            weights[key] = sym_row[key]
                    if "premium_t1" in sym_row and "premium_t2" in sym_row:
                        weights["scalp_label"] = f"{int(float(sym_row['premium_t1']))}-{int(float(sym_row['premium_t2']))}"
    except Exception as e:
        logger.debug(f"scalp weights load failed: {e}")
    return weights


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def init_scalp_offer_journal() -> None:
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scalp_offer_journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                offer_key TEXT NOT NULL,
                action TEXT,
                bias TEXT,
                confidence TEXT,
                option_side TEXT NOT NULL,
                strike REAL NOT NULL,
                expiry TEXT,
                spot REAL,
                entry REAL,
                t1 REAL,
                t2 REAL,
                sl REAL,
                support_px REAL,
                resistance_px REAL,
                support_src TEXT,
                resistance_src TEXT,
                headline TEXT,
                decision_json TEXT,
                status TEXT DEFAULT 'OPEN',
                outcome TEXT,
                exit_ltp REAL,
                pnl_points REAL,
                hit_t1 INTEGER DEFAULT 0,
                hit_t2 INTEGER DEFAULT 0,
                hit_sl INTEGER DEFAULT 0,
                position_id INTEGER,
                created_at TEXT NOT NULL,
                closed_at TEXT
            )
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_scalp_offer_key_date "
            "ON scalp_offer_journal(trade_date, offer_key)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scalp_offer_open "
            "ON scalp_offer_journal(status, symbol, option_side, strike)"
        )
        conn.commit()


def save_adaptive_weights(weights: Dict[str, Any]) -> None:
    WEIGHTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    weights = dict(weights or {})
    weights["updated_at"] = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    WEIGHTS_PATH.write_text(json.dumps(weights, indent=2), encoding="utf-8")


def _offer_key(symbol: str, side: str, strike: float, action: str) -> str:
    # Bucket by 15-min slot so we don't spam identical offers every refresh
    now = datetime.now(IST)
    slot = (now.hour * 60 + now.minute) // 15
    return f"{symbol}|{side}|{int(strike)}|{action}|{now.strftime('%Y%m%d')}|{slot}"


def journal_scalp_offer(symbol: str, decision: Dict[str, Any], expiry: Optional[str] = None) -> Optional[int]:
    """Persist actionable scalp offers for later P&L / retrain feedback."""
    action = str((decision or {}).get("action") or "").upper()
    if action not in ("BUY_CE", "BUY_PE", "PREPARE_CE", "PREPARE_PE"):
        return None
    plan = (decision or {}).get("premium_plan") or {}
    side = str(plan.get("side") or ("CE" if "CE" in action else "PE")).upper()
    strike = float(plan.get("strike") or 0)
    entry = float(plan.get("entry") or 0)
    if strike <= 0 or entry <= 0:
        return None

    trade_date = datetime.now(IST).strftime("%Y-%m-%d")
    key = _offer_key(symbol, side, strike, action)
    support = (decision or {}).get("support") or {}
    resistance = (decision or {}).get("resistance") or {}
    created = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")

    try:
        init_scalp_offer_journal()
        with _connect() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT OR IGNORE INTO scalp_offer_journal (
                    symbol, trade_date, offer_key, action, bias, confidence,
                    option_side, strike, expiry, spot, entry, t1, t2, sl,
                    support_px, resistance_px, support_src, resistance_src,
                    headline, decision_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (
                    symbol.upper(),
                    trade_date,
                    key,
                    action,
                    str(decision.get("bias") or ""),
                    str(decision.get("confidence") or ""),
                    side,
                    strike,
                    expiry or plan.get("expiry") or "",
                    float(plan.get("spot") or 0) or None,
                    entry,
                    float(plan.get("t1") or 0) or None,
                    float(plan.get("t2") or 0) or None,
                    float(plan.get("sl") or 0) or None,
                    float(support.get("price") or 0) or None,
                    float(resistance.get("price") or 0) or None,
                    str(support.get("source") or ""),
                    str(resistance.get("source") or ""),
                    str(decision.get("headline") or ""),
                    json.dumps(decision, default=str),
                    created,
                ),
            )
            conn.commit()
            return int(cur.lastrowid or 0) or None
    except Exception as e:
        logger.debug(f"scalp offer journal failed: {e}")
        return None


def link_scalp_outcome(
    *,
    symbol: str,
    option_side: str,
    strike: float,
    entry_ltp: float,
    exit_ltp: float,
    pnl_points: float,
    outcome: str,
    position_id: Optional[int] = None,
) -> bool:
    """Attach a closed trade's P&L to the nearest open scalp offer."""
    sym = (symbol or "").upper()
    side = (option_side or "").upper()
    strike = float(strike or 0)
    if not sym or side not in ("CE", "PE") or strike <= 0:
        return False

    try:
        init_scalp_offer_journal()
        with _connect() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, entry, t1, t2, sl FROM scalp_offer_journal
                WHERE status = 'OPEN' AND symbol = ? AND option_side = ?
                  AND ABS(strike - ?) < 0.1
                ORDER BY ABS(COALESCE(entry, 0) - ?) ASC, id DESC
                LIMIT 1
                """,
                (sym, side, strike, float(entry_ltp or 0)),
            )
            row = cur.fetchone()
            if not row:
                return False

            entry = float(row["entry"] or entry_ltp or 0)
            t1 = float(row["t1"] or 0)
            t2 = float(row["t2"] or 0)
            sl = float(row["sl"] or 0)
            exit_px = float(exit_ltp or 0)
            hit_t1 = 1 if t1 > 0 and exit_px >= t1 else 0
            hit_t2 = 1 if t2 > 0 and exit_px >= t2 else 0
            hit_sl = 1 if sl > 0 and exit_px <= sl else 0
            closed = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
            cur.execute(
                """
                UPDATE scalp_offer_journal SET
                    status = 'CLOSED',
                    outcome = ?,
                    exit_ltp = ?,
                    pnl_points = ?,
                    hit_t1 = ?,
                    hit_t2 = ?,
                    hit_sl = ?,
                    position_id = ?,
                    closed_at = ?
                WHERE id = ?
                """,
                (
                    str(outcome or ""),
                    exit_px,
                    float(pnl_points or (exit_px - entry)),
                    hit_t1,
                    hit_t2,
                    hit_sl,
                    position_id,
                    closed,
                    int(row["id"]),
                ),
            )
            conn.commit()
        refresh_adaptive_weights()
        return True
    except Exception as e:
        logger.debug(f"scalp outcome link failed: {e}")
        return False


def refresh_adaptive_weights(lookback_days: int = 30) -> Dict[str, Any]:
    """Recompute scalp engine knobs from closed offers + P&L, per index."""
    init_scalp_offer_journal()
    since = (datetime.now(IST) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    weights = dict(DEFAULT_WEIGHTS)
    weights["by_symbol"] = {}
    try:
        with _connect() as conn:
            rows = conn.execute(
                """
                SELECT symbol, option_side, pnl_points, hit_t1, hit_t2, hit_sl, outcome
                FROM scalp_offer_journal
                WHERE status = 'CLOSED' AND trade_date >= ?
                """,
                (since,),
            ).fetchall()
    except Exception as e:
        logger.debug(f"scalp weights refresh failed: {e}")
        return load_adaptive_weights()

    if not rows:
        save_adaptive_weights(weights)
        return weights

    pnls = [float(r["pnl_points"] or 0) for r in rows]
    wins = sum(1 for p in pnls if p > 0)
    n = len(pnls)
    win_rate = wins / n if n else 0.0
    avg_pnl = sum(pnls) / n if n else 0.0

    by_side = {"CE": {"n": 0, "wins": 0, "avg_pnl": 0.0}, "PE": {"n": 0, "wins": 0, "avg_pnl": 0.0}}
    side_pnls: Dict[str, list] = {"CE": [], "PE": []}
    by_symbol_rows: Dict[str, list] = {}
    for r in rows:
        side = str(r["option_side"] or "").upper()
        sym = str(r["symbol"] or "NIFTY").upper()
        p = float(r["pnl_points"] or 0)
        if side in side_pnls:
            side_pnls[side].append(p)
        by_symbol_rows.setdefault(sym, []).append(p)
    for side, vals in side_pnls.items():
        if not vals:
            continue
        by_side[side] = {
            "n": len(vals),
            "wins": sum(1 for p in vals if p > 0),
            "avg_pnl": round(sum(vals) / len(vals), 3),
        }

    by_symbol: Dict[str, Any] = {}
    for sym, vals in by_symbol_rows.items():
        profile = scalp_profile_for(sym)
        sn = len(vals)
        s_win = sum(1 for p in vals if p > 0) / sn if sn else 0.0
        s_avg = sum(vals) / sn if sn else 0.0
        now_max = float(profile["now_index_max"])
        scalp_max = float(profile["scalp_index_max"])
        t1 = float(profile["premium_t1"])
        t2 = float(profile["premium_t2"])
        prefer_itm = False
        boost = 0.0
        if sn >= 6:
            if s_win >= 0.58 and s_avg > 0:
                now_max = round(now_max * 1.15, 1)
                scalp_max = round(scalp_max * 1.10, 1)
                boost = 0.05
            elif s_win < 0.42 or s_avg < 0:
                now_max = round(now_max * 0.75, 1)
                scalp_max = round(scalp_max * 0.75, 1)
                t1 = round(t1 * 0.75, 1)
                t2 = round(t2 * 0.70, 1)
                prefer_itm = True
                boost = -0.05
        by_symbol[sym] = {
            "samples": sn,
            "win_rate": round(s_win, 4),
            "avg_pnl": round(s_avg, 3),
            "now_index_max": now_max,
            "scalp_index_max": scalp_max,
            "premium_t1": t1,
            "premium_t2": t2,
            "prefer_itm": prefer_itm,
            "min_confidence_boost": boost,
            "scalp_label": f"{int(t1)}-{int(t2)}",
        }

    nifty = by_symbol.get("NIFTY") or scalp_profile_for("NIFTY")
    weights.update(
        {
            "samples": n,
            "win_rate": round(win_rate, 4),
            "avg_pnl": round(avg_pnl, 3),
            "now_index_max": float(nifty.get("now_index_max", 25.0)),
            "scalp_index_max": float(nifty.get("scalp_index_max", 55.0)),
            "premium_t1": float(nifty.get("premium_t1", 20.0)),
            "premium_t2": float(nifty.get("premium_t2", 50.0)),
            "min_confidence_boost": float(nifty.get("min_confidence_boost", 0.0) or 0.0),
            "prefer_itm": bool(nifty.get("prefer_itm", False)),
            "by_side": by_side,
            "by_symbol": by_symbol,
        }
    )
    save_adaptive_weights(weights)
    logger.info(
        f"Scalp weights refreshed | n={n} win={win_rate:.0%} avg_pnl={avg_pnl:.2f} "
        f"symbols={list(by_symbol.keys())}"
    )
    return weights


def resolve_scalp_contract(
    *,
    spot: float,
    side: str,
    oc_data: Optional[Dict[str, Any]] = None,
    strike_round: float = 100.0,
    prefer_itm: bool = False,
    fallback_ltp: float = 0.0,
    symbol: str = "NIFTY",
) -> Dict[str, Any]:
    """Pick strike using live OC; premium band is index-aware."""
    side = (side or "CE").upper()
    profile = scalp_profile_for(symbol)
    ltp_min = float(profile.get("premium_ltp_min") or 20.0)
    ltp_max = float(profile.get("premium_ltp_max") or 150.0)
    spot = float(spot or 0)
    strike_round = float(strike_round or 100)
    atm = round(spot / strike_round) * strike_round if spot > 0 else 0.0
    if atm <= 0:
        return {"strike": 0.0, "ltp": float(fallback_ltp or 0), "atm": 0.0, "reason": "no_spot"}

    if side == "CE":
        candidates = [atm, atm - strike_round, atm + strike_round]
        if prefer_itm:
            candidates = [atm - strike_round, atm, atm + strike_round]
    else:
        candidates = [atm, atm + strike_round, atm - strike_round]
        if prefer_itm:
            candidates = [atm + strike_round, atm, atm - strike_round]

    parsed: Dict[float, Dict[str, Any]] = {}
    for key, row in (oc_data or {}).items():
        try:
            parsed[float(key)] = row or {}
        except Exception:
            continue

    def _leg(row: Dict[str, Any]) -> Dict[str, Any]:
        if side == "CE":
            return row.get("ce") or row.get("CE") or {}
        return row.get("pe") or row.get("PE") or {}

    def _ltp(leg: Dict[str, Any]) -> float:
        for k in ("last_price", "LTP", "ltp", "close"):
            try:
                v = float(leg.get(k) or 0)
                if v > 0:
                    return v
            except Exception:
                continue
        return 0.0

    best = None
    best_score = -1e18
    for strike in candidates:
        if strike <= 0:
            continue
        row = parsed.get(float(strike)) or {}
        leg = _leg(row)
        ltp = _ltp(leg)
        if ltp <= 0 and abs(strike - atm) < 0.1 and fallback_ltp > 0:
            ltp = float(fallback_ltp)
        if ltp <= 0:
            continue
        oi = 0.0
        try:
            oi = float(leg.get("oi") or leg.get("OI") or 0)
        except Exception:
            oi = 0.0
        score = oi / 1000.0
        if ltp_min <= ltp <= ltp_max:
            score += 50
        elif (ltp_min * 0.75) <= ltp <= (ltp_max * 1.25):
            score += 20
        else:
            score -= 30
        if ltp >= max(10.0, float(profile.get("premium_t1") or 15) * 0.8):
            score += 10
        if prefer_itm and side == "CE" and strike < atm:
            score += 8
        if prefer_itm and side == "PE" and strike > atm:
            score += 8
        if abs(strike - atm) < 0.1:
            score += 5
        if score > best_score:
            best_score = score
            best = {"strike": float(strike), "ltp": round(ltp, 2), "oi": oi, "atm": float(atm)}

    if best:
        best["reason"] = "oc_scored"
        return best

    return {
        "strike": float(atm),
        "ltp": round(float(fallback_ltp or 0), 2),
        "atm": float(atm),
        "oi": 0.0,
        "reason": "atm_fallback",
    }
