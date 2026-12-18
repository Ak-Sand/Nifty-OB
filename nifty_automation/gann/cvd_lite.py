"""CVD-lite — signed volume from LTP vs bid/ask + LTQ (no exchange aggressor flag).

Tick rule:
  ltp >= ask  → buy aggressor  (+ltq)
  ltp <= bid  → sell aggressor (−ltq)
  else        → tick vs prior ltp
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

_LOCK = threading.RLock()
_BOOKS: Dict[str, Deque[Dict[str, Any]]] = {}
_LAST_LTP: Dict[str, float] = {}
_MAX_TICKS = 600  # ~10 min at 1/sec


def _num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return float(default)
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _key(symbol: str = "", security_id: str = "") -> str:
    sid = str(security_id or "").strip()
    if sid and sid != "0":
        return f"sid:{sid}"
    return f"sym:{str(symbol or 'NIFTY').upper()}"


def sign_trade(
    *,
    ltp: float,
    ltq: float,
    bid: float = 0.0,
    ask: float = 0.0,
    prev_ltp: float = 0.0,
) -> float:
    """Return signed quantity (+buy / −sell). 0 if unknown."""
    px = _num(ltp)
    qty = abs(_num(ltq))
    if px <= 0 or qty <= 0:
        return 0.0
    b, a = _num(bid), _num(ask)
    if a > 0 and px >= a:
        return qty
    if b > 0 and px <= b:
        return -qty
    prev = _num(prev_ltp)
    if prev > 0:
        if px > prev:
            return qty
        if px < prev:
            return -qty
    return 0.0


def ingest_tick(
    *,
    symbol: str = "",
    security_id: str = "",
    ltp: float = 0.0,
    ltq: float = 0.0,
    bid: float = 0.0,
    ask: float = 0.0,
    ts: Optional[float] = None,
    mirror_symbol: bool = False,
) -> Dict[str, Any]:
    """Append one signed tick. Returns the signed sample.

    When mirror_symbol=True and both security_id and symbol are set, also
    append under sym:{SYMBOL} so readers that only pass symbol still see
    futures aggression (index ticks often lack LTQ/bid/ask).
    """
    k = _key(symbol, security_id)
    now = float(ts if ts is not None else time.time())
    with _LOCK:
        prev = _LAST_LTP.get(k, 0.0)
        signed = sign_trade(ltp=ltp, ltq=ltq, bid=bid, ask=ask, prev_ltp=prev)
        if _num(ltp) > 0:
            _LAST_LTP[k] = _num(ltp)
        book = _BOOKS.get(k)
        if book is None:
            book = deque(maxlen=_MAX_TICKS)
            _BOOKS[k] = book
        sample = {"ts": now, "signed": signed, "ltp": _num(ltp), "ltq": abs(_num(ltq))}
        if signed != 0.0:
            book.append(sample)
            if mirror_symbol and security_id and symbol:
                sk = _key(symbol, "")
                if sk != k:
                    if _num(ltp) > 0:
                        _LAST_LTP[sk] = _num(ltp)
                    sbook = _BOOKS.get(sk)
                    if sbook is None:
                        sbook = deque(maxlen=_MAX_TICKS)
                        _BOOKS[sk] = sbook
                    sbook.append(dict(sample))
        return sample


def rolling_delta(
    *,
    symbol: str = "",
    security_id: str = "",
    window_sec: float = 60.0,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Sum of signed LTQ over the last window_sec."""
    k = _key(symbol, security_id)
    now_ts = float(now if now is not None else time.time())
    cutoff = now_ts - max(1.0, float(window_sec))
    with _LOCK:
        book = list(_BOOKS.get(k) or [])
    recent = [s for s in book if _num(s.get("ts")) >= cutoff]
    buy = sum(_num(s.get("signed")) for s in recent if _num(s.get("signed")) > 0)
    sell = sum(-_num(s.get("signed")) for s in recent if _num(s.get("signed")) < 0)
    delta = buy - sell
    total = buy + sell
    return {
        "ok": bool(recent),
        "delta": round(delta, 1),
        "buy": round(buy, 1),
        "sell": round(sell, 1),
        "total": round(total, 1),
        "samples": len(recent),
        "window_sec": float(window_sec),
        "imbalance": round(delta / total, 4) if total > 0 else 0.0,
    }


def reject_delta_ok(
    *,
    side: str,
    symbol: str = "",
    security_id: str = "",
    window_sec: float = 90.0,
    min_abs_delta: float = 0.0,
    book_imbalance: float = 0.0,
) -> Tuple[bool, str, Dict[str, Any]]:
    """PE wants negative delta / sell pressure; CE wants positive."""
    side_u = str(side or "").upper()
    roll = rolling_delta(symbol=symbol, security_id=security_id, window_sec=window_sec)
    d = _num(roll.get("delta"))
    imb = _num(roll.get("imbalance"))
    book = _num(book_imbalance)
    # Soft pass if no tick samples yet (don't lock out entire system)
    if not roll.get("ok"):
        # Fall back to book only
        if side_u == "PE" and book <= -0.15:
            return True, "book_sell_pressure", {**roll, "book_imbalance": book}
        if side_u == "CE" and book >= 0.15:
            return True, "book_buy_pressure", {**roll, "book_imbalance": book}
        return True, "cvd_thin_pass", {**roll, "book_imbalance": book}

    if abs(d) < min_abs_delta and abs(imb) < 0.08 and abs(book) < 0.12:
        return False, "reject_delta_flat", {**roll, "book_imbalance": book}

    if side_u == "PE":
        ok = d < 0 or imb < -0.05 or book <= -0.12
        return ok, ("reject_delta_ok" if ok else "reject_delta_weak"), {**roll, "book_imbalance": book}
    if side_u == "CE":
        ok = d > 0 or imb > 0.05 or book >= 0.12
        return ok, ("reject_delta_ok" if ok else "reject_delta_weak"), {**roll, "book_imbalance": book}
    return False, "no_side", {**roll, "book_imbalance": book}


def bar_close_imbalance(bar: Optional[Dict[str, Any]], side: str) -> Tuple[bool, str]:
    """OHLC proxy: PE wants close in lower third; CE upper third."""
    if not isinstance(bar, dict):
        return True, "no_bar"
    h, l, c = _num(bar.get("high")), _num(bar.get("low")), _num(bar.get("close"))
    if h <= l or c <= 0:
        return True, "thin_bar"
    pos = (c - l) / max(h - l, 1e-9)
    side_u = str(side or "").upper()
    if side_u == "PE":
        ok = pos <= 0.40
        return ok, ("close_lower_third" if ok else "close_not_bearish")
    if side_u == "CE":
        ok = pos >= 0.60
        return ok, ("close_upper_third" if ok else "close_not_bullish")
    return True, "no_side"


def reset(symbol: str = "", security_id: str = "") -> None:
    k = _key(symbol, security_id)
    with _LOCK:
        _BOOKS.pop(k, None)
        _LAST_LTP.pop(k, None)
