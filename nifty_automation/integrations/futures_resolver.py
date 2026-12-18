"""Resolve front-month index futures (NIFTY / BANKNIFTY / SENSEX) from Dhan scrip master."""

from __future__ import annotations

import csv
from datetime import date, datetime
from io import StringIO
from typing import Dict, List, Optional

import requests
from loguru import logger

SCRIP_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"

# index symbol -> trading-symbol prefix (exclude SENSEX50, FINNIFTY, etc.)
_FUT_PREFIX = {
    "NIFTY": "NIFTY-",
    "BANKNIFTY": "BANKNIFTY-",
    "SENSEX": "SENSEX-",
}

_EXCHANGE_SEG = {
    "NSE": "NSE_FNO",
    "BSE": "BSE_FNO",
}

_cache: Dict[str, Dict] = {}
_rows_cache: List[Dict[str, str]] = []
_loaded = False


def _parse_date(value: str) -> Optional[date]:
    raw = str(value or "")[:10]
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None


def _load_rows() -> List[Dict[str, str]]:
    global _loaded, _rows_cache
    if _loaded:
        return _rows_cache
    try:
        resp = requests.get(SCRIP_MASTER_URL, timeout=30)
        resp.raise_for_status()
        reader = csv.DictReader(StringIO(resp.text))
        _rows_cache = list(reader)
        _loaded = True
        return _rows_cache
    except Exception as exc:
        logger.warning(f"Futures scrip master load failed: {exc}")
        return []


def resolve_front_month_future(symbol: str, *, as_of: Optional[date] = None) -> Optional[Dict]:
    """Nearest monthly FUTIDX contract on or after `as_of`."""
    sym = str(symbol or "").upper()
    prefix = _FUT_PREFIX.get(sym)
    if not prefix:
        return None
    if sym in _cache:
        return dict(_cache[sym])

    as_of = as_of or date.today()
    candidates: List[tuple] = []
    for row in _load_rows():
        if row.get("SEM_INSTRUMENT_NAME") != "FUTIDX":
            continue
        ts = str(row.get("SEM_TRADING_SYMBOL") or "")
        if not ts.startswith(prefix):
            continue
        if sym == "SENSEX" and ts.startswith("SENSEX50-"):
            continue
        if sym == "NIFTY" and not ts.startswith("NIFTY-"):
            continue
        exp = _parse_date(row.get("SEM_EXPIRY_DATE") or "")
        if not exp or exp < as_of:
            continue
        if str(row.get("SEM_EXPIRY_FLAG") or "").upper() not in ("M", ""):
            # prefer monthly; skip weekly unless nothing else
            if str(row.get("SEM_EXPIRY_FLAG") or "").upper() == "W":
                continue
        exch = str(row.get("SEM_EXM_EXCH_ID") or "NSE").upper()
        seg = _EXCHANGE_SEG.get(exch, "NSE_FNO")
        sec_id = str(row.get("SEM_SMST_SECURITY_ID") or "").strip()
        if not sec_id or sec_id == "0":
            continue
        candidates.append((exp, ts, sec_id, seg, exch))

    if not candidates:
        return None
    candidates.sort(key=lambda row: row[0])
    exp, ts, sec_id, seg, exch = candidates[0]
    resolved = {
        "symbol": sym,
        "security_id": sec_id,
        "exchange_segment": seg,
        "trading_symbol": ts,
        "expiry": exp.isoformat(),
        "exchange": exch,
    }
    _cache[sym] = resolved
    logger.info(f"Front-month future for {sym}: {ts} id={sec_id} exp={exp}")
    return dict(resolved)


def warm_cache(symbols: Optional[List[str]] = None) -> Dict[str, Dict]:
    symbols = symbols or list(_FUT_PREFIX.keys())
    out: Dict[str, Dict] = {}
    for sym in symbols:
        row = resolve_front_month_future(sym)
        if row:
            out[sym] = row
    return out
