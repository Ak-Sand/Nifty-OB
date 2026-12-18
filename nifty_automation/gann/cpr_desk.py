"""CPR desk — relationships, Multi-CPR plan, ATR phase, ₹20 eligibility, playbooks.

15m plan + 5m entry. Bias = VWAP + 4-way OI + max pain (no EMA).
Pure helpers so tests can replay without live feeds.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

from gann.cpr_rule_engine import NARROW_WIDTH_PCT, WIDE_WIDTH_PCT, day_type_from_cpr

PREMIUM_NEED = float(os.environ.get("PREMIUM_TARGET_PTS", "20") or 20)
PRICING_MIN_NEED_PTS = float(os.environ.get("PRICING_MIN_NEED_PTS", "40") or 40)
SESSION_FUEL_FRAC = float(os.environ.get("CPR_SESSION_FUEL_FRAC", "0.55") or 0.55)
NARROW_DESK_PCT = float(os.environ.get("CPR_NARROW_WIDTH_PCT", str(NARROW_WIDTH_PCT)) or NARROW_WIDTH_PCT)
# Plan slide used ~0.07%; keep rule-engine 0.08 unless env overrides
ATR_CONTRACT = 0.95
ATR_EXPAND = 1.05


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return float(default)


# ── Five relationships ──────────────────────────────────────────────────────


def classify_cpr_relationship(
    current: Optional[Dict[str, Any]],
    prior: Optional[Dict[str, Any]],
) -> str:
    """Higher / Lower / Overlapping / Inside / Outside (today vs yesterday CPR)."""
    cur, prv = current or {}, prior or {}
    bc_c, tc_c = _num(cur.get("bc")), _num(cur.get("tc"))
    bc_p, tc_p = _num(prv.get("bc")), _num(prv.get("tc"))
    if min(bc_c, tc_c, bc_p, tc_p) <= 0 or tc_c < bc_c or tc_p < bc_p:
        return "OVERLAPPING"
    if bc_c > tc_p:
        return "HIGHER_VALUE"
    if tc_c < bc_p:
        return "LOWER_VALUE"
    if bc_c >= bc_p and tc_c <= tc_p:
        return "INSIDE_VALUE"
    if bc_c <= bc_p and tc_c >= tc_p:
        return "OUTSIDE_VALUE"
    return "OVERLAPPING"


def relationship_label(rel: str) -> str:
    return {
        "HIGHER_VALUE": "Higher value",
        "LOWER_VALUE": "Lower value",
        "OVERLAPPING": "Overlapping",
        "INSIDE_VALUE": "Inside value",
        "OUTSIDE_VALUE": "Outside value",
    }.get(str(rel or "").upper(), "Overlapping")


# ── Wilder ATR ───────────────────────────────────────────────────────────────


def true_ranges(bars: List[Dict[str, Any]]) -> List[float]:
    out: List[float] = []
    prev_c = 0.0
    for i, b in enumerate(bars or []):
        h, l, c = _num(b.get("high")), _num(b.get("low")), _num(b.get("close"))
        if h <= 0 or l <= 0:
            continue
        if i == 0 or prev_c <= 0:
            tr = h - l
        else:
            tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        out.append(tr)
        prev_c = c if c > 0 else prev_c
    return out


def wilder_atr(bars: List[Dict[str, Any]], period: int = 14) -> float:
    """Classic Wilder RMA ATR on completed bars."""
    trs = true_ranges(bars)
    p = max(1, int(period))
    if len(trs) < p:
        return round(sum(trs) / len(trs), 4) if trs else 0.0
    seed = sum(trs[:p]) / p
    atr = seed
    for tr in trs[p:]:
        atr = (atr * (p - 1) + tr) / p
    return round(atr, 4)


def atr_phase_ratio(atr_now: float, atr_prior: float) -> Tuple[float, str]:
    """Return (ratio, Contraction|Expansion|Stable)."""
    now, prior = _num(atr_now), _num(atr_prior)
    if now <= 0 or prior <= 0:
        return 1.0, "Stable"
    ratio = round(now / prior, 4)
    if ratio < ATR_CONTRACT:
        return ratio, "Contraction"
    if ratio > ATR_EXPAND:
        return ratio, "Expansion"
    return ratio, "Stable"


def daily_atr_phase(daily_bars: Optional[List[Dict[str, Any]]], period: int = 14) -> Dict[str, Any]:
    """Desk ATR Phase from completed daily OHLC (once per session)."""
    rows = [b for b in (daily_bars or []) if _num(b.get("high")) > 0 and _num(b.get("low")) > 0]
    empty = {"atr": 0.0, "atr_prior": 0.0, "ratio": 1.0, "phase": "Stable", "available": False}
    if len(rows) < period + 1:
        atr = wilder_atr(rows, period) if rows else 0.0
        return {**empty, "atr": atr, "available": atr > 0}
    atr_now = wilder_atr(rows, period)
    # Prior window: drop last bar so ratio compares “as of yesterday”
    atr_prior = wilder_atr(rows[:-1], period) if len(rows) > period else atr_now
    ratio, phase = atr_phase_ratio(atr_now, atr_prior)
    return {
        "atr": atr_now,
        "atr_prior": atr_prior,
        "ratio": ratio,
        "phase": phase,
        "available": atr_now > 0,
    }


def m15_atr_live(m15_bars: Optional[List[Dict[str, Any]]], period: int = 7) -> Dict[str, Any]:
    """Live 15m ATR(7) + recent ratio for eligibility blend."""
    rows = [b for b in (m15_bars or []) if _num(b.get("high")) > 0]
    empty = {"atr": 0.0, "ratio": 1.0, "phase": "Stable", "available": False}
    if len(rows) < period:
        atr = wilder_atr(rows, period) if rows else 0.0
        return {**empty, "atr": atr, "available": atr > 0}
    atr_now = wilder_atr(rows, period)
    atr_prior = wilder_atr(rows[:-period], period) if len(rows) >= period * 2 else atr_now
    ratio, phase = atr_phase_ratio(atr_now, atr_prior)
    return {"atr": atr_now, "ratio": ratio, "phase": phase, "available": atr_now > 0}


def m5_atr_climax(m5_bars: Optional[List[Dict[str, Any]]], period: int = 7) -> Dict[str, Any]:
    """5m ATR vs baseline — uptick / cool for Breakout & Rejection."""
    rows = [b for b in (m5_bars or []) if _num(b.get("high")) > 0]
    atr = wilder_atr(rows, period) if rows else 0.0
    if len(rows) < period + 2:
        return {"atr": atr, "baseline": atr, "ratio": 1.0, "uptick": False, "cool": False}
    base = wilder_atr(rows[:-(period // 2 or 1)], period) or atr
    ratio = round(atr / base, 4) if base > 0 else 1.0
    # Climax then cool: last bar range shrinking while ratio was high
    last = rows[-1]
    prev = rows[-2]
    last_rng = max(0.0, _num(last.get("high")) - _num(last.get("low")))
    prev_rng = max(0.0, _num(prev.get("high")) - _num(prev.get("low")))
    uptick = ratio >= 1.25
    cool = bool(ratio >= 1.35 and last_rng < prev_rng * 0.85)
    return {
        "atr": atr,
        "baseline": round(base, 4),
        "ratio": ratio,
        "uptick": uptick,
        "cool": cool,
    }


# ── Desk panel fields ────────────────────────────────────────────────────────


def _width_pct(cpr: Optional[Dict[str, Any]]) -> float:
    c = cpr or {}
    wp = _num(c.get("width_pct"))
    if wp > 0:
        return wp
    bc, tc = _num(c.get("bc")), _num(c.get("tc"))
    close = _num(c.get("source_close")) or _num(c.get("pivot"))
    if bc > 0 and tc > bc and close > 0:
        return round((tc - bc) / close * 100.0, 4)
    return 0.0


def _type_label(rel: str, slope: str) -> str:
    rel_u = str(rel or "").upper()
    slope_u = str(slope or "").upper()
    if rel_u == "HIGHER_VALUE" or slope_u == "ASCENDING":
        return "ASC / Higher"
    if rel_u == "LOWER_VALUE" or slope_u == "DESCENDING":
        return "DESC / Lower"
    if rel_u == "INSIDE_VALUE":
        return "OL Inside"
    if rel_u == "OUTSIDE_VALUE":
        return "OL Outside"
    return "OL Overlap"


def virgin_cpr(cpr: Optional[Dict[str, Any]], session_high: float, session_low: float) -> bool:
    """True if today's session has not yet traded through the CPR band."""
    bc, tc = _num((cpr or {}).get("bc")), _num((cpr or {}).get("tc"))
    if bc <= 0 or tc < bc:
        return False
    sh, sl = _num(session_high), _num(session_low)
    if sh <= 0 or sl <= 0:
        return True
    # Touched if high >= bc and low <= tc (any overlap with band interior)
    touched = sh >= bc and sl <= tc
    return not touched


