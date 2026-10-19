"""15-minute bubble preparation — frozen each 15m close.

Hourly H1 permission (recency) sits above this layer. Within each hour, every
completed 15m bar rebuilds a prep thesis: contraction / break-expand / trend /
fade, mapped to the active A-Zone. Gates 5m MoveBubble arm and 1m gann-root entry.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple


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
    # ms → s
    if n > 10_000_000_000:
        n //= 1000
    return n


def session_15m_open(ts: int) -> int:
    """Floor epoch seconds to NSE-ish 15m bucket (absolute epoch buckets)."""
    if ts <= 0:
        return 0
    return (ts // 900) * 900


def resample_ohlc(candles: List[Dict[str, Any]], minutes: int) -> List[Dict[str, Any]]:
    """Resample OHLCV list to `minutes` bars (time must be epoch seconds)."""
    if not candles or minutes <= 0:
        return []
    bucket_sec = int(minutes) * 60
    out: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    cur_bucket = None
    for b in sorted(candles, key=_bar_time):
        t = _bar_time(b)
        if t <= 0:
            continue
        bucket = (t // bucket_sec) * bucket_sec
        o = _num(b.get("open"))
        h = _num(b.get("high"))
        l = _num(b.get("low"))
        c = _num(b.get("close"))
        v = _num(b.get("volume") or b.get("vol"))
        if h <= 0 or l <= 0:
            continue
        if cur is None or bucket != cur_bucket:
            if cur is not None:
                out.append(cur)
            cur_bucket = bucket
            cur = {
                "time": bucket,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": v,
            }
        else:
            cur["high"] = max(cur["high"], h)
            cur["low"] = min(cur["low"], l)
            cur["close"] = c
            cur["volume"] = _num(cur.get("volume")) + v
    if cur is not None:
        out.append(cur)
    return out


def contraction_metrics(m15: List[Dict[str, Any]], lookback: int = 4) -> Dict[str, Any]:
    bars = list(m15 or [])
    if len(bars) < max(3, lookback):
        return {
            "ok": False,
            "contracting": False,
            "box_high": 0.0,
            "box_low": 0.0,
            "box_range": 0.0,
            "median_range": 0.0,
            "last_range": 0.0,
            "reason": "thin",
        }
    ranges = [max(0.0, _num(b.get("high")) - _num(b.get("low"))) for b in bars]
    med = sorted(ranges)[len(ranges) // 2] if ranges else 0.0
    window = bars[-lookback:]
    box_hi = max(_num(b.get("high")) for b in window)
    box_lo = min(_num(b.get("low")) for b in window)
    box_rng = max(0.0, box_hi - box_lo)
    last_rng = ranges[-1] if ranges else 0.0
    # Contracting: recent box tighter than ~0.75× median single-bar range × lookback soft cap
    prior = ranges[-(lookback + 4) : -lookback] or ranges[:-lookback] or ranges
    prior_med = sorted(prior)[len(prior) // 2] if prior else med
    contracting = bool(
        med > 0
        and box_rng <= max(prior_med * lookback * 0.55, med * 1.15)
        and last_rng <= med * 1.05
    )
    return {
        "ok": True,
        "contracting": contracting,
        "box_high": round(box_hi, 2),
        "box_low": round(box_lo, 2),
        "box_range": round(box_rng, 2),
        "median_range": round(med, 2),
        "last_range": round(last_rng, 2),
        "prior_median_range": round(prior_med, 2),
        "reason": "contracting" if contracting else "not_contracting",
    }


def volume_metrics(m15: List[Dict[str, Any]], lookback: int = 12) -> Dict[str, Any]:
    bars = list(m15 or [])
    if len(bars) < 3:
        return {"ok": False, "spike": False, "vs_median": 0.0, "last": 0.0, "median": 0.0}
    vols = [_num(b.get("volume") or b.get("vol")) for b in bars[-lookback:]]
    positive = [v for v in vols if v > 0]
    med = sorted(positive)[len(positive) // 2] if positive else 0.0
    last = vols[-1] if vols else 0.0
    vs = (last / med) if med > 0 else 0.0
    return {
        "ok": True,
        "spike": bool(med > 0 and last >= 1.25 * med),
        "dead": bool(med > 0 and last < 0.55 * med),
        "vs_median": round(vs, 2),
        "last": round(last, 2),
        "median": round(med, 2),
    }


def structure_bias(m15: List[Dict[str, Any]]) -> Dict[str, Any]:
    bars = list(m15 or [])
    if len(bars) < 8:
        return {"bias": "CHOP", "available": False, "reason": "thin"}
    try:
        import pandas as pd
        from intelligence.market_structure import analyze_market_structure

        df = pd.DataFrame(bars)
        if "time" in df.columns:
            df = df.set_index(pd.to_datetime(df["time"], unit="s", errors="coerce"))
        mss = analyze_market_structure(df) or {}
    except Exception:
        mss = {}
    summary = mss.get("summary") if isinstance(mss.get("summary"), dict) else {}
    bias = str(
        summary.get("bias")
        or summary.get("trend")
        or mss.get("bias")
        or mss.get("structure")
        or "CHOP"
    ).upper()
    if "UP" in bias or "BULL" in bias or bias in ("HH_HL", "BULLISH"):
        bias_n = "UP"
    elif "DOWN" in bias or "BEAR" in bias or bias in ("LH_LL", "BEARISH"):
        bias_n = "DOWN"
    else:
        bias_n = "CHOP"
    return {
        "bias": bias_n,
        "available": True,
        "raw": bias,
        "summary": summary,
        "reason": "ok",
    }


def detect_break_expand(
    m15: List[Dict[str, Any]],
    contraction: Dict[str, Any],
) -> Dict[str, Any]:
    """Last 15m close beyond contraction box with range expansion."""
    bars = list(m15 or [])
    if len(bars) < 2 or not contraction.get("ok"):
        return {"ok": False, "direction": "", "reason": "no_box"}
    box_hi = _num(contraction.get("box_high"))
    box_lo = _num(contraction.get("box_low"))
    med = _num(contraction.get("median_range"))
    last = bars[-1]
    prev_window = bars[-5:-1] or bars[:-1]
    # Use prior bars for box if last bar is the expansion candidate
    if prev_window:
        box_hi = max(_num(b.get("high")) for b in prev_window)
        box_lo = min(_num(b.get("low")) for b in prev_window)
    c = _num(last.get("close"))
    h = _num(last.get("high"))
    l = _num(last.get("low"))
    last_rng = max(0.0, h - l)
    expand = bool(med <= 0 or last_rng >= med * 1.35)
    if c < box_lo and expand:
        return {
            "ok": True,
            "direction": "DOWN",
            "side": "PE",
            "box_high": round(box_hi, 2),
            "box_low": round(box_lo, 2),
            "close": round(c, 2),
            "last_range": round(last_rng, 2),
            "reason": "break_expand_down",
        }
    if c > box_hi and expand:
        return {
            "ok": True,
            "direction": "UP",
            "side": "CE",
            "box_high": round(box_hi, 2),
            "box_low": round(box_lo, 2),
            "close": round(c, 2),
            "last_range": round(last_rng, 2),
            "reason": "break_expand_up",
        }
    return {
        "ok": False,
        "direction": "",
        "side": "",
        "box_high": round(box_hi, 2),
        "box_low": round(box_lo, 2),
        "close": round(c, 2),
        "last_range": round(last_rng, 2),
        "reason": "no_break",
    }


def h1_permission(h1_trend: str, side: str, *, fade: bool = False) -> Dict[str, Any]:
    """Legacy helper — 1H no longer blocks. Primary gate is m1_setup_engine."""
    trend = str(h1_trend or "CHOP").upper()
    side_u = str(side or "").upper()
    if side_u not in ("CE", "PE"):
        return {"state": "BLOCK", "trend": trend, "side": side_u, "reason": "no_side"}
    if fade:
        return {"state": "FADE_ONLY", "trend": trend, "side": side_u, "reason": "edge_fade"}
    return {"state": "ALLOW", "trend": trend, "side": side_u, "reason": "h1_gate_off"}


def _azone_snapshot(az: Dict[str, Any], spot: float) -> Dict[str, Any]:
    active = az.get("active_zone") if isinstance(az.get("active_zone"), dict) else {}
    if not active:
        ladder = az.get("ladder") if isinstance(az.get("ladder"), dict) else {}
        active = ladder.get("active_zone") if isinstance(ladder.get("active_zone"), dict) else {}
    h1 = az.get("h1_trend") if isinstance(az.get("h1_trend"), dict) else {}
    return {
        "active_id": active.get("id"),
        "low": _num(active.get("low")),
        "high": _num(active.get("high")),
        "height": _num(active.get("height")) or max(0.0, _num(active.get("high")) - _num(active.get("low"))),
        "phase": str(az.get("phase") or ""),
        "side": str(az.get("side") or az.get("allowed_side") or ""),
        "location": str((az.get("location") if isinstance(az.get("location"), str) else "") or ""),
        "h1_trend": str(h1.get("trend") or ""),
        "h1_structure": str(h1.get("structure") or ""),
        "h1_bar_time": int(_num(h1.get("bar_time") or h1.get("asof") or 0)),
        "spot": round(_num(spot), 2),
        "continuation": bool(az.get("continuation")),
        "extended": bool((az.get("ladder") or {}).get("extended") if isinstance(az.get("ladder"), dict) else az.get("ladder_extended")),
    }


def build_bubble_prep_15m(
    *,
    az: Dict[str, Any],
    spot: float,
    candles_5m: Optional[List[Dict[str, Any]]] = None,
    candles_15m: Optional[List[Dict[str, Any]]] = None,
    order_blocks: Optional[List[Any]] = None,
    sess_prep: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
    room_pts: float = 0.0,
    need_pts: float = 0.0,
) -> Dict[str, Any]:
    """Build / refresh 15m prep. Freezes identity on each new 15m close."""
    now_ts = float(now if now is not None else time.time())
    m15 = list(candles_15m or [])
    if not m15 and candles_5m:
        m15 = resample_ohlc(list(candles_5m or []), 15)
    az_snap = _azone_snapshot(az if isinstance(az, dict) else {}, spot)
    h1_trend = str(az_snap.get("h1_trend") or "CHOP")
    phase = str(az_snap.get("phase") or "").upper()
    side_hint = str(az_snap.get("side") or "").upper()

    last_t = _bar_time(m15[-1]) if m15 else 0
    bar_open = session_15m_open(last_t) if last_t else 0
    prev = sess_prep if isinstance(sess_prep, dict) else {}
    same_bar = bool(prev.get("bar_time_15m") and int(prev.get("bar_time_15m") or 0) == bar_open and bar_open > 0)

    contraction = contraction_metrics(m15)
    vol = volume_metrics(m15)
    struct = structure_bias(m15)
    brk = detect_break_expand(m15, contraction)

    # Mode selection
    mode = "IDLE"
    side = side_hint if side_hint in ("CE", "PE") else ""
    fade = phase == "EDGE_REJECT"
    if brk.get("ok"):
        mode = "BREAK_EXPAND"
        side = str(brk.get("side") or side).upper()
    elif contraction.get("contracting"):
        mode = "CONTRACTION"
        # watch side from H1 / structure
        if h1_trend == "DOWN" or struct.get("bias") == "DOWN":
            side = "PE"
        elif h1_trend == "UP" or struct.get("bias") == "UP":
            side = "CE"
        elif not side:
            side = "PE" if struct.get("bias") == "DOWN" else ("CE" if struct.get("bias") == "UP" else side_hint)
    elif fade:
        mode = "FADE_EDGE"
        side = side_hint
    elif side in ("CE", "PE") and struct.get("bias") in ("UP", "DOWN", "CHOP"):
        mode = "TREND_CONT"
    else:
        mode = "IDLE"

    # Continuation under broken band: prefer PE when H1 DOWN and spot below zone
    lo = _num(az_snap.get("low"))
    hi = _num(az_snap.get("high"))
    px = _num(spot)
    below = bool(lo > 0 and px < lo - max(5.0, _num(az_snap.get("height")) * 0.05))
    above = bool(hi > 0 and px > hi + max(5.0, _num(az_snap.get("height")) * 0.05))
    if h1_trend == "DOWN" and below:
        side = "PE"
        if mode == "IDLE":
            mode = "TREND_CONT"
    elif h1_trend == "UP" and above:
        side = "CE"
        if mode == "IDLE":
            mode = "TREND_CONT"

    perm = h1_permission(h1_trend, side, fade=fade)

    # Order blocks near path (optional soft evidence)
    obs = [o for o in (order_blocks or []) if isinstance(o, dict)]
    ob_near = 0
    for o in obs[:12]:
        zlo = _num(o.get("zone_low") or o.get("low"))
        zhi = _num(o.get("zone_high") or o.get("high"))
        if zlo <= 0 or zhi <= 0:
            continue
        if abs(((zlo + zhi) / 2.0) - px) <= max(40.0, _num(az_snap.get("height")) * 0.8):
            ob_near += 1

    rules_passed: List[str] = []
    rules_failed: List[str] = []

    def _pass(tag: str, ok: bool) -> None:
        (rules_passed if ok else rules_failed).append(tag)

    _pass("h1_permission", perm.get("state") in ("ALLOW", "FADE_ONLY"))
    _pass("side_ce_pe", side in ("CE", "PE"))
    _pass("azone_band", lo > 0 and hi > lo)
    _pass("not_dead_volume", not bool(vol.get("dead")))
    space_ok = bool(_num(need_pts) <= 0 or _num(room_pts) >= _num(need_pts) * 0.85)
    _pass("room_ok", space_ok or mode == "CONTRACTION")

    if mode == "BREAK_EXPAND":
        _pass("break_expand", bool(brk.get("ok")))
        struct_ok = (
            (side == "PE" and struct.get("bias") in ("DOWN", "CHOP"))
            or (side == "CE" and struct.get("bias") in ("UP", "CHOP"))
            or not struct.get("available")
        )
        _pass("structure_ok", struct_ok)
    elif mode == "CONTRACTION":
        _pass("contracting", bool(contraction.get("contracting")))
    elif mode == "TREND_CONT":
        aligned = (
            (side == "PE" and (h1_trend in ("DOWN", "CHOP") or below))
            or (side == "CE" and (h1_trend in ("UP", "CHOP") or above))
        )
        _pass("trend_cont_align", aligned)
    elif mode == "FADE_EDGE":
        _pass("fade_phase", fade)

    status = "INVALID"
    allow_5m = False
    allow_1m = False
    reason = "idle"

    if mode == "IDLE" or side not in ("CE", "PE"):
        status = "IDLE"
        reason = "no_mode"
    elif perm.get("state") == "BLOCK":
        status = "INVALID"
        reason = str(perm.get("reason") or "h1_block")
    elif mode == "CONTRACTION":
        status = "PREPARE"
        reason = "contraction_watch"
        allow_5m = False
        allow_1m = False
    elif rules_failed:
        status = "INVALID"
        reason = "fail:" + ",".join(rules_failed[:3])
    else:
        status = "VALID"
        reason = f"{mode.lower()}_ok"
        allow_5m = True
        # 1m entry: break-expand waits pullback (handled by square_scalp); still allow gate
        allow_1m = mode in ("BREAK_EXPAND", "TREND_CONT", "FADE_EDGE")

    # Carry stable fields across same 15m bar polls
    opened_at = _num(prev.get("opened_at"), now_ts) if same_bar else now_ts
    expires_at = float(bar_open + 900) if bar_open > 0 else now_ts + 900
    horizon = 30 if mode == "BREAK_EXPAND" else 20 if mode == "TREND_CONT" else 15

    prep_id = f"{side or 'X'}-{bar_open}-{int(_num(az_snap.get('active_id')))}"

    return {
        "id": prep_id if side else (prev.get("id") if same_bar else None),
        "bar_time_15m": bar_open or None,
        "opened_at": opened_at,
        "expires_at": expires_at,
        "status": status,
        "mode": mode,
        "side": side if side in ("CE", "PE") else None,
        "h1": {
            "trend": h1_trend,
            "structure": az_snap.get("h1_structure"),
            "permission": perm.get("state"),
            "reason": perm.get("reason"),
            "bar_time": az_snap.get("h1_bar_time"),
        },
        "azone": az_snap,
        "structure": struct,
        "volume": vol,
        "contraction": contraction,
        "break_expand": brk,
        "orderblocks_near": ob_near,
        "room_pts": round(_num(room_pts), 2),
        "need_pts": round(_num(need_pts), 2),
        "quality": (
            "WIDE" if _num(room_pts) >= 70 else ("OK" if _num(room_pts) >= 50 else "TIGHT")
        ),
        "horizon_min": horizon,
        "allow_5m_arm": allow_5m,
        "allow_1m_entry": allow_1m,
        "rules_passed": rules_passed,
        "rules_failed": rules_failed,
        "reason": reason,
        "mins_left": round(max(0.0, (expires_at - now_ts) / 60.0), 1),
        "updated_at": now_ts,
    }


def should_refresh_prep(sess_prep: Optional[Dict[str, Any]], m15: List[Dict[str, Any]]) -> bool:
    if not m15:
        return True
    last_t = _bar_time(m15[-1])
    bar_open = session_15m_open(last_t)
    prev = int((sess_prep or {}).get("bar_time_15m") or 0)
    return prev != bar_open
