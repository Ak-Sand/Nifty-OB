"""Multi-timeframe bias / permission stack.

Hierarchy (permission only — does not fire entries):
  Weekly regime → Daily character → OI structure → 1H direction → 15M alignment

Micro trend + 5M trigger live elsewhere.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

from gann.cpr_rule_engine import (
    cpr_slope,
    daily_cpr_pair_from_daily_ohlc,
    day_type_from_cpr,
    weekly_cpr_pair_from_daily_ohlc,
)

try:
    from gann.cpr import classify_price
except Exception:  # pragma: no cover
    classify_price = None  # type: ignore


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _side_from_slope(slope: str) -> str:
    s = str(slope or "").upper()
    if s == "ASCENDING":
        return "CE"
    if s == "DESCENDING":
        return "PE"
    return ""


def classify_week_cpr(
    *,
    week_pair: Optional[Dict[str, Any]] = None,
    spot: float = 0.0,
) -> Dict[str, Any]:
    pair = week_pair or {}
    slope = str(pair.get("slope") or "OVERLAP").upper()
    current = pair.get("current") or {}
    spot_vs = "UNAVAILABLE"
    if classify_price and current and spot > 0:
        loc = classify_price(spot, current)
        pos = str(loc.get("position") or "")
        if pos == "ABOVE_TC":
            spot_vs = "ABOVE_wTC"
        elif pos == "BELOW_BC":
            spot_vs = "BELOW_wBC"
        elif pos == "INSIDE_CPR":
            spot_vs = "INSIDE_wCPR"
    return {
        "slope": slope if slope in ("ASCENDING", "DESCENDING", "OVERLAP") else "OVERLAP",
        "permission_side": _side_from_slope(slope),
        "spot_vs_week": spot_vs,
        "current": current,
        "prior": pair.get("prior") or {},
        "available": bool(pair.get("available") or current),
    }


def classify_day_cpr(
    *,
    day_pair: Optional[Dict[str, Any]] = None,
    daily_cpr: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Day character: slope + width. Permission language only (not auto CE/PE entry)."""
    pair = day_pair or {}
    current = pair.get("current") or daily_cpr or {}
    slope = str(pair.get("slope") or cpr_slope(current, pair.get("prior") or {}) or "OVERLAP").upper()
    width = str(pair.get("width") or day_type_from_cpr(current) or "NORMAL").upper()
    if width not in ("NARROW", "NORMAL", "WIDE"):
        width = "NORMAL"
    permission = ""
    if slope == "ASCENDING":
        permission = "BULLISH"
    elif slope == "DESCENDING":
        permission = "BEARISH"
    character = "RANGE"
    if width == "NARROW" and slope in ("ASCENDING", "DESCENDING"):
        character = "DIRECTIONAL"
    elif width == "WIDE":
        character = "RANGE_BIAS"
    elif slope in ("ASCENDING", "DESCENDING"):
        character = "MILD_DIRECTIONAL"
    return {
        "slope": slope if slope in ("ASCENDING", "DESCENDING", "OVERLAP") else "OVERLAP",
        "width": width,
        "permission": permission,  # BULLISH | BEARISH | ""
        "permission_side": _side_from_slope(slope),
        "character": character,
        "current": current,
        "prior": pair.get("prior") or {},
        "available": bool(current),
    }