def desk_read(
    *,
    width_class: str,
    atr_phase: str,
    relationship: str,
) -> str:
    w = str(width_class or "").upper()
    ph = str(atr_phase or "")
    rel = str(relationship or "").upper()
    if w == "NARROW" and ph == "Contraction":
        return "Compression"
    if w == "WIDE" and ph == "Expansion":
        return "Expansion day"
    if rel == "INSIDE_VALUE":
        return "Coiled spring"
    if rel == "OUTSIDE_VALUE":
        return "Range / Outside"
    if ph == "Contraction":
        return "Contracting"
    if ph == "Expansion":
        return "Expanding"
    return "Normal"


# ── Multi-CPR game plan ──────────────────────────────────────────────────────


def multi_cpr_game_plan(
    *,
    spot: float,
    daily_cpr: Optional[Dict[str, Any]],
    weekly_cpr: Optional[Dict[str, Any]],
    relationship: str = "",
) -> Dict[str, Any]:
    """2×2 Daily × Weekly location → Strong up / Relief / Pullback / Strong down."""
    spot_n = _num(spot)
    d = daily_cpr or {}
    w = weekly_cpr or {}
    d_tc, d_bc = _num(d.get("tc")), _num(d.get("bc"))
    w_tc, w_bc = _num(w.get("tc")), _num(w.get("bc"))
    rel = str(relationship or "").upper()

    def _vs(px: float, tc: float, bc: float) -> str:
        if px <= 0 or tc <= 0 or bc <= 0:
            return "UNKNOWN"
        if px > tc:
            return "ABOVE"
        if px < bc:
            return "BELOW"
        return "INSIDE"

    day_loc = _vs(spot_n, d_tc, d_bc)
    week_loc = _vs(spot_n, w_tc, w_bc) if w_tc > 0 else "UNKNOWN"

    if rel == "INSIDE_VALUE" and day_loc == "INSIDE":
        plan = "Inside chop"
        prefer = ""
        damp_chase = True
    elif day_loc == "ABOVE" and week_loc in ("ABOVE", "INSIDE", "UNKNOWN"):
        plan = "Strong uptrend"
        prefer = "CE"
        damp_chase = False
    elif day_loc == "ABOVE" and week_loc == "BELOW":
        plan = "Relief bounce"
        prefer = "CE"
        damp_chase = True
    elif day_loc == "BELOW" and week_loc in ("BELOW", "INSIDE", "UNKNOWN"):
        plan = "Strong downtrend"
        prefer = "PE"
        damp_chase = False
    elif day_loc == "BELOW" and week_loc == "ABOVE":
        plan = "Pullback in uptrend"
        prefer = "PE"
        damp_chase = True
    elif day_loc == "INSIDE":
        plan = "Inside chop"
        prefer = ""
        damp_chase = True
    else:
        plan = "Neutral"
        prefer = ""
        damp_chase = False

    if rel == "HIGHER_VALUE" and not prefer:
        prefer = "CE"
    if rel == "LOWER_VALUE" and not prefer:
        prefer = "PE"

    return {
        "game_plan": plan,
        "prefer_side": prefer,
        "damp_chase": damp_chase,
        "day_location": day_loc,
        "week_location": week_loc,
        "relationship": rel or "OVERLAPPING",
        "relationship_label": relationship_label(rel),
    }


