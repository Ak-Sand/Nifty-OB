"""Structured trade setup intelligence: checklist, grade, phase, index/premium context."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from gann.cpr import classify_price


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value or default)
    except (TypeError, ValueError):
        return default


def _grade_from_score(score: int, max_score: int) -> str:
    if max_score <= 0:
        return "D"
    ratio = score / max_score
    if ratio >= 1.0:
        return "A"
    if ratio >= 0.8:
        return "B"
    if ratio >= 0.6:
        return "C"
    return "D"


def _phase_from_action(action: str, lifecycle: str = "") -> str:
    act = str(action or "").upper()
    life = str(lifecycle or "").upper()
    if life == "EXIT":
        return "EXIT"
    if life == "HOLD":
        return "HOLD"
    if life in ("NO_TRADE", "DATA_STALE", "SIT_OUT") or act == "WAIT":
        return "SIT_OUT"
    if act.startswith("BUY_") or life == "ENTER":
        return "ENTER"
    if act.startswith("PREPARE_") or life == "PREPARE":
        return "WAITING"
    return "SIT_OUT"


def _nearest_gann(gann_levels: List[Dict[str, Any]], spot: float, limit: int = 5) -> List[Dict[str, Any]]:
    rows = []
    for row in gann_levels or []:
        px = _num(row.get("price"))
        if px <= 0:
            continue
        direction = str(row.get("direction") or row.get("source") or "")
        role = "resistance" if "res" in direction.lower() else "support"
        rows.append(
            {
                "price": round(px, 2),
                "label": str(row.get("source") or row.get("angle") or direction),
                "role": role,
                "distance": round(abs(spot - px), 1),
            }
        )
    rows.sort(key=lambda r: r["distance"])
    return rows[:limit]


def _ob_context(blocks: List[Dict[str, Any]], spot: float) -> Dict[str, Any]:
    in_zone = [b for b in (blocks or []) if b.get("in_zone")]
    if in_zone:
        b = in_zone[0]
        mid = (_num(b.get("zone_low")) + _num(b.get("zone_high"))) / 2.0
        return {
            "label": f"{'Bull' if b.get('ob_type') == 'bullish' else 'Bear'} OB",
            "in_zone": True,
            "price": round(mid, 0),
            "fresh": bool(b.get("fresh")),
        }
    if not blocks:
        return {"label": "No OB", "in_zone": False}
    nearest = min(blocks, key=lambda b: _num(b.get("distance"), 99999))
    mid = (_num(nearest.get("zone_low")) + _num(nearest.get("zone_high"))) / 2.0
    return {
        "label": f"{'Bull' if nearest.get('ob_type') == 'bullish' else 'Bear'} OB",
        "in_zone": False,
        "price": round(mid, 0),
        "fresh": bool(nearest.get("fresh")),
    }


def _oi_context(market: Dict[str, Any]) -> Dict[str, Any]:
    pcr = market.get("pcr")
    ce_oi = _num(market.get("total_ce_oi"))
    pe_oi = _num(market.get("total_pe_oi"))
    label = "BALANCED"
    if pe_oi > 0 and ce_oi > 0:
        ratio = pe_oi / ce_oi if ce_oi else 0
        if ratio >= 1.15:
            label = "PE_HEAVY"
        elif ratio <= 0.87:
            label = "CE_HEAVY"
    return {
        "label": label,
        "pcr": round(_num(pcr), 2) if pcr is not None else None,
        "ce_pct": market.get("ce_short_chg_pct") or market.get("ce_premium_chg_pct"),
        "pe_pct": market.get("pe_short_chg_pct") or market.get("pe_premium_chg_pct"),
    }


def build_setup_intelligence(
    *,
    decision: Dict[str, Any],
    day_context: Dict[str, Any],
    trade_map: Dict[str, Any],
    premium_map: Dict[str, Any],
    spot: float,
    index_cpr: Dict[str, Any],
    market: Dict[str, Any],
    blocks: List[Dict[str, Any]],
    gann_levels: List[Dict[str, Any]],
    breakeven: Dict[str, Any],
    tape: Optional[Dict[str, Any]] = None,
    setup_conditions: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build structured setup payload for Trade Setup panel."""
    day_ctx = dict(day_context or {})
    tm = dict(trade_map or {})
    pmap = dict(premium_map or {})
    cond = dict(setup_conditions or decision.get("setup_conditions") or {})
    action = str(decision.get("action") or "WAIT").upper()
    trade_style = str(day_ctx.get("trade_style") or "NO_TRADE")
    day_type = str(day_ctx.get("day_type") or "")
    side = str(tm.get("side") or cond.get("side") or "")
    if not side:
        if "PE" in action:
            side = "PE"
        elif "CE" in action:
            side = "CE"

    center = _num(pmap.get("center") or (tm.get("entry_zone") or {}).get("price"))
    ltp = _num(pmap.get("ltp") or (tm.get("premium_gann") or {}).get("ltp"))
    tol = _num(pmap.get("center_tolerance"), 3.0)
    targets = pmap.get("targets") or (tm.get("premium_gann") or {}).get("levels") or []
    t1_px = _num((targets[0] or {}).get("price")) if targets else _num((tm.get("targets") or {}).get("t1", {}).get("price"))
    t2_px = _num((targets[1] or {}).get("price")) if len(targets) > 1 else _num((tm.get("targets") or {}).get("t2", {}).get("price"))
    stop_px = _num(pmap.get("stop") or (tm.get("invalidation") or {}).get("premium_below"))
    realistic = (tm.get("targets") or {}).get("realistic_today")

    index_levels = tm.get("index_levels") or {}
    ema5 = _num(index_levels.get("ema5") or cond.get("ema5"))
    ema12 = _num(index_levels.get("ema12") or cond.get("ema12"))
    ema20 = _num(index_levels.get("ema20") or cond.get("ema20"))
    be_up = _num(index_levels.get("be_plus") or breakeven.get("upper_breakeven"))
    be_dn = _num(index_levels.get("be_minus") or breakeven.get("lower_breakeven"))

    cpr_ctx = classify_price(spot, index_cpr or {})
    premium_cpr = pmap.get("cpr") or {}

    plan = decision.get("premium_plan") or {}
    ticket = {
        "strike": plan.get("strike"),
        "side": plan.get("side") or side,
        "entry": plan.get("entry") or ltp,
        "t1": plan.get("t1") or t1_px,
        "t2": plan.get("t2") or t2_px,
        "sl": plan.get("sl") or stop_px,
        "hold_minutes": "15–30",
    }

    phase = _phase_from_action(action)
    setup_type = trade_style if trade_style != "NO_TRADE" else "NO_TRADE"
    if decision.get("mode") == "be_exhaustion" or "BE exhaustion" in str(decision.get("headline") or ""):
        setup_type = "BE_EXHAUSTION"

    checklist: List[Dict[str, Any]] = []

    if trade_style == "NO_TRADE":
        checklist = [
            {
                "id": "active_range",
                "label": "Active range / trend day",
                "met": False,
                "weight": 1,
                "detail": day_ctx.get("premium_activity") or "flat",
            },
            {
                "id": "premium_move",
                "label": "Premium movement",
                "met": day_ctx.get("range_mode") == "ACTIVE",
                "weight": 1,
                "detail": str(day_ctx.get("premium_activity") or ""),
            },
        ]
        waiting_for = str(decision.get("headline") or "Sit out — no edge today")
        enter_when = "Wait for trend day or active range with premium lead"
    elif trade_style == "EMA_PULLBACK":
        trend_down = day_type == "TREND_DOWN"
        trend_label = "Trend down day" if trend_down else "Trend up day"
        rejected = bool(cond.get("ema_rejected"))
        at_zone = bool(cond.get("ema_at_zone"))
        at_center = bool(cond.get("premium_at_center") or pmap.get("at_center"))
        tape_ok = bool(cond.get("tape_ok"))
        cpr_ok = bool(cond.get("cpr_ok"))
        ema_label = str(cond.get("ema_label") or "EMA12")
        ema_px = _num(cond.get("ema_px") or ema12)

        checklist = [
            {
                "id": "day_trend",
                "label": trend_label,
                "met": day_type.startswith("TREND"),
                "weight": 1,
                "detail": day_type.replace("_", " "),
            },
            {
                "id": "ema_reject",
                "label": f"{ema_label} rejection" if rejected else f"Pullback to {ema_label}",
                "met": rejected,
                "weight": 2,
                "detail": f"{ema_px:.0f}" if ema_px > 0 else "",
            },
            {
                "id": "premium_center",
                "label": f"{side} at Gann center",
                "met": at_center,
                "weight": 2,
                "detail": f"{side} {ltp:.0f} vs center {center:.0f}" if center > 0 else "",
            },
            {
                "id": "tape_lead",
                "label": f"{side} tape lead",
                "met": tape_ok,
                "weight": 1,
                "detail": f"CE {tape.get('ce_fast_pct') if tape else '--'}% / PE {tape.get('pe_fast_pct') if tape else '--'}%",
            },
            {
                "id": "premium_cpr",
                "label": "Premium CPR aligned",
                "met": cpr_ok,
                "weight": 1,
                "detail": str(premium_cpr.get("position") or premium_cpr.get("bias") or ""),
            },
        ]

        if action.startswith("BUY_"):
            waiting_for = str(decision.get("headline") or f"ENTER {side} at Gann center {center:.0f}")
            enter_when = "All critical checks met — enter now"
            phase = "ENTER"
        elif rejected and not at_center:
            waiting_for = f"{side} to tag Gann center {center:.0f}"
            enter_when = f"Premium within ±{tol:.0f} of center after {ema_label} rejection"
        elif at_zone and not rejected:
            waiting_for = f"Rejection off {ema_label} at {ema_px:.0f}"
            enter_when = f"Then {side} at center {center:.0f}"
        else:
            waiting_for = f"Pullback to EMA5/12, then {side} at center {center:.0f}"
            enter_when = f"Index rejection + premium at center ±{tol:.0f}"
    elif trade_style == "LEVEL_SCALP":
        checklist = [
            {
                "id": "active_range",
                "label": "Active range day",
                "met": day_ctx.get("range_mode") == "ACTIVE",
                "weight": 1,
                "detail": str(day_ctx.get("premium_activity") or ""),
            },
            {
                "id": "level_trigger",
                "label": "Gann/CPR level trigger",
                "met": action.startswith("BUY_"),
                "weight": 2,
                "detail": str((decision.get("support") or decision.get("resistance") or {}).get("source") or ""),
            },
            {
                "id": "premium_center",
                "label": f"{side} near entry zone",
                "met": bool(pmap.get("at_center")),
                "weight": 2,
                "detail": f"LTP {ltp:.0f}",
            },
            {
                "id": "ob_align",
                "label": "Order block aligned",
                "met": bool(_ob_context(blocks, spot).get("in_zone")),
                "weight": 1,
                "detail": _ob_context(blocks, spot).get("label") or "",
            },
            {
                "id": "oi_lean",
                "label": "OI lean confirms",
                "met": _oi_context(market).get("label") in ("PE_HEAVY", "CE_HEAVY", "BALANCED"),
                "weight": 1,
                "detail": _oi_context(market).get("label") or "",
            },
        ]
        waiting_for = str(decision.get("next") or decision.get("headline") or "Level scalp setup")
        enter_when = str(decision.get("why") or "Price at Gann/CPR trigger with premium confirm")
        if action.startswith("BUY_"):
            phase = "ENTER"
    else:
        checklist = []
        waiting_for = str(decision.get("headline") or "Waiting for setup")
        enter_when = str(decision.get("next") or "")

    grade_max = sum(int(c.get("weight") or 1) for c in checklist) or 5
    grade_score = sum(int(c.get("weight") or 1) for c in checklist if c.get("met"))
    grade = _grade_from_score(grade_score, grade_max)
    if phase == "ENTER" and grade != "A":
        grade = "A"
        grade_score = grade_max

    return {
        "setup_type": setup_type,
        "side": side,
        "phase": phase,
        "grade": grade,
        "grade_score": grade_score,
        "grade_max": grade_max,
        "waiting_for": waiting_for,
        "enter_when": enter_when,
        "headline": str(decision.get("headline") or waiting_for),
        "checklist": checklist,
        "index_context": {
            "spot": round(spot, 2),
            "ema5": ema5,
            "ema12": ema12,
            "ema20": ema20,
            "cpr": {
                "bc": index_cpr.get("bc"),
                "pivot": index_cpr.get("pivot"),
                "tc": index_cpr.get("tc"),
                "lane": cpr_ctx.get("position") if cpr_ctx.get("available") else "unknown",
            },
            "be_plus": be_up,
            "be_minus": be_dn,
            "nearest_gann": _nearest_gann(gann_levels, spot),
            "ob": _ob_context(blocks, spot),
            "oi": _oi_context(market),
        },
        "premium_context": {
            "ltp": ltp,
            "center": center,
            "t1": t1_px,
            "t2": t2_px,
            "stop": stop_px,
            "realistic_today": realistic,
            "tolerance": tol,
        },
        "ticket": ticket,
    }


def build_chart_overlays(
    *,
    emas: Dict[str, float],
    index_cpr: Dict[str, Any],
    gann_levels: List[Dict[str, Any]],
    breakeven: Dict[str, Any],
    blocks: List[Dict[str, Any]],
    spot: float,
) -> Dict[str, Any]:
    """Bundle index chart overlay data for MMM UI."""
    cpr_keys = ("bc", "pivot", "tc", "s1", "r1")
    cpr = {k: index_cpr.get(k) for k in cpr_keys if _num(index_cpr.get(k)) > 0}
    in_zone = [b for b in (blocks or []) if b.get("in_zone")][:2]
    return {
        "emas": {k: v for k, v in (emas or {}).items() if _num(v) > 0},
        "cpr": cpr,
        "gann_nearest": _nearest_gann(gann_levels, spot, limit=5),
        "breakeven": {
            "upper": _num(breakeven.get("upper_breakeven")),
            "lower": _num(breakeven.get("lower_breakeven")),
        },
        "focus_ob": in_zone,
    }
