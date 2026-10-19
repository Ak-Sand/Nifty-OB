"""Trend-day EMA pullback signals cross-verified with premium Gann center/CPR."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from gann.order_block import _scalp_payload, _scalp_premium_plan


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value or default)
    except (TypeError, ValueError):
        return default


def _today_candles(candles: List[Dict[str, Any]], n: int = 8) -> List[Dict[str, Any]]:
    return list(candles or [])[-n:]


def _ema_rejection(
    candles: List[Dict[str, Any]],
    ema5: float,
    ema12: float,
    trend_down: bool,
) -> Tuple[bool, bool, str]:
    """Return (at_ema_zone, rejected, which_ema)."""
    rows = _today_candles(candles, 4)
    if not rows or ema5 <= 0:
        return False, False, ""
    last = rows[-1]
    hi = _num(last.get("high"))
    lo = _num(last.get("low"))
    close = _num(last.get("close"))
    tol = max(8.0, ema5 * 0.0001)

    for label, ema in (("EMA12", ema12), ("EMA5", ema5)):
        if ema <= 0:
            continue
        at_zone = abs(close - ema) <= 20 or (lo <= ema + tol <= hi)
        if not at_zone:
            continue
        if trend_down:
            rejected = hi >= ema - tol and close < ema
        else:
            rejected = lo <= ema + tol and close > ema
        if rejected:
            return True, True, label
        if at_zone:
            return True, False, label
    return False, False, ""


def _near_be(spot: float, be_up: float, be_dn: float, trend_down: bool) -> Tuple[bool, float, str]:
    tol = max(15.0, spot * 0.0002)
    if trend_down and be_dn > 0 and abs(spot - be_dn) <= tol:
        return True, be_dn, "BE-"
    if not trend_down and be_up > 0 and abs(spot - be_up) <= tol:
        return True, be_up, "BE+"
    return False, 0.0, ""


def _confluence_checks(
    *,
    index_ok: bool,
    premium_at_center: bool,
    premium_not_extended: bool,
    tape_ok: bool,
    cpr_ok: bool,
) -> Dict[str, Any]:
    checks = []
    if index_ok:
        checks.append("index_ema_rejection")
    if premium_at_center:
        checks.append("premium_at_center")
    if premium_not_extended:
        checks.append("premium_not_at_t1")
    if tape_ok:
        checks.append("premium_tape_lead")
    if cpr_ok:
        checks.append("premium_cpr_aligned")
    return {"score": len(checks), "checks": checks}


def assess_be_reversal(
    *,
    spot: float,
    day_type: str,
    be_up: float,
    be_dn: float,
    tape: Dict[str, Any],
    market: Dict[str, Any],
    opposite_map: Dict[str, Any],
    ce_contract: Dict[str, Any],
    pe_contract: Dict[str, Any],
    symbol: str,
    scalp_label: str,
    t1: float,
    t2: float,
) -> Optional[Dict[str, Any]]:
    """BE exhaustion — watch opposite side near BE+/BE-."""
    trend_down = day_type == "TREND_DOWN"
    at_be, be_px, be_label = _near_be(spot, be_up, be_dn, trend_down)
    if not at_be:
        return None

    ce_fast = _num(tape.get("ce_fast_pct"))
    pe_fast = _num(tape.get("pe_fast_pct"))
    if trend_down:
        if ce_fast < 1.0:
            return None
        side = "CE"
        plan_src = ce_contract
        bias = "UP"
        headline = f"BE exhaustion — watch CE reversal at {be_label} {be_px:.0f}"
        why = f"Trend down reached {be_label}; CE premium waking (+{ce_fast:.1f}% tape)"
    else:
        if pe_fast < 1.0:
            return None
        side = "PE"
        plan_src = pe_contract
        bias = "DOWN"
        headline = f"BE exhaustion — watch PE reversal at {be_label} {be_px:.0f}"
        why = f"Trend up reached {be_label}; PE premium waking (+{pe_fast:.1f}% tape)"

    entry = _num(plan_src.get("ltp"))
    plan = _scalp_premium_plan(
        side,
        entry,
        t1,
        t2,
        strike=_num(plan_src.get("strike")),
        spot=spot,
        gann_center=_num(plan_src.get("gann_center")),
        gann_high=_num(plan_src.get("gann_high")),
        gann_stop=_num(plan_src.get("gann_stop")),
    )
    resistance = {"price": round(be_px, 0), "distance": 0, "source": be_label}
    return _scalp_payload(
        action=f"PREPARE_{side}",
        label=f"WATCH {side} BE REVERSAL",
        bias=bias,
        confidence="MED",
        headline=headline,
        why=why,
        next=f"Enter {side} if premium accepts Gann center with CPR confirm",
        avoid="Do not fade BE level without premium confirmation",
        support={"price": round(be_px, 0), "distance": 0, "source": be_label},
        resistance=resistance,
        plan=plan,
        t1=t1,
        t2=t2,
        symbol=symbol,
        scalp_label=scalp_label,
    )


def build_trend_decision(
    *,
    day_context: Dict[str, Any],
    spot: float,
    ema5: float,
    ema12: float,
    ema20: float,
    candles: List[Dict[str, Any]],
    premium_map: Dict[str, Any],
    tape: Dict[str, Any],
    market: Dict[str, Any],
    be_up: float,
    be_dn: float,
    ce_contract: Dict[str, Any],
    pe_contract: Dict[str, Any],
    symbol: str,
    scalp_label: str,
    t1: float,
    t2: float,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build trend-day decision and confluence metadata."""
    day_type = str(day_context.get("day_type") or "")
    trend_down = day_type == "TREND_DOWN"
    side = "PE" if trend_down else "CE"
    plan_src = pe_contract if trend_down else ce_contract
    bias = "DOWN" if trend_down else "UP"

    at_zone, rejected, ema_label = _ema_rejection(candles, ema5, ema12, trend_down)
    center = _num(premium_map.get("center"))
    ltp = _num(premium_map.get("ltp"))
    at_center = bool(premium_map.get("at_center"))
    at_t1 = bool(premium_map.get("at_t1"))
    targets = premium_map.get("targets") or []
    t1_px = _num(targets[0].get("price")) if targets else 0.0

    ce_fast = _num(tape.get("ce_fast_pct"))
    pe_fast = _num(tape.get("pe_fast_pct"))
    tape_ok = (pe_fast >= 1.0 and ce_fast <= 1.5) if trend_down else (ce_fast >= 1.0 and pe_fast <= 1.5)
    cpr = premium_map.get("cpr") or {}
    cpr_ok = cpr.get("available") and (
        (trend_down and cpr.get("bias") in ("BEARISH", "RANGE"))
        or (not trend_down and cpr.get("bias") in ("BULLISH", "RANGE"))
    )

    conf = _confluence_checks(
        index_ok=rejected,
        premium_at_center=at_center,
        premium_not_extended=not at_t1,
        tape_ok=tape_ok,
        cpr_ok=bool(cpr_ok),
    )

    entry = _num(plan_src.get("ltp"))
    plan = _scalp_premium_plan(
        side,
        entry,
        t1,
        t2,
        strike=_num(plan_src.get("strike")),
        spot=spot,
        gann_center=_num(plan_src.get("gann_center")) or center,
        gann_high=_num(plan_src.get("gann_high")) or t1_px,
        gann_stop=_num(plan_src.get("gann_stop")) or _num(premium_map.get("stop")),
    )

    ema_px = ema12 if ema_label == "EMA12" else ema5 if ema_label == "EMA5" else ema12
    resistance = {"price": round(ema_px, 0), "distance": round(abs(spot - ema_px), 0), "source": ema_label or "EMA"}
    support = None
    if ema20 > 0 and trend_down:
        support = {"price": round(ema20, 0), "distance": round(abs(spot - ema20), 0), "source": "EMA20"}

    setup_conditions = {
        "side": side,
        "ema5": ema5,
        "ema12": ema12,
        "ema20": ema20,
        "ema_at_zone": at_zone,
        "ema_rejected": rejected,
        "ema_label": ema_label,
        "ema_px": ema_px,
        "premium_at_center": at_center,
        "premium_at_t1": at_t1,
        "tape_ok": tape_ok,
        "cpr_ok": bool(cpr_ok),
        "center": center,
        "ltp": ltp,
    }

    def _attach_conditions(dec: Dict[str, Any]) -> Dict[str, Any]:
        dec["setup_conditions"] = dict(setup_conditions)
        return dec

    if at_t1 and not at_center:
        decision = _scalp_payload(
            action=f"PREPARE_{side}",
            label=f"WATCH {side}",
            bias=bias,
            confidence="LOW",
            headline=f"{side} at Gann T1 {t1_px:.0f} — do not chase; wait for center pullback",
            why=f"Premium extended to T1; index {ema_label} context",
            next=f"Wait for premium back to center {center:.0f}",
            avoid="Chasing extended premium on trend day",
            support={"price": round(center, 0), "distance": round(abs(ltp - center), 1), "source": "Gann center"},
            resistance={"price": round(t1_px, 0), "distance": 0, "source": "Gann T1"},
            plan=plan,
            t1=t1,
            t2=t2,
            symbol=symbol,
            scalp_label=scalp_label,
        )
        return _attach_conditions(decision), conf

    if rejected and at_center and conf["score"] >= 3:
        if not tape_ok:
            decision = _scalp_payload(
                action=f"PREPARE_{side}",
                label=f"WATCH {side}",
                bias=bias,
                confidence="LOW",
                headline=f"Index rejected {ema_label} — sit out, opposite premium is leading",
                why=f"Tape does not confirm {side} (CE {ce_fast:.1f}% / PE {pe_fast:.1f}%)",
                next=f"Need {side} tape lead before buying at center {center:.0f}",
                avoid="Do not fade expanding opposite premium on a so-called trend day",
                support=support or {"price": round(center, 0), "distance": 0, "source": "Gann center"},
                resistance=resistance,
                plan=plan,
                t1=t1,
                t2=t2,
                symbol=symbol,
                scalp_label=scalp_label,
            )
            return _attach_conditions(decision), conf
        action = f"BUY_{side}"
        headline = (
            f"Trend day — {side} at Gann center {center:.0f} after {ema_label} rejection at {ema_px:.0f}"
        )
        if t1_px > 0:
            headline += f"; T1 {t1_px:.0f}"
        decision = _scalp_payload(
            action=action,
            label=f"BUY {plan.get('label') or side}",
            bias=bias,
            confidence="HIGH" if conf["score"] >= 4 else "MED",
            headline=headline,
            why=f"{ema_label} rejection + premium at center. Confluence {conf['score']}/5",
            next=f"Target Gann T1 {t1_px:.0f}" if t1_px else "Trail toward Gann targets",
            avoid=f"Invalid below Gann stop {premium_map.get('stop')} or index reclaims {ema12:.0f}",
            support=support or {"price": round(center, 0), "distance": 0, "source": "Gann center"},
            resistance=resistance,
            plan=plan,
            t1=t1,
            t2=t2,
            symbol=symbol,
            scalp_label=scalp_label,
        )
        return _attach_conditions(decision), conf

    if at_zone and not rejected:
        decision = _scalp_payload(
            action=f"PREPARE_{side}",
            label=f"WATCH {side}",
            bias=bias,
            confidence="MED",
            headline=f"Pullback to {ema_label} {ema_px:.0f} — wait for rejection, then {side} at center {center:.0f}",
            why=f"Trend day {day_type.replace('_', ' ').lower()}; premium {'at' if at_center else 'approaching'} center",
            next=f"Need bearish rejection off {ema_label}" if trend_down else f"Need hold above {ema_label}",
            avoid="Do not enter before rejection candle",
            support=support,
            resistance=resistance,
            plan=plan,
            t1=t1,
            t2=t2,
            symbol=symbol,
            scalp_label=scalp_label,
        )
        return _attach_conditions(decision), conf

    if rejected and not at_center:
        decision = _scalp_payload(
            action=f"PREPARE_{side}",
            label=f"WATCH {side}",
            bias=bias,
            confidence="LOW",
            headline=f"Index rejected {ema_label} — wait for {side} to tag Gann center {center:.0f}",
            why=f"Index timing OK; premium at {ltp:.0f}, center {center:.0f}",
            next=f"Enter when premium within ±{premium_map.get('center_tolerance')} of center",
            avoid="Early entry before premium reaches center",
            support={"price": round(center, 0), "distance": round(abs(ltp - center), 1), "source": "Gann center"},
            resistance=resistance,
            plan=plan,
            t1=t1,
            t2=t2,
            symbol=symbol,
            scalp_label=scalp_label,
        )
        return _attach_conditions(decision), conf

    trend_word = "down" if trend_down else "up"
    decision = _scalp_payload(
        action=f"PREPARE_{side}",
        label=f"WATCH {side}",
        bias=bias,
        confidence="LOW",
        headline=f"Trend {trend_word} day — wait for pullback to EMA5/12",
        why=f"Spot {spot:.0f} vs EMA5 {ema5:.0f} / EMA12 {ema12:.0f}",
        next=f"Watch {side} at Gann center {center:.0f} on EMA rejection",
        avoid="Mid-trend chase without EMA tag",
        support=support,
        resistance=resistance,
        plan=plan,
        t1=t1,
        t2=t2,
        symbol=symbol,
        scalp_label=scalp_label,
    )
    return _attach_conditions(decision), conf