# ── ₹20 eligibility ──────────────────────────────────────────────────────────


def evaluate_premium_eligibility(
    *,
    atr_day: float,
    atr_ratio_day: float,
    atr_15m: float,
    cpr_room: float,
    delta: float = 0.5,
    premium_need: float = PREMIUM_NEED,
    game_plan: str = "",
    atr_phase: str = "",
    width_class: str = "",
    relationship: str = "",
    minutes_since_open: float = 90.0,
    day_range: float = 0.0,
) -> Dict[str, Any]:
    """Fuel × CPR room → YES/NO/cap for ₹20 option buy."""
    d = max(0.35, abs(_num(delta, 0.5)) or 0.5)
    need = max(PRICING_MIN_NEED_PTS, _num(premium_need, PREMIUM_NEED) / d)
    fuel_day = _num(atr_day) * max(0.5, _num(atr_ratio_day, 1.0)) * SESSION_FUEL_FRAC
    fuel_15m = _num(atr_15m) * 6.0  # ~90m of 15m bars
    mins = max(0.0, _num(minutes_since_open))
    w15 = 0.0 if mins < 60 else min(0.55, (mins - 60) / 120.0)
    session_fuel = (1.0 - w15) * fuel_day + w15 * fuel_15m
    room = max(0.0, _num(cpr_room))

    plan = str(game_plan or "")
    phase = str(atr_phase or "")
    width = str(width_class or "").upper()
    rel = str(relationship or "").upper()

    exhausted = bool(_num(atr_day) > 0 and _num(day_range) >= 1.0 * _num(atr_day))
    target_cap = float(premium_need)
    reason = ""
    ok = (session_fuel >= need * 0.85) and (room >= need * 0.70)

    if width == "NARROW" and phase == "Contraction" and rel in ("INSIDE_VALUE", "OVERLAPPING"):
        ok = False
        reason = "coiled — wait break/expansion for ₹20"
        target_cap = 0.0
    elif plan == "Inside chop" and phase == "Contraction":
        ok = False
        reason = "Inside chop + Contraction — wait release"
        target_cap = 0.0
    elif plan == "Relief bounce":
        # Full 20–25 band or NO — never soft-cap to 15
        if session_fuel < need or room < need * 0.5:
            ok = False
            reason = "Relief — fuel/room short for ₹20–25"
            target_cap = 0.0
        else:
            ok = True
            target_cap = float(premium_need)
            reason = "Relief — full ₹20–25 if ≥40 index room"
    elif plan == "Pullback in uptrend":
        ok = False
        reason = "Pullback — no fresh CE chase until CPR reclaim"
        target_cap = 0.0
    elif exhausted and width != "WIDE":
        # Day ATR spent — no thin breakout; only full-band or NO
        ok = False
        target_cap = 0.0
        reason = "day range ≥ 1.0×ATR — wait bounce with 40+ room (no chase)"
    elif not ok:
        reason = (
            f"fuel short — {phase or 'ATR'} {atr_ratio_day:.2f}x · "
            f"need {need:.0f} idx for ₹{premium_need:.0f}"
            if session_fuel < need * 0.85
            else f"CPR room {room:.0f} < need {need:.0f}"
        )
    else:
        reason = f"eligible — fuel {session_fuel:.0f} / need {need:.0f} · room {room:.0f}"

    return {
        "ok": bool(ok),
        "premium_need": round(premium_need, 2),
        "need_index": round(need, 2),
        "session_fuel": round(session_fuel, 2),
        "cpr_room": round(room, 2),
        "atr_ratio": round(_num(atr_ratio_day), 4),
        "atr_phase": phase or "Stable",
        "game_plan": plan,
        "reason": reason,
        "target_premium_cap": round(target_cap, 2),
        "min_index_room": round(PRICING_MIN_NEED_PTS, 2),
        "premium_band": [round(premium_need, 2), round(min(25.0, premium_need + 5.0), 2)],
        "day_exhausted": exhausted,
        "fuel_day": round(fuel_day, 2),
        "fuel_15m": round(fuel_15m, 2),
    }