def classify_oi_structure(
    *,
    spot: float,
    oi_liquidity: Optional[List[Dict[str, Any]]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """OI as structure context — not a standalone directional signal."""
    spot_n = _num(spot)
    cpr = cpr_rules or {}
    oi_sup = cpr.get("oi_support") if isinstance(cpr.get("oi_support"), dict) else None
    oi_res = cpr.get("oi_resist") if isinstance(cpr.get("oi_resist"), dict) else None

    # Fallback from raw oi_liquidity list
    pe_wall = 0.0
    ce_wall = 0.0
    if not oi_sup or not oi_res:
        below = []
        above = []
        for row in oi_liquidity or []:
            strike = _num(row.get("strike") or row.get("price"))
            if strike <= 0 or spot_n <= 0:
                continue
            kind = str(row.get("kind") or row.get("type") or row.get("wall") or "").lower()
            pe_oi = _num(row.get("pe_oi") or row.get("put_oi"))
            ce_oi = _num(row.get("ce_oi") or row.get("call_oi"))
            if "pe" in kind or "support" in kind or pe_oi >= ce_oi:
                if strike <= spot_n:
                    below.append((strike, pe_oi or _num(row.get("oi"))))
            if "ce" in kind or "resist" in kind or ce_oi > pe_oi:
                if strike >= spot_n:
                    above.append((strike, ce_oi or _num(row.get("oi"))))
        if below:
            below.sort(key=lambda x: (abs(spot_n - x[0]), -x[1]))
            pe_wall = below[0][0]
        if above:
            above.sort(key=lambda x: (abs(x[0] - spot_n), -x[1]))
            ce_wall = above[0][0]

    support = _num((oi_sup or {}).get("price") or (oi_sup or {}).get("strike") or pe_wall)
    resist = _num((oi_res or {}).get("price") or (oi_res or {}).get("strike") or ce_wall)
    dist_sup = round(spot_n - support, 2) if support > 0 and spot_n > 0 else None
    dist_res = round(resist - spot_n, 2) if resist > 0 and spot_n > 0 else None

    near_sup = dist_sup is not None and 0 <= dist_sup <= max(25.0, spot_n * 0.0015)
    near_res = dist_res is not None and 0 <= dist_res <= max(25.0, spot_n * 0.0015)
    room_ce = dist_res if dist_res is not None else None
    room_pe = dist_sup if dist_sup is not None else None

    context = "NEUTRAL"
    if near_sup and not near_res:
        context = "SUPPORTIVE"  # good CE environment if bullish permission
    elif near_res and not near_sup:
        context = "RESISTIVE"  # don't chase CE / good PE environment if bearish
    elif near_sup and near_res:
        context = "SQUEEZE"

    return {
        "support": support or None,
        "resist": resist or None,
        "dist_support": dist_sup,
        "dist_resist": dist_res,
        "near_support": bool(near_sup),
        "near_resist": bool(near_res),
        "room_to_resist": room_ce,
        "room_to_support": room_pe,
        "context": context,
    }


def _resample_candles(candles: List[Dict[str, Any]], minutes: int) -> List[Dict[str, Any]]:
    """Bucket 5m-ish candles into higher TF bars by unix time."""
    if not candles or minutes <= 0:
        return []
    bucket_sec = int(minutes) * 60
    buckets: Dict[int, Dict[str, Any]] = {}
    order: List[int] = []
    for c in candles:
        t = int(_num(c.get("time")))
        if t <= 0:
            continue
        key = t - (t % bucket_sec)
        o = _num(c.get("open") or c.get("close"))
        h = _num(c.get("high") or o)
        l = _num(c.get("low") or o)
        cl = _num(c.get("close") or o)
        vol = _num(c.get("volume"))
        if key not in buckets:
            buckets[key] = {
                "time": key,
                "open": o,
                "high": h,
                "low": l,
                "close": cl,
                "volume": vol,
            }
            order.append(key)
        else:
            b = buckets[key]
            b["high"] = max(b["high"], h)
            b["low"] = min(b["low"], l) if b["low"] > 0 else l
            b["close"] = cl
            b["volume"] = _num(b.get("volume")) + vol
    return [buckets[k] for k in order]


def classify_h1_trend(h1_candles: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """UP / DOWN / CHOP from recent 1H structure (HH+HL / LH+LL)."""
    bars = list(h1_candles or [])[-20:]
    if len(bars) < 4:
        return {"trend": "CHOP", "structure": "INSUFFICIENT", "available": False}

    closes = [_num(b.get("close")) for b in bars]
    highs = [_num(b.get("high")) for b in bars]
    lows = [_num(b.get("low")) for b in bars]
    # Swing proxies: last 3 segment highs/lows
    seg = max(3, len(bars) // 4)
    chunks = []
    for i in range(0, len(bars), seg):
        part = bars[i : i + seg]
        if not part:
            continue
        chunks.append(
            {
                "high": max(_num(p.get("high")) for p in part),
                "low": min(_num(p.get("low")) for p in part),
                "close": _num(part[-1].get("close")),
            }
        )
    if len(chunks) < 3:
        # Fallback: compare first half vs second half
        mid = len(bars) // 2
        first, second = bars[:mid], bars[mid:]
        hh = max(highs[mid:]) > max(highs[:mid])
        hl = min(lows[mid:]) > min(lows[:mid])
        lh = max(highs[mid:]) < max(highs[:mid])
        ll = min(lows[mid:]) < min(lows[:mid])
    else:
        a, b, c = chunks[-3], chunks[-2], chunks[-1]
        hh = c["high"] > b["high"] >= a["high"] * 0.999
        hl = c["low"] > b["low"]
        lh = c["high"] < b["high"] <= a["high"] * 1.001
        ll = c["low"] < b["low"]

    # Soften: allow 2-chunk compare
    if len(chunks) >= 2:
        b, c = chunks[-2], chunks[-1]
        hh = hh or (c["high"] > b["high"] and c["close"] > b["close"])
        hl = hl or (c["low"] >= b["low"] * 0.999 and c["close"] > b["close"])
        lh = lh or (c["high"] < b["high"] and c["close"] < b["close"])
        ll = ll or (c["low"] < b["low"] and c["close"] < b["close"])

    if hh and hl and not (lh and ll):
        trend, structure = "UP", "HH_HL"
    elif lh and ll and not (hh and hl):
        trend, structure = "DOWN", "LH_LL"
    else:
        # Range / mixed = real CHOP
        recent_range = max(highs[-6:]) - min(lows[-6:]) if len(highs) >= 6 else max(highs) - min(lows)
        move = abs(closes[-1] - closes[0]) if closes else 0
        if recent_range > 0 and move / recent_range < 0.35:
            trend, structure = "CHOP", "RANGE"
        else:
            trend, structure = "CHOP", "MIXED"

    vwap_side = "FLAT"
    # Session VWAP approx from H1 closes
    if closes:
        vwap = sum(closes) / len(closes)
        if closes[-1] > vwap * 1.0003:
            vwap_side = "ABOVE"
        elif closes[-1] < vwap * 0.9997:
            vwap_side = "BELOW"

    return {
        "trend": trend,
        "structure": structure,
        "vwap_side": vwap_side,
        "available": True,
        "bars": len(bars),
    }


_SESSION_MOVE_THRESH = {
    "NIFTY": 80.0,
    "BANKNIFTY": 120.0,
    "SENSEX": 200.0,
}

_SESSION_DISPLAY = {
    "BEARISH": "Bearish ↓",
    "BULLISH": "Bullish ↑",
    "NEUTRAL": "Neutral",
}


def _session_move_threshold(symbol: str) -> float:
    sym = str(symbol or "NIFTY").upper()
    if "SENSEX" in sym:
        return _SESSION_MOVE_THRESH["SENSEX"]
    if "BANK" in sym:
        return _SESSION_MOVE_THRESH["BANKNIFTY"]
    return _SESSION_MOVE_THRESH["NIFTY"]


def session_trend_override_enabled() -> bool:
    """When true, 1H CHOP can yield to obvious session MSS/regime/move for permission."""
    return os.environ.get("MTF_SESSION_TREND_OVERRIDE", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def compute_session_trend(
    *,
    mss_5m_summary: Optional[Dict[str, Any]] = None,
    regime: Optional[Dict[str, Any]] = None,
    spot: float = 0.0,
    session_open: float = 0.0,
    symbol: str = "NIFTY",
) -> Dict[str, Any]:
    """Chart-aligned session bias (MSS + regime + open-to-now), not HH/HL 1H structure."""
    mss = mss_5m_summary if isinstance(mss_5m_summary, dict) else {}
    reg = regime if isinstance(regime, dict) else {}
    bias = str(mss.get("bias") or "").upper()
    session_pts: Optional[float] = None
    if spot > 0 and session_open > 0:
        session_pts = round(spot - session_open, 2)

    detail_parts: List[str] = []
    label = "NEUTRAL"
    source = "mixed"

    if bias in ("BEARISH", "BULLISH"):
        label = bias
        source = "mss+regime"
        detail_parts.append(f"MSS {bias}")
    else:
        regime_name = str(reg.get("regime") or "").upper()
        strength = _num(reg.get("regime_strength"))
        if regime_name == "TRENDING_DOWN" and strength >= 50:
            label = "BEARISH"
            source = "mss+regime"
            detail_parts.append(regime_name.replace("_", " "))
        elif regime_name == "TRENDING_UP" and strength >= 50:
            label = "BULLISH"
            source = "mss+regime"
            detail_parts.append(regime_name.replace("_", " "))
        elif session_pts is not None:
            thr = _session_move_threshold(symbol)
            if session_pts <= -thr:
                label = "BEARISH"
                source = "session_move"
                detail_parts.append(f"{session_pts:+.0f} pts from open")
            elif session_pts >= thr:
                label = "BULLISH"
                source = "session_move"
                detail_parts.append(f"{session_pts:+.0f} pts from open")

    detail = " · ".join(detail_parts) if detail_parts else "No clear session bias"
    return {
        "label": label,
        "source": source,
        "detail": detail,
        "session_pts": session_pts,
        "display": _SESSION_DISPLAY.get(label, label.title()),
    }


def _effective_h1_for_permission(
    *,
    h1: Dict[str, Any],
    session_trend: Optional[Dict[str, Any]],
    preferred: str,
    micro_state: str,
) -> Tuple[str, bool]:
    """Map raw 1H structure to permission trend; optional session override when 1H is CHOP."""
    h1_raw = str(h1.get("trend") or "CHOP").upper()
    sess = session_trend if isinstance(session_trend, dict) else {}
    sess_label = str(sess.get("label") or "").upper()
    pref = str(preferred or "").upper()
    micro_u = str(micro_state or "").upper()
    if not session_trend_override_enabled() or h1_raw != "CHOP":
        return h1_raw, False
    if sess_label == "BEARISH" and pref == "PE" and micro_u != "MICRO_UP":
        return "DOWN", True
    if sess_label == "BULLISH" and pref == "CE" and micro_u != "MICRO_DOWN":
        return "UP", True
    return h1_raw, False


def classify_m15_alignment(
    *,
    m15_candles: Optional[List[Dict[str, Any]]] = None,
    permitted_side: str = "",
    mss_summary: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """ALIGNED / COUNTER / NEUTRAL vs permitted side. COUNTER means WAIT, not flip."""
    side = str(permitted_side or "").upper()
    bias = ""
    summary = mss_summary or {}
    mss_bias = str(summary.get("bias") or "").upper()
    if mss_bias in ("BULLISH", "UP", "CE"):
        bias = "CE"
    elif mss_bias in ("BEARISH", "DOWN", "PE"):
        bias = "PE"
    else:
        bars = list(m15_candles or [])[-12:]
        if len(bars) >= 4:
            first = _num(bars[0].get("close"))
            last = _num(bars[-1].get("close"))
            if last > first * 1.0004:
                bias = "CE"
            elif last < first * 0.9996:
                bias = "PE"

    if not side or not bias:
        state = "NEUTRAL"
    elif bias == side:
        state = "ALIGNED"
    else:
        state = "COUNTER"

    return {
        "state": state,
        "bias": bias,
        "permitted_side": side,
        "available": True,
    }


def _preferred_side(week: Dict[str, Any], day: Dict[str, Any]) -> Tuple[str, str]:
    """Return (preferred_side, mode) where mode is WITH_TREND | COUNTER_DAY | NONE."""
    w = str(week.get("slope") or "OVERLAP").upper()
    d = str(day.get("slope") or "OVERLAP").upper()
    w_side = _side_from_slope(w)
    d_side = _side_from_slope(d)

    if w_side and d_side and w_side == d_side:
        return d_side, "WITH_TREND"
    if w_side and d_side and w_side != d_side:
        # Trust day for immediate character; week remains regime → COUNTER_DAY
        return d_side, "COUNTER_DAY"
    if d_side:
        return d_side, "DAY_LEAD"
    if w_side:
        return w_side, "WEEK_LEAD"
    return "", "NONE"


def compute_setup_score(
    *,
    week: Dict[str, Any],
    day: Dict[str, Any],
    oi: Dict[str, Any],
    h1: Dict[str, Any],
    m15: Dict[str, Any],
    micro: Optional[Dict[str, Any]] = None,
    mode: str = "WITH_TREND",
) -> int:
    """Rule-weighted setup score 0–100 — not calibrated probability."""
    score = 40
    if week.get("slope") in ("ASCENDING", "DESCENDING"):
        score += 8
    if day.get("slope") in ("ASCENDING", "DESCENDING"):
        score += 10
    if day.get("width") == "NARROW":
        score += 6
    elif day.get("width") == "WIDE":
        score -= 4
    if h1.get("trend") in ("UP", "DOWN"):
        score += 12
    elif h1.get("trend") == "CHOP":
        score -= 15
    if m15.get("state") == "ALIGNED":
        score += 10
    elif m15.get("state") == "COUNTER":
        score -= 12
    micro = micro or {}
    strength = int(_num(micro.get("strength")))
    state = str(micro.get("state") or "").upper()
    if state in ("MICRO_UP", "MICRO_DOWN"):
        score += min(18, strength // 5)
    elif state == "MICRO_CHOP":
        score -= 20
    elif state == "MICRO_TRANSITION":
        score -= 5
    oi_ctx = str(oi.get("context") or "")
    side = str(m15.get("permitted_side") or "")
    if side == "CE" and oi_ctx == "SUPPORTIVE":
        score += 8
    if side == "PE" and oi_ctx == "RESISTIVE":
        score += 8
    if side == "CE" and oi.get("near_resist"):
        score -= 10
    if side == "PE" and oi.get("near_support"):
        score -= 10
    if mode == "COUNTER_DAY":
        score -= 12
    if mode == "SUPPORT_RECLAIM":
        score += 8
    return int(max(0, min(100, score)))


def _major_support_hold(
    spot: float,
    oi: Dict[str, Any],
    cpr_rules: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """True when spot is holding above a major support (S3/S2/OI/PDL/etc.)."""
    spot_n = _num(spot)
    if spot_n <= 0:
        return {"held": False}
    tol = max(35.0, spot_n * 0.0012)
    structure = (cpr_rules or {}).get("structure") if isinstance(cpr_rules, dict) else {}
    structure = structure if isinstance(structure, dict) else {}
    keys = structure.get("key_levels") if isinstance(structure.get("key_levels"), dict) else {}

    best_name = ""
    best_px = 0.0
    best_dist = None
    for name in ("S3", "S2", "S1", "PDL", "WL", "OI_Support", "BC", "wS1", "wBC"):
        px = _num(keys.get(name))
        if px <= 0:
            continue
        dist = spot_n - px
        # Held: at or slightly through, then reclaiming — within a wide bounce band
        if -tol * 0.2 <= dist <= tol * 2.8:
            if best_dist is None or abs(dist) < abs(best_dist):
                best_name, best_px, best_dist = name, px, dist

    oi_sup = _num(oi.get("support"))
    if oi_sup > 0:
        dist = spot_n - oi_sup
        if -tol * 0.2 <= dist <= tol * 2.8:
            if best_dist is None or abs(dist) < abs(best_dist):
                best_name, best_px, best_dist = "OI_Support", oi_sup, dist

    near = bool(oi.get("near_support")) or str(oi.get("context") or "") in ("SUPPORTIVE", "SQUEEZE")
    if best_px <= 0 and near and oi_sup > 0:
        best_name, best_px, best_dist = "OI_Support", oi_sup, spot_n - oi_sup

    if best_px <= 0:
        return {"held": False}
    # Require either named hold or OI near-support
    if not near and best_dist is not None and best_dist > tol * 1.6:
        return {"held": False, "name": best_name, "price": best_px, "dist": best_dist}
    return {
        "held": True,
        "name": best_name,
        "price": round(best_px, 2),
        "dist": round(best_dist, 2) if best_dist is not None else None,
    }


def _be_levels(
    cpr_rules: Optional[Dict[str, Any]] = None,
    breakeven: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Extract frozen BE+/BE− from breakeven snapshot or cpr_rules."""
    be = breakeven if isinstance(breakeven, dict) else {}
    cpr = cpr_rules if isinstance(cpr_rules, dict) else {}
    nested = cpr.get("breakeven") if isinstance(cpr.get("breakeven"), dict) else {}
    be_up = _num(
        be.get("upper_breakeven")
        or be.get("be_plus")
        or cpr.get("upper_breakeven")
        or cpr.get("be_plus")
        or nested.get("upper_breakeven")
        or nested.get("be_plus")
    )
    be_dn = _num(
        be.get("lower_breakeven")
        or be.get("be_minus")
        or cpr.get("lower_breakeven")
        or cpr.get("be_minus")
        or nested.get("lower_breakeven")
        or nested.get("be_minus")
    )
    if be_up <= 0 or be_dn <= 0 or be_up <= be_dn:
        return {"available": False, "be_up": 0.0, "be_dn": 0.0, "tol": 0.0}
    mid = (be_up + be_dn) / 2.0
    tol = max(20.0, mid * 0.0008)
    return {"available": True, "be_up": be_up, "be_dn": be_dn, "tol": tol}


def try_be_expansion(
    *,
    spot: float,
    micro: Dict[str, Any],
    cpr_rules: Optional[Dict[str, Any]] = None,
    breakeven: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """YES C: spot held outside BE with micro agree — escape 1H chop / mid-range sit."""
    levels = _be_levels(cpr_rules, breakeven)
    if not levels.get("available"):
        return {"ok": False, "reason": "no BE levels"}
    spot_n = _num(spot)
    if spot_n <= 0:
        return {"ok": False, "reason": "no spot"}
    be_up = float(levels["be_up"])
    be_dn = float(levels["be_dn"])
    tol = float(levels["tol"])
    micro_state = str(micro.get("state") or "").upper()
    strength = int(_num(micro.get("strength")))

    # Clearly outside BE− → PE continuation (UP micro = reverse path, not expand)
    if spot_n <= be_dn - tol * 0.15 and micro_state != "MICRO_UP":
        # Deep outside BE: allow even weak chop — the expansion already happened
        deep = spot_n <= be_dn - tol
        if micro_state == "MICRO_CHOP" and not deep and strength > 0 and strength < 25:
            return {"ok": False, "reason": "micro chop too dead"}
        if micro_state in ("MICRO_DOWN", "MICRO_TRANSITION", "", "MICRO_CHOP") or strength >= 40 or deep:
            return {
                "ok": True,
                "side": "PE",
                "regime": "BE_EXPANSION",
                "phase": "EXPAND_PE",
                "reason": f"Expansion PE — outside BE− {be_dn:.0f} · micro {micro_state.replace('MICRO_', '') or 'ok'}",
                "be_dn": be_dn,
                "be_up": be_up,
            }
    # Clearly outside BE+ → CE continuation
    if spot_n >= be_up + tol * 0.15 and micro_state != "MICRO_DOWN":
        deep = spot_n >= be_up + tol
        if micro_state == "MICRO_CHOP" and not deep and strength > 0 and strength < 25:
            return {"ok": False, "reason": "micro chop too dead"}
        if micro_state in ("MICRO_UP", "MICRO_TRANSITION", "", "MICRO_CHOP") or strength >= 40 or deep:
            return {
                "ok": True,
                "side": "CE",
                "regime": "BE_EXPANSION",
                "phase": "EXPAND_CE",
                "reason": f"Expansion CE — outside BE+ {be_up:.0f} · micro {micro_state.replace('MICRO_', '') or 'ok'}",
                "be_dn": be_dn,
                "be_up": be_up,
            }
    return {"ok": False, "reason": "not outside BE with micro"}


def try_be_reverse(
    *,
    spot: float,
    micro: Dict[str, Any],
    cpr_rules: Optional[Dict[str, Any]] = None,
    breakeven: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """YES B: first-touch zone at BE + micro flipped away from the line."""
    levels = _be_levels(cpr_rules, breakeven)
    if not levels.get("available"):
        return {"ok": False, "reason": "no BE levels"}
    spot_n = _num(spot)
    be_up = float(levels["be_up"])
    be_dn = float(levels["be_dn"])
    tol = float(levels["tol"])
    micro_state = str(micro.get("state") or "").upper()
    strength = int(_num(micro.get("strength")))
    if strength > 0 and strength < 45:
        return {"ok": False, "reason": "micro too weak"}

    near_dn = abs(spot_n - be_dn) <= tol * 1.25
    near_up = abs(spot_n - be_up) <= tol * 1.25
    # At BE−, micro UP → CE bounce
    if near_dn and micro_state == "MICRO_UP" and spot_n >= be_dn - tol * 0.35:
        return {
            "ok": True,
            "side": "CE",
            "regime": "BE_REVERSE",
            "phase": "REVERSE_CE",
            "reason": f"BE reverse CE — reject BE− {be_dn:.0f}",
            "be_dn": be_dn,
            "be_up": be_up,
        }
    # At BE+, micro DOWN → PE fade
    if near_up and micro_state == "MICRO_DOWN" and spot_n <= be_up + tol * 0.35:
        return {
            "ok": True,
            "side": "PE",
            "regime": "BE_REVERSE",
            "phase": "REVERSE_PE",
            "reason": f"BE reverse PE — reject BE+ {be_up:.0f}",
            "be_dn": be_dn,
            "be_up": be_up,
        }
    return {"ok": False, "reason": "no BE reverse"}


def try_be_travel(
    *,
    spot: float,
    micro: Dict[str, Any],
    cpr_rules: Optional[Dict[str, Any]] = None,
    breakeven: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """YES A: approaching BE with micro agree — structure/WAITING, not mid-band chase."""
    levels = _be_levels(cpr_rules, breakeven)
    if not levels.get("available"):
        return {"ok": False, "reason": "no BE levels"}
    spot_n = _num(spot)
    be_up = float(levels["be_up"])
    be_dn = float(levels["be_dn"])
    tol = float(levels["tol"])
    micro_state = str(micro.get("state") or "").upper()

    # Between BEs but closing in on BE− from above
    dist_dn = spot_n - be_dn
    if tol * 0.4 < dist_dn <= tol * 3.0 and micro_state == "MICRO_DOWN" and spot_n < be_up - tol:
        return {
            "ok": True,
            "side": "PE",
            "regime": "BE_TRAVEL",
            "phase": "TRAVEL_PE",
            "reason": f"Travel PE — approaching BE− {be_dn:.0f}",
            "waiting": True,
            "be_dn": be_dn,
            "be_up": be_up,
        }
    dist_up = be_up - spot_n
    if tol * 0.4 < dist_up <= tol * 3.0 and micro_state == "MICRO_UP" and spot_n > be_dn + tol:
        return {
            "ok": True,
            "side": "CE",
            "regime": "BE_TRAVEL",
            "phase": "TRAVEL_CE",
            "reason": f"Travel CE — approaching BE+ {be_up:.0f}",
            "waiting": True,
            "be_dn": be_dn,
            "be_up": be_up,
        }
    return {"ok": False, "reason": "not traveling into BE"}


def try_support_reclaim_ce(
    *,
    spot: float,
    oi: Dict[str, Any],
    h1: Dict[str, Any],
    micro: Dict[str, Any],
    cpr_rules: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Window B: after sweep into support, unlock CE when micro turns UP and level holds."""
    micro_state = str(micro.get("state") or "").upper()
    strength = int(_num(micro.get("strength")))
    if micro_state != "MICRO_UP":
        return {"ok": False, "reason": "micro not UP"}
    if strength > 0 and strength < 45:
        return {"ok": False, "reason": "micro UP too weak"}

    hold = _major_support_hold(spot, oi, cpr_rules)
    if not hold.get("held"):
        return {"ok": False, "reason": "no support hold"}

    # Don't flip CE while jammed into resistance without support context
    if oi.get("near_resist") and not oi.get("near_support") and not hold.get("held"):
        return {"ok": False, "reason": "into resistance"}

    h1_trend = str(h1.get("trend") or "CHOP").upper()
    if h1_trend == "DOWN" and strength < 55:
        return {"ok": False, "reason": "1H still down — need stronger micro"}

    stage = str((cpr_rules or {}).get("stage") or "").upper()
    name = hold.get("name") or "support"
    px = hold.get("price")
    reason = f"Support reclaim CE — {name}"
    if px:
        reason += f" {px:.0f} held"
    reason += " · micro UP"
    if stage in ("SWEEP_REVERSAL", "WATCH_BREAK", "CONTINUE_TREND"):
        reason = f"Bounce after sweep · {reason}"

    return {
        "ok": True,
        "side": "CE",
        "support_name": name,
        "support_price": px,
        "reason": reason,
        "phase": "BOUNCE_CE",
    }


def resolve_mtf_permission(
    *,
    spot: float,
    week: Dict[str, Any],
    day: Dict[str, Any],
    oi: Dict[str, Any],
    h1: Dict[str, Any],
    m15: Dict[str, Any],
    micro: Optional[Dict[str, Any]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
    breakeven: Optional[Dict[str, Any]] = None,
    session_trend: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Combine layers into allowed_side + regime + plain reasons.

    Sequential windows (not dual BUY):
    - Window A: preferred PE/CE with micro agree
    - Soft micro wait: structure side kept, ENTER blocked → WAITING (not hard NO_TRADE)
    - Window B: support reclaim CE when S2/S3/OI held + MICRO_UP (invalidates PE)
    - YES C: BE expansion outside BE+/− (escapes 1H chop)
    - YES B: BE reverse at first touch
    - YES A: BE travel approaching line (WAITING structure)
    """
    preferred, mode = _preferred_side(week, day)
    micro = micro or {}
    micro_state = str(micro.get("state") or "").upper()
    h1_trend, session_h1_override = _effective_h1_for_permission(
        h1=h1,
        session_trend=session_trend,
        preferred=preferred,
        micro_state=micro_state,
    )
    reasons: List[str] = []
    regime = "BLOCKED"
    allowed = ""
    phase = "NONE"
    waiting_for_micro = False
    structure_side = ""
    if session_h1_override and h1_trend == "DOWN":
        reasons.append("1H swings mixed — session bearish, PE path")
    elif session_h1_override and h1_trend == "UP":
        reasons.append("1H swings mixed — session bullish, CE path")

    # Remap m15 vs preferred
    m15_eff = classify_m15_alignment(
        m15_candles=None,
        permitted_side=preferred,
        mss_summary={"bias": m15.get("bias")},
    )
    if m15.get("state") in ("ALIGNED", "COUNTER", "NEUTRAL") and preferred:
        # keep provided m15 if already vs preferred
        if str(m15.get("permitted_side") or "").upper() == preferred:
            m15_eff = m15

    if not preferred:
        reasons.append("No weekly/daily directional character")
        regime = "CHOP"
    elif h1_trend == "CHOP":
        reasons.append("1H chop — wait for structure to resolve")
        regime = "CHOP"
    elif preferred == "CE" and h1_trend == "DOWN" and mode != "COUNTER_DAY":
        reasons.append("1H down — wait for reclaim")
        regime = "COUNTER"
    elif preferred == "PE" and h1_trend == "UP" and mode != "COUNTER_DAY":
        reasons.append("1H up — wait for reclaim")
        regime = "COUNTER"
    elif mode == "COUNTER_DAY":
        # Day leads; require H1 agree with day side
        need = "DOWN" if preferred == "PE" else "UP"
        if h1_trend != need:
            reasons.append("Counter-day — wait for 1H to agree with day character")
            regime = "COUNTER"
        elif m15_eff.get("state") == "COUNTER":
            reasons.append("15M counter — wait for alignment")
            regime = "COUNTER"
        else:
            allowed = preferred
            regime = "COUNTER_DAY"
            reasons.append("Counter-day path — lower setup score")
            phase = "WITH_TREND"
    else:
        # WITH_TREND / DAY_LEAD / WEEK_LEAD
        need = "UP" if preferred == "CE" else "DOWN"
        if h1_trend != need and h1_trend != "CHOP":
            # opposing H1
            reasons.append(f"1H {h1_trend.lower()} against permission — wait")
            regime = "COUNTER"
        elif m15_eff.get("state") == "COUNTER":
            reasons.append("15M counter — wait for recover")
            regime = "COUNTER"
        else:
            allowed = preferred
            regime = "WITH_TREND" if mode == "WITH_TREND" else mode
            phase = "WITH_TREND"

    # Wide CPR range bias: allow WITH_TREND only if stack strong; else block mid-chase
    if day.get("width") == "WIDE" and allowed:
        strong = (
            h1_trend in ("UP", "DOWN")
            and m15_eff.get("state") == "ALIGNED"
            and micro_state in ("MICRO_UP", "MICRO_DOWN")
            and int(_num(micro.get("strength"))) >= 60
        )
        if not strong and oi.get("context") not in ("SUPPORTIVE", "RESISTIVE"):
            # Prefer edge: if not near OI wall, block mid-range chase
            if not oi.get("near_support") and not oi.get("near_resist"):
                reasons.append("Wide CPR — no mid-range chase without strong alignment")
                allowed = ""
                regime = "RANGE_BIAS"
                phase = "RANGE"
            else:
                regime = "RANGE_EDGE"
                reasons.append("Wide CPR — edge setup")

    # OI chase veto
    if allowed == "CE" and oi.get("near_resist") and not oi.get("near_support"):
        room = oi.get("room_to_resist")
        if room is not None and room < max(15.0, _num(spot) * 0.0006):
            reasons.append("Against OI wall — do not chase CE into resistance")
            allowed = ""
            regime = "BLOCKED"
            phase = "BLOCKED"
    pe_into_support = False
    if allowed == "PE" and oi.get("near_support") and not oi.get("near_resist"):
        room = oi.get("room_to_support")
        if room is not None and room < max(15.0, _num(spot) * 0.0006):
            reasons.append("Against OI wall — do not chase PE into support")
            allowed = ""
            regime = "BLOCKED"
            pe_into_support = True
            phase = "BLOCKED"

    # Window B: support reclaim CE (invalidates PE chase / PE-after-bounce deadlock)
    reclaim = try_support_reclaim_ce(
        spot=spot, oi=oi, h1=h1, micro=micro, cpr_rules=cpr_rules
    )
    want_reclaim = bool(reclaim.get("ok")) and (
        preferred == "PE"
        or pe_into_support
        or str((cpr_rules or {}).get("stage") or "").upper() in ("SWEEP_REVERSAL", "WATCH_BREAK")
        or (allowed == "PE" and micro_state == "MICRO_UP")
        or (not allowed and preferred == "PE" and micro_state == "MICRO_UP")
        or (regime in ("COUNTER", "BLOCKED", "CHOP") and preferred == "PE" and micro_state == "MICRO_UP")
    )
    if want_reclaim and reclaim.get("ok"):
        allowed = "CE"
        regime = "SUPPORT_RECLAIM"
        phase = "BOUNCE_CE"
        reasons = [str(reclaim.get("reason"))] + [r for r in reasons if "Micro" not in r][:3]
        m15_eff = classify_m15_alignment(
            m15_candles=None,
            permitted_side="CE",
            mss_summary={"bias": m15.get("bias") or "BULLISH"},
        )
        if m15.get("state") in ("ALIGNED", "COUNTER", "NEUTRAL") and str(m15.get("permitted_side") or "").upper() == "CE":
            m15_eff = m15
        if m15_eff.get("state") == "COUNTER":
            # Soft: CE structure but 15M counter — wait, don't hard block reclaim thesis
            reasons.append("15M counter on reclaim — wait for alignment")
            waiting_for_micro = False
            structure_side = "CE"
            # keep allowed CE for candidate; micro gate next
        structure_side = "CE"

    # YES C / B / A — BE windows (escape chop / mid-range sit when lines are live)
    if regime != "SUPPORT_RECLAIM":
        expand = try_be_expansion(
            spot=spot, micro=micro, cpr_rules=cpr_rules, breakeven=breakeven
        )
        reverse = try_be_reverse(
            spot=spot, micro=micro, cpr_rules=cpr_rules, breakeven=breakeven
        )
        travel = try_be_travel(
            spot=spot, micro=micro, cpr_rules=cpr_rules, breakeven=breakeven
        )
        # Prefer expansion, then reverse, then travel — when base stack is dead/chop
        base_dead = regime in ("CHOP", "BLOCKED", "RANGE_BIAS", "COUNTER") or not allowed
        if expand.get("ok") and (base_dead or str(expand.get("side")) == preferred):
            allowed = str(expand["side"])
            regime = "BE_EXPANSION"
            phase = str(expand.get("phase") or "EXPAND")
            structure_side = allowed
            waiting_for_micro = False
            reasons = [str(expand.get("reason"))] + [r for r in reasons if "1H chop" not in r][:2]
        elif reverse.get("ok") and (base_dead or regime in ("WITH_TREND", "DAY_LEAD", "RANGE_EDGE")):
            allowed = str(reverse["side"])
            regime = "BE_REVERSE"
            phase = str(reverse.get("phase") or "REVERSE")
            structure_side = allowed
            waiting_for_micro = False
            reasons = [str(reverse.get("reason"))] + reasons[:2]
        elif travel.get("ok") and base_dead:
            allowed = str(travel["side"])
            regime = "BE_TRAVEL"
            phase = str(travel.get("phase") or "TRAVEL")
            structure_side = allowed
            # Travel = approach — keep WAITING until at line / reverse or expand
            waiting_for_micro = True
            reasons = [str(travel.get("reason"))] + [r for r in reasons if "1H chop" not in r][:2]

    # Micro opportunity gate
    micro_ok = True
    if allowed and micro_state and regime not in ("BE_EXPANSION", "BE_REVERSE", "BE_TRAVEL"):
        if allowed == "CE" and micro_state == "MICRO_DOWN":
            micro_ok = False
            waiting_for_micro = True
            phase = "WAIT_MICRO"
            structure_side = structure_side or "CE"
            reasons.append("Micro trend down — wait for current flow to turn")
        elif allowed == "PE" and micro_state == "MICRO_UP":
            micro_ok = False
            waiting_for_micro = True
            phase = "WAIT_MICRO"
            structure_side = structure_side or "PE"
            reasons.append("Micro trend up — wait for current flow to turn")
        elif micro_state == "MICRO_CHOP":
            micro_ok = False
            phase = "CHOP"
            reasons.append("Micro chop — no trade")
    # BE expansion already outside the line — don't kill on soft micro chop
    if allowed and not structure_side:
        structure_side = allowed

    # BE expansion/reverse are valid even if we arrived from CHOP
    be_live = regime in ("BE_EXPANSION", "BE_REVERSE")
    setup_valid = bool(allowed) and micro_ok and (
        be_live or regime not in ("BLOCKED", "CHOP")
    )
    if regime == "BE_TRAVEL":
        setup_valid = False  # approach only — WAITING
        waiting_for_micro = True
    # COUNTER / RANGE_BIAS without allowed → not valid
    if regime in ("COUNTER", "RANGE_BIAS") and not allowed:
        setup_valid = False
    # Soft micro: structure present but ENTER not allowed
    if waiting_for_micro and allowed and not micro_ok and micro_state != "MICRO_CHOP":
        setup_valid = False
    if regime == "BE_TRAVEL" and allowed:
        setup_valid = False

    score_mode = mode if regime == "COUNTER_DAY" else regime
    if regime == "SUPPORT_RECLAIM":
        score_mode = "SUPPORT_RECLAIM"
    elif regime in ("BE_EXPANSION", "BE_REVERSE", "BE_TRAVEL"):
        score_mode = "WITH_TREND"
    # Raw rule score only — no hard floors/ceilings that fake the number.
    score = compute_setup_score(
        week=week, day=day, oi=oi, h1=h1, m15=m15_eff, micro=micro,
        mode=score_mode,
    )

    plain = reasons[0] if reasons else (
        f"{'Bullish' if allowed == 'CE' else 'Bearish' if allowed == 'PE' else 'No'} permission"
    )

    live_structure = setup_valid or waiting_for_micro or phase in (
        "BOUNCE_CE", "EXPAND_PE", "EXPAND_CE", "REVERSE_CE", "REVERSE_PE", "TRAVEL_PE", "TRAVEL_CE"
    )
    return {
        "allowed_side": allowed if setup_valid else ("" if not waiting_for_micro else ""),
        "preferred_side": preferred,
        "structure_side": structure_side if live_structure else "",
        "regime": regime,
        "mode": mode,
        "phase": phase,
        "setup_valid": bool(setup_valid),
        "micro_ok": bool(micro_ok),
        "waiting_for_micro": bool(waiting_for_micro),
        "setup_score": score,
        "reasons": reasons[:4],
        "reason": plain,
        "m15": m15_eff,
    }


def build_mtf_packet(
    *,
    spot: float,
    daily_rows: Optional[List[Dict[str, Any]]] = None,
    daily_cpr: Optional[Dict[str, Any]] = None,
    candles_5m: Optional[List[Dict[str, Any]]] = None,
    oi_liquidity: Optional[List[Dict[str, Any]]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
    micro: Optional[Dict[str, Any]] = None,
    mss_15m_summary: Optional[Dict[str, Any]] = None,
    mss_5m_summary: Optional[Dict[str, Any]] = None,
    regime: Optional[Dict[str, Any]] = None,
    session_open: float = 0.0,
    symbol: str = "NIFTY",
    breakeven: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Full MTF evaluation from available inputs."""
    rows = list(daily_rows or [])
    week_pair = weekly_cpr_pair_from_daily_ohlc(rows)
    day_pair = daily_cpr_pair_from_daily_ohlc(rows)
    # Prefer live daily_cpr as "current" when provided
    if daily_cpr:
        day_pair = dict(day_pair)
        day_pair["current"] = daily_cpr
        day_pair["slope"] = cpr_slope(daily_cpr, day_pair.get("prior") or {})
        day_pair["width"] = day_type_from_cpr(daily_cpr)
        day_pair["available"] = True

    week = classify_week_cpr(week_pair=week_pair, spot=spot)
    day = classify_day_cpr(day_pair=day_pair, daily_cpr=daily_cpr)
    oi = classify_oi_structure(spot=spot, oi_liquidity=oi_liquidity, cpr_rules=cpr_rules)

    candles = list(candles_5m or [])
    h1_bars = _resample_candles(candles, 60)
    m15_bars = _resample_candles(candles, 15)
    h1 = classify_h1_trend(h1_bars)

    preferred, _mode = _preferred_side(week, day)
    m15 = classify_m15_alignment(
        m15_candles=m15_bars,
        permitted_side=preferred,
        mss_summary=mss_15m_summary,
    )

    # Merge BE into cpr_rules so helpers see frozen lines
    cpr_for_perm = dict(cpr_rules or {})
    if isinstance(breakeven, dict) and breakeven:
        cpr_for_perm.setdefault("upper_breakeven", breakeven.get("upper_breakeven") or breakeven.get("be_plus"))
        cpr_for_perm.setdefault("lower_breakeven", breakeven.get("lower_breakeven") or breakeven.get("be_minus"))
        cpr_for_perm["breakeven"] = breakeven

    session_trend = compute_session_trend(
        mss_5m_summary=mss_5m_summary,
        regime=regime,
        spot=spot,
        session_open=session_open,
        symbol=symbol,
    )

    permission = resolve_mtf_permission(
        spot=spot,
        week=week,
        day=day,
        oi=oi,
        h1=h1,
        m15=m15,
        micro=micro,
        cpr_rules=cpr_for_perm,
        breakeven=breakeven,
        session_trend=session_trend,
    )

    return {
        "available": True,
        "week": week,
        "day": day,
        "oi": oi,
        "h1": h1,
        "m15": m15,
        "session_trend": session_trend,
        "permission": permission,
        "h1_bars": len(h1_bars),
        "m15_bars": len(m15_bars),
        "breakeven": _be_levels(cpr_for_perm, breakeven),
    }
