"""Day regime filter — IB expansion + OI unwind → max gann squares.

Regimes:
  MEAN_REVERSION / CHOP  → max 1 square
  TREND                  → max 2–3 squares
  HIGH_MOMENTUM          → max 3–4 squares
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

_IST = timezone(timedelta(hours=5, minutes=30))

IB_START_MIN = int(os.environ.get("REGIME_IB_START_MIN", "555") or 555)  # 09:15 = 9*60+15
IB_END_MIN = int(os.environ.get("REGIME_IB_END_MIN", "615") or 615)  # 10:15
OI_UNWIND_MULT = float(os.environ.get("REGIME_OI_UNWIND_MULT", "3.0") or 3.0)
MAX_SQ_CHOP = int(os.environ.get("REGIME_MAX_SQ_CHOP", "1") or 1)
MAX_SQ_TREND = int(os.environ.get("REGIME_MAX_SQ_TREND", "3") or 3)
MAX_SQ_MOMENTUM = int(os.environ.get("REGIME_MAX_SQ_MOMENTUM", "4") or 4)


def _num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return float(default)
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _bar_time(b: Dict[str, Any]) -> int:
    t = b.get("time") or b.get("timestamp") or b.get("ts")
    try:
        n = int(float(t))
    except (TypeError, ValueError):
        return 0
    if n > 10_000_000_000:
        n //= 1000
    return n


def _ist_minute_of_day(ts: int) -> int:
    if ts <= 0:
        return -1
    dt = datetime.fromtimestamp(ts, tz=_IST)
    return dt.hour * 60 + dt.minute


def compute_initial_balance(
    candles: List[Dict[str, Any]],
    *,
    start_min: int = IB_START_MIN,
    end_min: int = IB_END_MIN,
) -> Dict[str, Any]:
    """High/low of first hour 09:15–10:15 IST from 1m or 5m bars."""
    highs: List[float] = []
    lows: List[float] = []
    for b in candles or []:
        if not isinstance(b, dict):
            continue
        t = _bar_time(b)
        m = _ist_minute_of_day(t)
        if m < 0 or m < start_min or m >= end_min:
            continue
        h, l = _num(b.get("high")), _num(b.get("low"))
        if h > 0 and l > 0:
            highs.append(h)
            lows.append(l)
    if not highs:
        return {"ok": False, "high": 0.0, "low": 0.0, "range": 0.0, "ready": False}
    hi, lo = max(highs), min(lows)
    # IB ready after end_min has passed on the clock, or we have bars covering the window
    now_m = _ist_minute_of_day(int(time.time()))
    ready = now_m >= end_min or len(highs) >= 10
    return {
        "ok": True,
        "high": round(hi, 2),
        "low": round(lo, 2),
        "range": round(hi - lo, 2),
        "ready": ready,
        "bars": len(highs),
    }


def _detect_fvg(bars: List[Dict[str, Any]], direction: str) -> bool:
    """Simple 3-candle FVG: bullish gap up or bearish gap down."""
    rows = [b for b in (bars or []) if _num(b.get("high")) > 0][-8:]
    if len(rows) < 3:
        return False
    d = str(direction or "").upper()
    for i in range(2, len(rows)):
        a, c = rows[i - 2], rows[i]
        if d in ("UP", "CE", "BULL"):
            # candle C low > candle A high
            if _num(c.get("low")) > _num(a.get("high")):
                return True
        if d in ("DOWN", "PE", "BEAR"):
            if _num(c.get("high")) < _num(a.get("low")):
                return True
    return False


def _ob_near_break(
    order_blocks: Optional[List[Any]],
    *,
    level: float,
    direction: str,
    spot: float,
) -> bool:
    L = _num(level)
    px = _num(spot)
    d = str(direction or "").upper()
    for ob in (order_blocks or [])[:16]:
        if not isinstance(ob, dict):
            continue
        zlo = _num(ob.get("zone_low") or ob.get("low"))
        zhi = _num(ob.get("zone_high") or ob.get("high"))
        if zlo <= 0 or zhi <= 0:
            continue
        mid = (zlo + zhi) / 2.0
        if abs(mid - L) > 40 and abs(mid - px) > 50:
            continue
        tip = str(ob.get("type") or ob.get("side") or ob.get("bias") or "").upper()
        if d in ("UP", "CE") and ("BULL" in tip or tip in ("CE", "DEMAND", "BUY") or mid <= px + 5):
            return True
        if d in ("DOWN", "PE") and ("BEAR" in tip or tip in ("PE", "SUPPLY", "SELL") or mid >= px - 5):
            return True
    return False


def classify_oi_momentum(
    *,
    side: str,
    oi_samples: Optional[List[Dict[str, Any]]] = None,
    unwind_mult: float = OI_UNWIND_MULT,
) -> Dict[str, Any]:
    """Rolling ΔOI of ATM CE/PE — writers unwinding ≥ mult × median rate → HIGH_MOMENTUM fuel.

    oi_samples: list of {ts, ce_oi, pe_oi} newest last.
    On up move (CE side) look at CE OI drop rate; on PE look at PE OI drop.
    """
    rows = [r for r in (oi_samples or []) if isinstance(r, dict)]
    if len(rows) < 4:
        return {"ok": False, "high_momentum": False, "rate": 0.0, "baseline": 0.0, "ratio": 0.0}
    side_u = str(side or "").upper()
    key = "ce_oi" if side_u == "CE" else "pe_oi"
    vals = [_num(r.get(key)) for r in rows if _num(r.get(key)) > 0]
    if len(vals) < 4:
        return {"ok": False, "high_momentum": False, "rate": 0.0, "baseline": 0.0, "ratio": 0.0}
    # Rates of change (negative = unwind)
    deltas = [vals[i] - vals[i - 1] for i in range(1, len(vals))]
    recent = deltas[-3:]
    prior = deltas[:-3] or deltas
    recent_rate = sum(recent) / max(len(recent), 1)
    # Baseline: median absolute prior change
    abs_prior = sorted(abs(x) for x in prior) or [1.0]
    baseline = abs_prior[len(abs_prior) // 2] or 1.0
    # Unwind = OI falling
    unwinding = recent_rate < 0
    ratio = abs(recent_rate) / baseline if baseline > 0 else 0.0
    high = bool(unwinding and ratio >= unwind_mult)
    return {
        "ok": True,
        "high_momentum": high,
        "unwinding": unwinding,
        "rate": round(recent_rate, 1),
        "baseline": round(baseline, 1),
        "ratio": round(ratio, 2),
        "side_oi": key,
    }


def classify_day_regime(
    *,
    spot: float,
    candles_1m: Optional[List[Dict[str, Any]]] = None,
    candles_5m: Optional[List[Dict[str, Any]]] = None,
    order_blocks: Optional[List[Any]] = None,
    oi_samples: Optional[List[Dict[str, Any]]] = None,
    side_hint: str = "",
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Return regime + max_squares + evidence."""
    bars = list(candles_1m or []) or list(candles_5m or [])
    ib = compute_initial_balance(bars)
    px = _num(spot)
    evidence: List[str] = []

    if not ib.get("ok") or not ib.get("ready"):
        return {
            "regime": "CHOP",
            "max_squares": MAX_SQ_CHOP,
            "ib": ib,
            "oi": {"ok": False},
            "evidence": ["ib_not_ready"],
            "break_side": "",
            "asof": float(now if now is not None else time.time()),
        }

    hi, lo = _num(ib.get("high")), _num(ib.get("low"))
    buffer = max(5.0, (hi - lo) * 0.02)
    break_up = px > hi + buffer
    break_dn = px < lo - buffer
    inside = lo - buffer <= px <= hi + buffer

    break_side = ""
    if break_up:
        break_side = "UP"
        evidence.append("ib_break_up")
    elif break_dn:
        break_side = "DOWN"
        evidence.append("ib_break_down")
    else:
        evidence.append("inside_ib")

    side = str(side_hint or "").upper()
    if not side and break_side == "UP":
        side = "CE"
    elif not side and break_side == "DOWN":
        side = "PE"

    fvg = _detect_fvg(bars[-20:], break_side) if break_side else False
    if fvg:
        evidence.append("fvg")
    level = hi if break_side == "UP" else (lo if break_side == "DOWN" else 0.0)
    ob_ok = _ob_near_break(order_blocks, level=level, direction=break_side, spot=px) if break_side else False
    if ob_ok:
        evidence.append("ob_at_break")

    oi = classify_oi_momentum(side=side or "CE", oi_samples=oi_samples)
    if oi.get("high_momentum"):
        evidence.append(f"oi_unwind_x{oi.get('ratio')}")

    if inside or not break_side:
        regime = "CHOP"
        max_sq = MAX_SQ_CHOP
    elif break_side and (fvg or ob_ok):
        if oi.get("high_momentum"):
            regime = "HIGH_MOMENTUM"
            max_sq = MAX_SQ_MOMENTUM
        else:
            regime = "TREND"
            max_sq = MAX_SQ_TREND
    elif break_side:
        # Soft break without OB/FVG — still allow 2 squares cautiously
        regime = "TREND"
        max_sq = min(2, MAX_SQ_TREND)
        evidence.append("soft_ib_break")
    else:
        regime = "CHOP"
        max_sq = MAX_SQ_CHOP

    return {
        "regime": regime,
        "max_squares": int(max_sq),
        "ib": ib,
        "oi": oi,
        "break_side": break_side,
        "side_hint": side,
        "fvg": fvg,
        "ob_ok": ob_ok,
        "evidence": evidence,
        "asof": float(now if now is not None else time.time()),
    }