# ── Playbooks ────────────────────────────────────────────────────────────────


def pick_playbook(
    *,
    width_class: str,
    atr_phase: str,
    relationship: str,
    game_plan: str = "",
    day_exhausted: bool = False,
    m5_climax: Optional[Dict[str, Any]] = None,
    spot: float = 0.0,
    daily_cpr: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """One playbook: Magnet | Breakout | Rejection."""
    w = str(width_class or "").upper()
    ph = str(atr_phase or "")
    rel = str(relationship or "").upper()
    clim = m5_climax if isinstance(m5_climax, dict) else {}
    d = daily_cpr or {}
    spot_n = _num(spot)
    r1, s1 = _num(d.get("r1")), _num(d.get("s1"))
    r2, s2 = _num(d.get("r2")), _num(d.get("s2"))
    r3, s3 = _num(d.get("r3")), _num(d.get("s3"))
    tc, bc = _num(d.get("tc")), _num(d.get("bc"))
    near_edge = False
    edge_lab = ""
    tol = max(12.0, spot_n * 0.0008) if spot_n > 0 else 12.0
    # Include S2/R2/S3/R3 — ranging extension edges, not only R1/S1/TC/BC
    for lab, px in (
        ("R1", r1), ("S1", s1), ("R2", r2), ("S2", s2),
        ("R3", r3), ("S3", s3), ("TC", tc), ("BC", bc),
    ):
        if px > 0 and abs(spot_n - px) <= tol:
            near_edge = True
            edge_lab = lab
            break

    # Narrow + Contraction → Breakout (coiled release) — not Magnet inside
    if w == "NARROW" and ph == "Contraction" and not day_exhausted:
        return {
            "playbook": "Breakout",
            "plain": "Coiled — wait 15m close beyond TC/BC; contraction favors buying the release",
            "wait_why": "Waiting — 15m close beyond TC/BC",
            "edge_label": edge_lab,
        }

    # Wide + Expansion climax at edge → Rejection
    if w == "WIDE" and (ph == "Expansion" or clim.get("cool") or clim.get("uptick")) and near_edge:
        return {
            "playbook": "Rejection",
            "plain": f"Rejection setup at {edge_lab or 'edge'} — wait 5m cool",
            "wait_why": f"Waiting — rejection at {edge_lab or 'R1/S1'}",
            "edge_label": edge_lab,
        }

    if day_exhausted and near_edge:
        return {
            "playbook": "Rejection",
            "plain": "Day ATR spent — prefer rejection / hard TP, not breakout",
            "wait_why": f"Waiting — rejection at {edge_lab or 'edge'}",
            "edge_label": edge_lab,
        }

    # Default Magnet — UI appends concrete LABEL @ PRICE; confirm = VWAP (not FVG)
    return {
        "playbook": "Magnet",
        "plain": "Magnet — wait VWAP agree at CPR",
        "wait_why": "Waiting — VWAP agree at CPR",
        "edge_label": edge_lab,
    }


def breakout_trigger(
    *,
    m15_bars: Optional[List[Dict[str, Any]]],
    daily_cpr: Optional[Dict[str, Any]],
    prefer_side: str,
    m5_climax: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str, str]:
    """15m close beyond TC/BC + 5m ATR uptick → (ok, side, detail)."""
    rows = [b for b in (m15_bars or []) if _num(b.get("close")) > 0]
    if not rows:
        return False, "", "no 15m bars"
    close = _num(rows[-1].get("close"))
    tc, bc = _num((daily_cpr or {}).get("tc")), _num((daily_cpr or {}).get("bc"))
    clim = m5_climax if isinstance(m5_climax, dict) else {}
    energy = bool(clim.get("uptick") or _num(clim.get("ratio"), 1.0) >= 1.15)
    prefer = str(prefer_side or "").upper()
    if tc > 0 and close > tc and energy and prefer in ("", "CE"):
        return True, "CE", f"15m close {close:.0f} > TC {tc:.0f} + 5m ATR up"
    if bc > 0 and close < bc and energy and prefer in ("", "PE"):
        return True, "PE", f"15m close {close:.0f} < BC {bc:.0f} + 5m ATR up"
    if tc > 0 and close > tc and not energy:
        return False, "CE", "15m beyond TC — wait 5m ATR uptick"
    if bc > 0 and close < bc and not energy:
        return False, "PE", "15m beyond BC — wait 5m ATR uptick"
    return False, "", "waiting 15m close beyond TC/BC"


def rejection_trigger(
    *,
    spot: float,
    daily_cpr: Optional[Dict[str, Any]],
    m5_climax: Optional[Dict[str, Any]],
    prefer_side: str = "",
) -> Tuple[bool, str, str]:
    """Stall at R1/S1 + 5m cool → fade side."""
    clim = m5_climax if isinstance(m5_climax, dict) else {}
    if not clim.get("cool") and _num(clim.get("ratio"), 1.0) < 1.2:
        return False, "", "waiting 5m cool at edge"
    d = daily_cpr or {}
    spot_n = _num(spot)
    r1, s1 = _num(d.get("r1")), _num(d.get("s1"))
    tc, bc = _num(d.get("tc")), _num(d.get("bc"))
    tol = max(15.0, spot_n * 0.001) if spot_n > 0 else 15.0
    prefer = str(prefer_side or "").upper()
    if r1 > 0 and abs(spot_n - r1) <= tol and prefer in ("", "PE"):
        return True, "PE", f"rejection cool at R1 {r1:.0f}"
    if s1 > 0 and abs(spot_n - s1) <= tol and prefer in ("", "CE"):
        return True, "CE", f"rejection cool at S1 {s1:.0f}"
    if tc > 0 and abs(spot_n - tc) <= tol and prefer in ("", "PE"):
        return True, "PE", f"rejection cool at TC {tc:.0f}"
    if bc > 0 and abs(spot_n - bc) <= tol and prefer in ("", "CE"):
        return True, "CE", f"rejection cool at BC {bc:.0f}"
    return False, "", "near edge but no cool yet"


# ── Soft conviction: VWAP + OI action + max pain ─────────────────────────────


def classify_oi_action(*, price_change: float, oi_change: float) -> str:
    """Long Buildup / Short Buildup / Long Unwinding / Short Covering."""
    px, oi = _num(price_change), _num(oi_change)
    if oi > 0 and px > 0:
        return "Long Buildup"
    if oi > 0 and px < 0:
        return "Short Buildup"
    if oi < 0 and px < 0:
        return "Long Unwinding"
    if oi < 0 and px > 0:
        return "Short Covering"
    return "Neutral"


def soft_conviction(
    *,
    spot: float,
    vwap: float = 0.0,
    oi_action: str = "",
    max_pain: float = 0.0,
    prefer_side: str = "",
    ce_oi_change: float = 0.0,
    pe_oi_change: float = 0.0,
) -> Dict[str, Any]:
    """Raise/lower conviction on Multi-CPR prefer — never invent a new hard side."""
    spot_n, vwap_n = _num(spot), _num(vwap)
    prefer = str(prefer_side or "").upper()
    action = str(oi_action or "Neutral")
    mp = _num(max_pain)

    vwap_side = ""
    if vwap_n > 0 and spot_n > 0:
        if spot_n >= vwap_n:
            vwap_side = "CE"
        else:
            vwap_side = "PE"

    score = 0
    bits: List[str] = []
    if vwap_side and prefer and vwap_side == prefer:
        score += 1
        bits.append(f"VWAP agrees {prefer}")
    elif vwap_side and prefer and vwap_side != prefer:
        score -= 1
        bits.append(f"VWAP against ({vwap_side})")

    bullish_oi = action in ("Long Buildup", "Short Covering")
    bearish_oi = action in ("Short Buildup", "Long Unwinding")
    if prefer == "CE" and bullish_oi:
        score += 1
        bits.append(action)
    elif prefer == "PE" and bearish_oi:
        score += 1
        bits.append(action)
    elif prefer == "CE" and bearish_oi:
        score -= 1
        bits.append(action)
    elif prefer == "PE" and bullish_oi:
        score -= 1
        bits.append(action)

    # Put writing under / call writing over as soft support/resist
    if _num(pe_oi_change) > abs(_num(ce_oi_change)) and prefer == "CE":
        score += 1
        bits.append("PE OI build (support)")
    if _num(ce_oi_change) > abs(_num(pe_oi_change)) and prefer == "PE":
        score += 1
        bits.append("CE OI build (resist)")

    if mp > 0 and spot_n > 0:
        dist = spot_n - mp
        if prefer == "CE" and dist > max(80.0, spot_n * 0.004):
            score -= 1
            bits.append("far above max pain — damp CE chase")
        elif prefer == "PE" and dist < -max(80.0, spot_n * 0.004):
            score -= 1
            bits.append("far below max pain — damp PE chase")

    if score >= 1:
        level = "strong"
    elif score <= -1:
        level = "weak"
    else:
        level = "neutral"

    # Soft damp only when weak — never hard-kill alone
    damp = level == "weak"
    return {
        "vwap": round(vwap_n, 2) if vwap_n > 0 else None,
        "vwap_side": vwap_side or None,
        "oi_action": action,
        "max_pain": round(mp, 2) if mp > 0 else None,
        "conviction": level,
        "score": score,
        "damp": damp,
        "detail": " · ".join(bits) if bits else "neutral",
        "ce_oi_change": round(_num(ce_oi_change), 0),
        "pe_oi_change": round(_num(pe_oi_change), 0),
    }


# ── SL pad ───────────────────────────────────────────────────────────────────


def atr_sl_pad(atr_15m: float) -> float:
    return round(max(5.0, 0.5 * _num(atr_15m)), 2)


# ── Build full desk packet ───────────────────────────────────────────────────


def build_cpr_desk(
    *,
    spot: float,
    daily_cpr: Optional[Dict[str, Any]] = None,
    weekly_cpr: Optional[Dict[str, Any]] = None,
    prior_daily_cpr: Optional[Dict[str, Any]] = None,
    day_slope: str = "",
    week_slope: str = "",
    daily_bars: Optional[List[Dict[str, Any]]] = None,
    m15_bars: Optional[List[Dict[str, Any]]] = None,
    m5_bars: Optional[List[Dict[str, Any]]] = None,
    session_high: float = 0.0,
    session_low: float = 0.0,
    delta: float = 0.5,
    cpr_room: float = 0.0,
    minutes_since_open: float = 90.0,
    vwap: float = 0.0,
    max_pain: float = 0.0,
    oi_action: str = "",
    ce_oi_change: float = 0.0,
    pe_oi_change: float = 0.0,
    price_change: float = 0.0,
    atr_day_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Stamp-ready desk for cockpit left panel + lifecycle gates."""
    d_cpr = dict(daily_cpr or {})
    w_cpr = dict(weekly_cpr or {})
    prior = dict(prior_daily_cpr or {})

    rel = classify_cpr_relationship(d_cpr, prior) if prior else "OVERLAPPING"
    width_class = day_type_from_cpr(d_cpr)
    d_wp = _width_pct(d_cpr)
    w_wp = _width_pct(w_cpr)

    atr_day = atr_day_override if isinstance(atr_day_override, dict) else daily_atr_phase(daily_bars)
    atr_15 = m15_atr_live(m15_bars, period=7)
    atr_5 = m5_atr_climax(m5_bars, period=7)

    plan = multi_cpr_game_plan(
        spot=spot, daily_cpr=d_cpr, weekly_cpr=w_cpr, relationship=rel,
    )
    day_range = 0.0
    if _num(session_high) > 0 and _num(session_low) > 0:
        day_range = _num(session_high) - _num(session_low)

    elig = evaluate_premium_eligibility(
        atr_day=_num(atr_day.get("atr")),
        atr_ratio_day=_num(atr_day.get("ratio"), 1.0),
        atr_15m=_num(atr_15.get("atr")),
        cpr_room=cpr_room,
        delta=delta,
        game_plan=str(plan.get("game_plan") or ""),
        atr_phase=str(atr_day.get("phase") or ""),
        width_class=width_class,
        relationship=rel,
        minutes_since_open=minutes_since_open,
        day_range=day_range,
    )

    pb = pick_playbook(
        width_class=width_class,
        atr_phase=str(atr_day.get("phase") or ""),
        relationship=rel,
        game_plan=str(plan.get("game_plan") or ""),
        day_exhausted=bool(elig.get("day_exhausted")),
        m5_climax=atr_5,
        spot=spot,
        daily_cpr=d_cpr,
    )

    action = oi_action or classify_oi_action(
        price_change=price_change,
        oi_change=_num(pe_oi_change) + _num(ce_oi_change),
    )
    # Prefer signed underlying move for action when we have price_change
    if price_change and (ce_oi_change or pe_oi_change):
        # Net institutional: use larger leg's OI change with spot direction
        net_oi = _num(pe_oi_change) - _num(ce_oi_change)  # PE build bullish-ish for index
        action = classify_oi_action(price_change=price_change, oi_change=net_oi)

    conv = soft_conviction(
        spot=spot,
        vwap=vwap,
        oi_action=action,
        max_pain=max_pain,
        prefer_side=str(plan.get("prefer_side") or ""),
        ce_oi_change=ce_oi_change,
        pe_oi_change=pe_oi_change,
    )

    d_read = desk_read(
        width_class=width_class,
        atr_phase=str(atr_day.get("phase") or ""),
        relationship=rel,
    )
    w_read = desk_read(
        width_class=day_type_from_cpr(w_cpr) if w_cpr else "NORMAL",
        atr_phase="Stable",
        relationship="",
    )
    virgin = virgin_cpr(d_cpr, session_high, session_low)

    phase_str = str(atr_day.get("phase") or "Stable")
    ratio = _num(atr_day.get("ratio"), 1.0)
    atr_phase_label = f"{phase_str} {ratio:.2f}x" if atr_day.get("available") else "—"

    plain = pb.get("plain") or ""
    if elig.get("ok"):
        plain = f"{plain} · 20pt YES" if plain else "20pt buy YES"
    else:
        thin = str(elig.get("reason") or "vol thin for ₹20")
        plain = f"{plain} · {thin}" if plain else thin

    daily_panel = {
        "type": _type_label(rel, day_slope),
        "width_pct": round(d_wp, 4),
        "width_class": width_class,
        "atr_phase": atr_phase_label,
        "atr_ratio": ratio,
        "phase": phase_str,
        "virgin": virgin,
        "read": d_read,
        "tc": _num(d_cpr.get("tc")) or None,
        "bc": _num(d_cpr.get("bc")) or None,
        "pivot": _num(d_cpr.get("pivot")) or None,
    }
    weekly_panel = {
        "type": _type_label("", week_slope),
        "width_pct": round(w_wp, 4),
        "width_class": day_type_from_cpr(w_cpr) if w_cpr else "NORMAL",
        "atr_phase": "—",
        "virgin": False,
        "read": w_read if w_cpr else "—",
        "tc": _num(w_cpr.get("tc")) or None,
        "bc": _num(w_cpr.get("bc")) or None,
        "pivot": _num(w_cpr.get("pivot")) or None,
    }

    return {
        "available": bool(d_cpr.get("tc") or d_cpr.get("bc")),
        "relationship": rel,
        "relationship_label": relationship_label(rel),
        "game_plan": plan.get("game_plan"),
        "prefer_side": plan.get("prefer_side") or "",
        "damp_chase": bool(plan.get("damp_chase")),
        "day_location": plan.get("day_location"),
        "week_location": plan.get("week_location"),
        "daily": daily_panel,
        "weekly": weekly_panel,
        "plain_words": plain,
        "premium_eligibility": elig,
        "playbook": pb.get("playbook"),
        "playbook_plain": pb.get("plain"),
        "wait_why": pb.get("wait_why"),
        "conviction": conv,
        "atr_day": atr_day,
        "atr_15m": atr_15,
        "atr_5m": atr_5,
        "sl_pad_index": atr_sl_pad(_num(atr_15.get("atr"))),
        "width_class": width_class,
    }
