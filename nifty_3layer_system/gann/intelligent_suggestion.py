"""
Intelligent Trade Suggestion Engine
===================================
Gann-range strike selection, upside-to-high filtering, reversal confirmation
(S/R + Order Blocks + OI), and end-of-day strike dedupe.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from gann.trade_strategy import premium_center, premium_stop, premium_targets

IST = timezone(timedelta(hours=5, minutes=30))

# How many strikes either side of ATM to scan for Gann-range premiums
STRIKE_SCAN_RADIUS = 4


def _float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except Exception:
        return default


def _leg(row: Dict[str, Any], side: str) -> Dict[str, Any]:
    side = (side or "CE").upper()
    if side == "CE":
        return (row or {}).get("ce") or (row or {}).get("CE") or {}
    return (row or {}).get("pe") or (row or {}).get("PE") or {}


def _ltp(leg: Dict[str, Any]) -> float:
    for k in ("last_price", "LTP", "ltp", "close"):
        v = _float((leg or {}).get(k))
        if v > 0:
            return v
    return 0.0


def _oi(leg: Dict[str, Any]) -> float:
    return _float((leg or {}).get("oi") or (leg or {}).get("OI"))


def gann_premium_range(seed_or_ltp: float) -> Dict[str, float]:
    """
    Defined Gann premium range for a premium seed/LTP:
      center → highest 360° target (T3).
    """
    seed = _float(seed_or_ltp)
    if seed <= 0:
        return {"center": 0.0, "high": 0.0, "stop": 0.0, "t1": 0.0, "t2": 0.0, "t3": 0.0}
    center = premium_center(seed) or premium_center(seed * 1.05) or seed
    # If LTP itself is the working premium, also allow center derived from LTP
    if center <= 0:
        center = seed
    targets = premium_targets(center, count=3)
    high = targets[-1] if targets else center
    return {
        "center": round(float(center), 2),
        "high": round(float(high), 2),
        "stop": round(float(premium_stop(center) or 0), 2),
        "t1": round(float(targets[0]), 2) if len(targets) > 0 else 0.0,
        "t2": round(float(targets[1]), 2) if len(targets) > 1 else 0.0,
        "t3": round(float(targets[2]), 2) if len(targets) > 2 else 0.0,
    }


def premium_in_gann_range(ltp: float, gann: Dict[str, float], *, soft: bool = True) -> bool:
    """Premium must sit inside (or tightly around) center → high Gann band."""
    px = _float(ltp)
    center = _float(gann.get("center"))
    high = _float(gann.get("high"))
    if px <= 0 or center <= 0 or high <= 0:
        return False
    lo = min(center, high)
    hi = max(center, high)
    # Soft band: allow slight underflow toward stop / small overshoot past high
    if soft:
        pad_lo = max(2.0, lo * 0.08)
        pad_hi = max(2.0, hi * 0.05)
        return (lo - pad_lo) <= px <= (hi + pad_hi)
    return lo <= px <= hi


def upside_to_gann_high(ltp: float, gann: Dict[str, float]) -> float:
    """Points of premium upside from current LTP to the highest Gann value."""
    px = _float(ltp)
    high = _float(gann.get("high"))
    if px <= 0 or high <= 0:
        return 0.0
    return round(max(0.0, high - px), 2)


def select_gann_range_strike(
    *,
    spot: float,
    side: str,
    oc_data: Optional[Dict[str, Any]] = None,
    strike_round: float = 100.0,
    prefer_itm: bool = False,
    fallback_ltp: float = 0.0,
    premium_t1: float = 20.0,
    premium_t2: float = 50.0,
    ltp_min: float = 15.0,
    ltp_max: float = 180.0,
    exclude_strikes: Optional[List[float]] = None,
) -> Dict[str, Any]:
    """
    Dynamically pick the option strike whose premium:
      1) Falls inside the Gann center→high range
      2) Has enough upside toward the high Gann value (>= premium_t1)
    Among valid strikes, maximize upside + liquidity (OI), prefer ATM/ITM lightly.
    """
    side = (side or "CE").upper()
    spot = _float(spot)
    strike_round = _float(strike_round, 100.0) or 100.0
    atm = round(spot / strike_round) * strike_round if spot > 0 else 0.0
    excluded = {round(_float(x), 2) for x in (exclude_strikes or []) if _float(x) > 0}

    empty = {
        "strike": float(atm),
        "ltp": round(_float(fallback_ltp), 2),
        "atm": float(atm),
        "oi": 0.0,
        "reason": "no_candidates",
        "gann_center": 0.0,
        "gann_high": 0.0,
        "upside_pts": 0.0,
        "in_gann_range": False,
    }
    if atm <= 0:
        empty["reason"] = "no_spot"
        return empty

    parsed: Dict[float, Dict[str, Any]] = {}
    for key, row in (oc_data or {}).items():
        try:
            parsed[float(key)] = row or {}
        except Exception:
            continue

    # Build candidate ladder ATM ± radius (ITM-first ordering if prefer_itm)
    offsets = list(range(-STRIKE_SCAN_RADIUS, STRIKE_SCAN_RADIUS + 1))
    if prefer_itm:
        if side == "CE":
            offsets.sort(key=lambda o: (0 if o < 0 else 1, abs(o)))
        else:
            offsets.sort(key=lambda o: (0 if o > 0 else 1, abs(o)))
    else:
        offsets.sort(key=lambda o: abs(o))

    candidates = [atm + o * strike_round for o in offsets]
    ranked: List[Dict[str, Any]] = []

    for strike in candidates:
        if strike <= 0 or round(strike, 2) in excluded:
            continue
        row = parsed.get(float(strike)) or {}
        leg = _leg(row, side)
        ltp = _ltp(leg)
        if ltp <= 0 and abs(strike - atm) < 0.1 and fallback_ltp > 0:
            ltp = _float(fallback_ltp)
        if ltp <= 0:
            continue

        # Gann range is derived from the strike's own premium seed (live LTP)
        gann = gann_premium_range(ltp)
        in_range = premium_in_gann_range(ltp, gann, soft=True)
        upside = upside_to_gann_high(ltp, gann)
        oi = _oi(leg)

        # Hard filters for intelligent selection
        if not in_range:
            continue
        # Must have room to expand toward Gann high at least to T1 scalp size
        min_upside = max(float(premium_t1) * 0.75, 8.0)
        if upside < min_upside:
            continue
        # Keep premiums tradeable
        if ltp < ltp_min * 0.7 or ltp > ltp_max * 1.35:
            continue

        score = upside * 2.0 + (oi / 1000.0)
        # Prefer premium sitting near/below center (more room to high)
        center = _float(gann.get("center"))
        if center > 0 and ltp <= center * 1.05:
            score += 25
        elif center > 0 and ltp <= center * 1.15:
            score += 10
        # Liquidity / band comfort
        if ltp_min <= ltp <= ltp_max:
            score += 20
        if upside >= float(premium_t2) * 0.8:
            score += 15
        if abs(strike - atm) < 0.1:
            score += 6
        if prefer_itm and side == "CE" and strike < atm:
            score += 8
        if prefer_itm and side == "PE" and strike > atm:
            score += 8

        ranked.append(
            {
                "strike": float(strike),
                "ltp": round(ltp, 2),
                "oi": oi,
                "atm": float(atm),
                "score": score,
                "gann_center": gann["center"],
                "gann_high": gann["high"],
                "gann_t1": gann["t1"],
                "gann_t2": gann["t2"],
                "gann_t3": gann["t3"],
                "gann_stop": gann["stop"],
                "upside_pts": upside,
                "in_gann_range": True,
                "reason": "gann_range",
            }
        )

    if ranked:
        ranked.sort(key=lambda r: (-float(r["score"]), abs(float(r["strike"]) - atm)))
        best = dict(ranked[0])
        best.pop("score", None)
        best["alternates"] = [
            {"strike": r["strike"], "ltp": r["ltp"], "upside_pts": r["upside_pts"]}
            for r in ranked[1:4]
        ]
        return best

    # Soft fallback: best ATM±1 by upside even if strict range failed
    soft: List[Dict[str, Any]] = []
    for strike in [atm, atm - strike_round, atm + strike_round]:
        if strike <= 0 or round(strike, 2) in excluded:
            continue
        row = parsed.get(float(strike)) or {}
        leg = _leg(row, side)
        ltp = _ltp(leg)
        if ltp <= 0 and abs(strike - atm) < 0.1 and fallback_ltp > 0:
            ltp = _float(fallback_ltp)
        if ltp <= 0:
            continue
        gann = gann_premium_range(ltp)
        upside = upside_to_gann_high(ltp, gann)
        soft.append(
            {
                "strike": float(strike),
                "ltp": round(ltp, 2),
                "oi": _oi(leg),
                "atm": float(atm),
                "gann_center": gann["center"],
                "gann_high": gann["high"],
                "gann_t1": gann["t1"],
                "gann_t2": gann["t2"],
                "gann_t3": gann["t3"],
                "gann_stop": gann["stop"],
                "upside_pts": upside,
                "in_gann_range": premium_in_gann_range(ltp, gann, soft=True),
                "reason": "soft_fallback",
            }
        )
    if soft:
        soft.sort(key=lambda r: (-float(r.get("upside_pts") or 0), abs(float(r["strike"]) - atm)))
        return soft[0]

    empty["reason"] = "atm_fallback"
    return empty


def score_reversal(
    *,
    side: str,
    blocks: Optional[List[Dict[str, Any]]] = None,
    support: Optional[Dict[str, Any]] = None,
    resistance: Optional[Dict[str, Any]] = None,
    market: Optional[Dict[str, Any]] = None,
    now_index_max: float = 25.0,
) -> Dict[str, Any]:
    """
    Confirm high-probability reversal / continuation entry using OB + OI + S/R.
    Returns score 0-5, confirmed bool, and human reasons.
    """
    side = (side or "CE").upper()
    market = market or {}
    blocks = blocks or []
    reasons: List[str] = []
    score = 0

    # 1) Nearby S/R alignment
    if side == "CE" and support and _float(support.get("distance"), 999) <= now_index_max:
        score += 1
        reasons.append(f"support {support.get('price')} ({support.get('source')})")
    if side == "PE" and resistance and _float(resistance.get("distance"), 999) <= now_index_max:
        score += 1
        reasons.append(f"resistance {resistance.get('price')} ({resistance.get('source')})")

    # 2) Order-block bounce / reject in zone or nearby
    for b in blocks:
        dist = _float(b.get("distance"), 999)
        if dist > now_index_max * 1.5:
            continue
        move = str(b.get("expected_move") or b.get("move") or "").upper()
        oi_bias = str(b.get("oi_bias") or b.get("oi") or "").upper()
        if isinstance(b.get("oi"), dict):
            oi_bias = str((b.get("oi") or {}).get("bias") or "").upper()
        ob_type = str(b.get("ob_type") or "").lower()
        in_zone = bool(b.get("in_zone"))

        if side == "CE" and ob_type == "bullish" and move in ("BOUNCE", "DEFEND", ""):
            if in_zone or move == "BOUNCE":
                score += 2 if in_zone else 1
                reasons.append(f"bullish OB {move or 'near'} @ {round(_float(b.get('zone_low') or b.get('mid') or 0))}")
                break
            if "DEFEND_UP" in oi_bias or "LEAN_UP" in oi_bias:
                score += 1
                reasons.append("OB OI defend-up")
                break
        if side == "PE" and ob_type == "bearish" and move in ("REJECT", "DEFEND", ""):
            if in_zone or move == "REJECT":
                score += 2 if in_zone else 1
                reasons.append(f"bearish OB {move or 'near'} @ {round(_float(b.get('zone_high') or b.get('mid') or 0))}")
                break
            if "DEFEND_DOWN" in oi_bias or "LEAN_DOWN" in oi_bias:
                score += 1
                reasons.append("OB OI defend-down")
                break

    # 3) Chain-level OI / PCR / day bias
    pcr = market.get("pcr")
    day = market.get("day_change_pct")
    try:
        pcr_f = float(pcr) if pcr is not None else None
    except Exception:
        pcr_f = None
    try:
        day_f = float(day) if day is not None else None
    except Exception:
        day_f = None

    if side == "CE":
        if pcr_f is not None and pcr_f >= 1.05:
            score += 1
            reasons.append(f"PCR {pcr_f:.2f} (put-heavy)")
        if day_f is not None and day_f >= 0.15:
            score += 1
            reasons.append(f"day +{day_f:.2f}%")
        ce_short = market.get("ce_short_chg_pct")
        try:
            if ce_short is not None and float(ce_short) >= 4:
                score += 1
                reasons.append(f"CE expanding {float(ce_short):.1f}%")
        except Exception:
            pass
    else:
        if pcr_f is not None and pcr_f <= 0.95:
            score += 1
            reasons.append(f"PCR {pcr_f:.2f} (call-heavy)")
        if day_f is not None and day_f <= -0.15:
            score += 1
            reasons.append(f"day {day_f:.2f}%")
        pe_short = market.get("pe_short_chg_pct")
        try:
            if pe_short is not None and float(pe_short) >= 4:
                score += 1
                reasons.append(f"PE expanding {float(pe_short):.1f}%")
        except Exception:
            pass

    score = max(0, min(5, score))
    # Confirmed reversal / entry: need at least 2 of 5 (level/OB/OI/tape)
    confirmed = score >= 2
    strong = score >= 3
    return {
        "side": side,
        "score": score,
        "confirmed": confirmed,
        "strong": strong,
        "reasons": reasons,
        "summary": (", ".join(reasons[:3]) if reasons else "no reversal confluence"),
    }


def apply_eod_strike_dedupe(
    decision: Dict[str, Any],
    *,
    symbol: str,
    already_offered: bool,
) -> Dict[str, Any]:
    """
    If this strike was already suggested today, do not keep emitting BUY.
    Downgrade to WAIT with the same plan context (updates dynamically on levels,
    but avoids repeating the same strike continuously until EoD).
    """
    if not decision or not already_offered:
        return decision
    action = str(decision.get("action") or "").upper()
    if action not in ("BUY_CE", "BUY_PE", "PREPARE_CE", "PREPARE_PE"):
        return decision

    plan = decision.get("premium_plan") or {}
    strike = int(_float(plan.get("strike")))
    side = str(plan.get("side") or ("CE" if "CE" in action else "PE")).upper()
    out = dict(decision)
    out["action"] = "WAIT"
    out["action_label"] = f"WAIT · {strike} {side} DONE TODAY"
    out["confidence"] = "LOW"
    out["headline"] = f"{strike} {side} already suggested today — standing aside until EoD"
    prev_why = str(decision.get("why") or "")
    out["why"] = (
        f"EoD strike dedupe: {strike} {side} was already offered. "
        f"Will not re-suggest the same strike until next session. {prev_why}"
    ).strip()
    out["next"] = "Watch for a fresh strike that enters the Gann premium range, or wait for tomorrow."
    out["deduped"] = True
    out["dedupe_reason"] = "strike_already_offered_today"
    return out


def today_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")
