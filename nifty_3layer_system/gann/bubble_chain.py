"""Bubble chaining — conditional 15m timer across gann squares.

Stall (no next square in 15m) → kill.
Hit Tn before deadline → extend +15m toward T(n+1) up to max_squares.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional

CHAIN_WINDOW_SEC = float(os.environ.get("BUBBLE_CHAIN_WINDOW_SEC", "900") or 900)
LOT_MODE = str(os.environ.get("BUBBLE_LOT_MODE", "binary") or "binary").strip().lower()
SCALE_EXIT_PCT = float(os.environ.get("BUBBLE_SCALE_EXIT_PCT", "0.65") or 0.65)
BE_BUFFER = float(os.environ.get("BUBBLE_BE_BUFFER", "2.0") or 2.0)


def _num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return float(default)
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def lot_mode() -> str:
    m = LOT_MODE
    if m in ("scale", "multi", "scaleout", "scale_out"):
        return "scale"
    return "binary"


def init_chain(
    *,
    entry: float,
    squares: List[float],
    max_squares: int = 1,
    side: str = "",
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """squares = [T1, T2, T3, T4] ascending premium targets from E."""
    now_ts = float(now if now is not None else time.time())
    targets = [round(_num(x), 2) for x in (squares or []) if _num(x) > _num(entry)]
    max_n = max(1, min(int(max_squares or 1), 4, len(targets) or 1))
    return {
        "active": True,
        "side": str(side or "").upper(),
        "entry": round(_num(entry), 2),
        "targets": targets[:max_n],
        "max_squares": max_n,
        "square_hit": 0,
        "next_target": targets[0] if targets else None,
        "deadline": now_ts + CHAIN_WINDOW_SEC,
        "window_sec": CHAIN_WINDOW_SEC,
        "extensions": 0,
        "status": "RUNNING",
        "reason": "seeking_t1",
        "lot_mode": lot_mode(),
        "scale_exit_pct": SCALE_EXIT_PCT,
        "be_buffer": BE_BUFFER,
        "opened_at": now_ts,
        "last_hit_at": None,
    }


def evaluate_chain(
    state: Optional[Dict[str, Any]],
    *,
    premium_ltp: float,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Advance chain on mark; return actions for the risk layer."""
    now_ts = float(now if now is not None else time.time())
    st = dict(state or {})
    if not st.get("active"):
        return {
            **st,
            "action": "NONE",
            "status": st.get("status") or "IDLE",
        }

    mark = _num(premium_ltp)
    targets = [ _num(t) for t in (st.get("targets") or []) if _num(t) > 0 ]
    hit = int(st.get("square_hit") or 0)
    deadline = _num(st.get("deadline"))
    entry = _num(st.get("entry"))
    max_n = int(st.get("max_squares") or 1)
    mode = str(st.get("lot_mode") or lot_mode())
    actions: List[str] = []
    action = "HOLD"

    # Check new square hits
    while hit < len(targets) and hit < max_n and mark >= targets[hit]:
        hit += 1
        st["square_hit"] = hit
        st["last_hit_at"] = now_ts
        st["extensions"] = int(st.get("extensions") or 0) + 1
        st["deadline"] = now_ts + _num(st.get("window_sec"), CHAIN_WINDOW_SEC)
        actions.append(f"HIT_T{hit}")
        if mode == "scale" and hit == 1:
            action = "SCALE_OUT_T1"
            actions.append("SCALE_OUT_T1")
        elif mode == "binary" and hit == 1 and max_n <= 1:
            action = "EXIT_T1"
            st["active"] = False
            st["status"] = "COMPLETE"
            st["reason"] = "t1_hard_exit_chop"
            st["action"] = action
            st["actions"] = actions
            st["next_target"] = None
            return st
        else:
            # Trail to prior level / BE
            action = "TRAIL_ON_HIT"
            actions.append("TRAIL_ON_HIT")

    st["square_hit"] = hit
    if hit >= max_n and hit > 0:
        st["active"] = False
        st["status"] = "COMPLETE"
        st["reason"] = f"max_squares_{max_n}"
        st["next_target"] = None
        st["action"] = action if action != "HOLD" else "COMPLETE"
        st["actions"] = actions or ["COMPLETE"]
        return st

    next_t = targets[hit] if hit < len(targets) else None
    st["next_target"] = next_t

    # Stall timeout
    if deadline > 0 and now_ts >= deadline:
        st["active"] = False
        st["status"] = "STALL_KILL"
        st["reason"] = f"stall_no_t{hit + 1}"
        st["action"] = "STALL_KILL"
        st["actions"] = actions + ["STALL_KILL"]
        return st

    st["status"] = "RUNNING"
    st["reason"] = f"seeking_t{hit + 1}"
    st["action"] = action
    st["actions"] = actions
    st["mins_left"] = round(max(0.0, (deadline - now_ts) / 60.0), 1) if deadline else None
    # Suggested SL after hits
    if hit >= 1:
        if hit == 1:
            st["trail_sl"] = round(entry + _num(st.get("be_buffer"), BE_BUFFER), 2)
        else:
            # Prior square as floor
            prior = targets[hit - 2] if hit >= 2 else entry
            st["trail_sl"] = round(max(prior, entry + _num(st.get("be_buffer"), BE_BUFFER)), 2)
    return st


def fractal_swing_low(bars: List[Dict[str, Any]], lookback: int = 3) -> Optional[float]:
    """1m fractal swing low: bar low < lows of `lookback` bars on each side."""
    rows = [b for b in (bars or []) if _num(b.get("low")) > 0]
    if len(rows) < lookback * 2 + 1:
        return None
    best = None
    for i in range(lookback, len(rows) - lookback):
        mid = _num(rows[i].get("low"))
        left = [_num(rows[j].get("low")) for j in range(i - lookback, i)]
        right = [_num(rows[j].get("low")) for j in range(i + 1, i + 1 + lookback)]
        if mid < min(left) and mid < min(right):
            best = mid
    return round(best, 2) if best else None


def fractal_swing_high(bars: List[Dict[str, Any]], lookback: int = 3) -> Optional[float]:
    rows = [b for b in (bars or []) if _num(b.get("high")) > 0]
    if len(rows) < lookback * 2 + 1:
        return None
    best = None
    for i in range(lookback, len(rows) - lookback):
        mid = _num(rows[i].get("high"))
        left = [_num(rows[j].get("high")) for j in range(i - lookback, i)]
        right = [_num(rows[j].get("high")) for j in range(i + 1, i + 1 + lookback)]
        if mid > max(left) and mid > max(right):
            best = mid
    return round(best, 2) if best else None


def structure_abort(
    *,
    side: str,
    candles_1m: Optional[List[Dict[str, Any]]] = None,
    square_hit: int = 0,
) -> Dict[str, Any]:
    """After T1, abort if spot 1m closes beyond latest fractal swing against trade."""
    if int(square_hit or 0) < 1:
        return {"abort": False, "reason": "pre_t1"}
    bars = list(candles_1m or [])
    if len(bars) < 7:
        return {"abort": False, "reason": "thin"}
    last = bars[-1]
    close = _num(last.get("close"))
    side_u = str(side or "").upper()
    if side_u == "CE":
        swing = fractal_swing_low(bars)
        if swing and close < swing:
            return {"abort": True, "reason": "swing_low_break", "level": swing, "close": close}
    elif side_u == "PE":
        swing = fractal_swing_high(bars)
        if swing and close > swing:
            return {"abort": True, "reason": "swing_high_break", "level": swing, "close": close}
    return {"abort": False, "reason": "structure_ok", "level": None}
