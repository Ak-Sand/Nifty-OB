"""Explainable trade lifecycle layered around the existing Gann scalp decision.

The existing order-block engine remains the candidate generator.  This module
owns freshness, CPR/tape/session context, side invalidation and the advisory
NO_TRADE/PREPARE/ENTER/HOLD/EXIT lifecycle.  It never places or exits orders.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, time as clock_time, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from gann.cpr import classify_price


IST = timezone(timedelta(hours=5, minutes=30))
_ACTIONABLE = {"BUY_CE", "BUY_PE"}
_PREPARE = {"PREPARE_CE", "PREPARE_PE"}


def _num(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def market_session(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Fixed Indian-market sessions agreed for this intelligence layer."""
    now = now or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    current = now.astimezone(IST).time()
    if current < clock_time(9, 15) or current > clock_time(15, 30):
        return {"name": "CLOSED", "entry_allowed": False, "reason": "Market is closed"}
    if current < clock_time(10, 30):
        mins = (now.hour * 60 + now.minute) - (9 * 60 + 15)
        return {
            "name": "OPENING",
            "entry_allowed": mins >= 5,
            "reason": "Opening discovery" if mins >= 5 else "First five minutes: false-break filter",
        }
    if current < clock_time(13, 30):
        return {"name": "MIDDAY", "entry_allowed": True, "reason": "Midday level-to-level session"}
    mins_to_close = (15 * 60 + 30) - (now.hour * 60 + now.minute)
    return {
        "name": "CLOSING",
        "entry_allowed": mins_to_close > 10,
        "reason": "Closing continuation/unwind" if mins_to_close > 10 else "No fresh entries in final 10 minutes",
    }


def premium_tape(history: Iterable[Dict[str, Any]], now_epoch: Optional[int] = None) -> Dict[str, Any]:
    """Fast and confirmation CE/PE momentum from server-owned 3-second history."""
    rows = [row for row in (history or []) if _num(row.get("ce")) > 0 and _num(row.get("pe")) > 0]
    if not rows:
        return {"available": False, "reason": "No premium history"}
    rows.sort(key=lambda row: int(row.get("time") or 0))
    last = rows[-1]
    now_epoch = int(now_epoch or datetime.now(IST).timestamp())

    def at_or_before(seconds: int) -> Dict[str, Any]:
        cutoff = now_epoch - seconds
        eligible = [row for row in rows if int(row.get("time") or 0) <= cutoff]
        return eligible[-1] if eligible else rows[0]

    def change(key: str, base: Dict[str, Any]) -> Optional[float]:
        current, previous = _num(last.get(key)), _num(base.get(key))
        if current <= 0 or previous <= 0:
            return None
        return round((current - previous) / previous * 100.0, 2)

    fast_base, slow_base = at_or_before(30), at_or_before(180)
    ce_fast, pe_fast = change("ce", fast_base), change("pe", fast_base)
    ce_slow, pe_slow = change("ce", slow_base), change("pe", slow_base)
    age = max(0, now_epoch - int(last.get("time") or 0))
    return {
        "available": len(rows) >= 3,
        "samples": len(rows),
        "latest_epoch": int(last.get("time") or 0),
        "age_seconds": age,
        "ce_ltp": round(_num(last.get("ce")), 2),
        "pe_ltp": round(_num(last.get("pe")), 2),
        "ce_fast_pct": ce_fast,
        "pe_fast_pct": pe_fast,
        "ce_slow_pct": ce_slow,
        "pe_slow_pct": pe_slow,
        "fast_relative": round((ce_fast or 0.0) - (pe_fast or 0.0), 2),
        "slow_relative": round((ce_slow or 0.0) - (pe_slow or 0.0), 2),
    }


DWELL_SECONDS = 180.0  # 3 minutes — long enough to ignore twitch, short enough to follow tape
DWELL_POLLS = 3
TAPE_VETO_REL = 3.0
SL_COOLDOWN_MINUTES = 45
TAPE_CLEAR_REL = 1.0
TAPE_STREAK = 3
SLOW_CONFIRM_REL = 2.0
AT_INVALIDATION_MAX = 3.0
CHOP_RANGE_MAX = 12.0
OB_FAR_MAX = 15.0
NARROW_CPR_MAX = 12.0
BUY_BUFFER = 5.0


@dataclass
class IntelligenceState:
    trade_date: str
    lifecycle: str = "NO_TRADE"
    side: str = ""
    prepare_side: str = ""
    prepare_count: int = 0
    last_spots: List[float] = field(default_factory=list)
    tape_veto: bool = False
    contra_streak: int = 0
    clear_streak: int = 0
    published: str = ""
    published_at: Optional[datetime] = None
    published_polls: int = 0
    published_side: str = ""
    published_action: str = ""
    published_label: str = ""


_STATE: Dict[str, IntelligenceState] = {}


def reset_state(symbol: Optional[str] = None) -> None:
    """Test/operator helper; live state also resets automatically each IST day."""
    if symbol:
        _STATE.pop(str(symbol).upper(), None)
    else:
        _STATE.clear()


def _state_for(symbol: str, trade_date: str) -> IntelligenceState:
    symbol = symbol.upper()
    state = _STATE.get(symbol)
    if state is None or state.trade_date != trade_date:
        state = IntelligenceState(trade_date=trade_date)
        _STATE[symbol] = state
    return state


def _candidate_side(action: str) -> str:
    action = str(action or "").upper()
    if "CE" in action:
        return "CE"
    if "PE" in action:
        return "PE"
    return ""


def _freshness_status(freshness: Dict[str, Any], tape: Dict[str, Any]) -> Dict[str, Any]:
    failures = []
    index_age = freshness.get("index_age_seconds")
    ce_age, pe_age = freshness.get("ce_age_seconds"), freshness.get("pe_age_seconds")
    if index_age is None or _num(index_age) > 8:
        failures.append("index tick stale")
    if not tape.get("available"):
        failures.append("premium tape warming up")
    elif _num(tape.get("age_seconds")) > 10:
        failures.append("premium tape stale")
    # Selected Gann-range strike may differ from the ATM history contract.  Its
    # stale flag is evidence, but ATM CE+PE tape is the hard entry gate.
    contract_quotes_fresh = (
        ce_age is not None and pe_age is not None
        and _num(ce_age) <= 8 and _num(pe_age) <= 8
    )
    return {
        "fresh": not failures,
        "failures": failures,
        "selected_contract_quotes_fresh": contract_quotes_fresh,
    }


def _reversal_evidence(
    *,
    spot: float,
    spots: List[float],
    be: Dict[str, Any],
    index_cpr: Dict[str, Any],
    tape: Dict[str, Any],
) -> Dict[str, Any]:
    """Symmetric BE/CPR reclaim/rejection evidence for PE↔CE invalidation."""
    lower_be, upper_be = _num(be.get("lower_breakeven")), _num(be.get("upper_breakeven"))
    bc, tc = _num(index_cpr.get("bc")), _num(index_cpr.get("tc"))
    tolerance = max(4.0, spot * 0.0002)
    recent = spots[-8:] or [spot]
    hold = spots[-3:] if len(spots) >= 3 else []

    bull_triggers = [px for px in (lower_be, bc) if px > 0]
    bear_triggers = [px for px in (upper_be, tc) if px > 0]
    bull_touched = [level for level in bull_triggers if min(recent) <= level + tolerance]
    bear_touched = [level for level in bear_triggers if max(recent) >= level - tolerance]
    bull_held = [
        level for level in bull_touched
        if len(hold) == 3 and all(px >= level + (tolerance * 0.25) for px in hold)
    ]
    bear_held = [
        level for level in bear_touched
        if len(hold) == 3 and all(px <= level - (tolerance * 0.25) for px in hold)
    ]
    bull_level = max(bull_held or bull_touched or [0.0])
    bear_level = min(bear_held or bear_touched or [0.0])
    bull_touch, bull_hold = bool(bull_touched), bool(bull_held)
    bear_touch, bear_hold = bool(bear_touched), bool(bear_held)

    ce_fast, pe_fast = tape.get("ce_fast_pct"), tape.get("pe_fast_pct")
    ce_slow, pe_slow = tape.get("ce_slow_pct"), tape.get("pe_slow_pct")
    bull_tape = ce_fast is not None and pe_fast is not None and ce_fast >= 1.0 and pe_fast <= 0.5 and (ce_fast - pe_fast) >= 2.0
    bear_tape = pe_fast is not None and ce_fast is not None and pe_fast >= 1.0 and ce_fast <= 0.5 and (pe_fast - ce_fast) >= 2.0
    bull_confirm = bull_tape and (ce_slow is None or pe_slow is None or ce_slow > pe_slow)
    bear_confirm = bear_tape and (pe_slow is None or ce_slow is None or pe_slow > ce_slow)

    return {
        "bullish": bool(bull_touch and bull_hold and bull_tape),
        "bullish_confirmed": bool(bull_touch and bull_hold and bull_confirm),
        "bearish": bool(bear_touch and bear_hold and bear_tape),
        "bearish_confirmed": bool(bear_touch and bear_hold and bear_confirm),
        "bull_level": round(bull_level, 2) if bull_level else None,
        "bear_level": round(bear_level, 2) if bear_level else None,
        "bull_touch": bull_touch,
        "bull_hold": bull_hold,
        "bear_touch": bear_touch,
        "bear_hold": bear_hold,
        "bull_tape": bull_tape,
        "bear_tape": bear_tape,
    }


def _plan_for_side(
    side: str,
    contracts: Dict[str, Any],
    adaptive: Dict[str, Any],
    spot: float,
    premium_cpr: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    contract = dict((contracts or {}).get(side) or {})
    entry = _num(contract.get("ltp"))
    strike = _num(contract.get("strike"))
    if entry <= 0 or strike <= 0:
        return None
    t1_pts = _num(adaptive.get("premium_t1")) or 20.0
    t2_pts = _num(adaptive.get("premium_t2")) or 50.0
    gann_high = _num(contract.get("gann_high"))
    gann_stop = _num(contract.get("gann_stop"))
    plan = {
        "side": side,
        "strike": strike,
        "label": f"{int(strike)} {side}",
        "entry": round(entry, 2),
        "t1": round(entry + t1_pts, 2),
        "t2": round(max(entry + t2_pts, gann_high), 2),
        "sl": round(gann_stop if 0 < gann_stop < entry else entry * 0.88, 2),
        "spot": round(spot, 2),
        "expiry": contract.get("expiry") or "",
    }
    cpr_side = dict((premium_cpr or {}).get(side.lower()) or {})
    cpr_context = classify_price(entry, cpr_side)
    if cpr_context.get("available"):
        plan["premium_cpr"] = cpr_context
        cpr_target = _num(cpr_context.get("next_price"))
        if cpr_target > entry:
            plan["cpr_target"] = round(cpr_target, 2)
            # First reachable CPR level is an advisory target; never reduce T2.
            plan["t1"] = round(min(plan["t1"], cpr_target), 2)
    return plan


def _confidence(base: str, score: int, ml: Dict[str, Any]) -> int:
    value = {"LOW": 48, "MED": 62, "HIGH": 74}.get(str(base or "").upper(), 50)
    value += min(12, max(-12, score * 3))
    if ml.get("available") and ml.get("agrees"):
        value += min(5, int(_num(ml.get("confidence")) / 20))
    elif ml.get("available") and ml.get("contradicts"):
        value -= 4
    return max(5, min(90, value))


def _update_tape_veto(state: IntelligenceState, side: str, tape: Dict[str, Any]) -> bool:
    """Latch opposite-tape veto only after a sustained lead; ignore one-print spikes."""
    if side not in ("CE", "PE") or not tape.get("available"):
        return False
    relative = _num(tape.get("fast_relative"))
    opposing = relative if side == "PE" else -relative
    if opposing >= TAPE_VETO_REL:
        state.contra_streak += 1
        state.clear_streak = 0
        if state.contra_streak >= TAPE_STREAK:
            state.tape_veto = True
    elif opposing <= TAPE_CLEAR_REL:
        state.clear_streak += 1
        state.contra_streak = 0
        if state.clear_streak >= TAPE_STREAK:
            state.tape_veto = False
    return bool(state.tape_veto)


def _slow_tape_agrees(side: str, tape: Dict[str, Any]) -> bool:
    slow = tape.get("slow_relative")
    if slow is None:
        return False
    if side == "PE":
        return _num(slow) <= -SLOW_CONFIRM_REL
    if side == "CE":
        return _num(slow) >= SLOW_CONFIRM_REL
    return False


def _lifecycle_from_gann_action(action: str) -> str:
    action = str(action or "WAIT").upper()
    if action in _ACTIONABLE:
        return "ENTER"
    if action in _PREPARE:
        return "PREPARE"
    return "NO_TRADE"


def _mss_expected_bias(side: str) -> str:
    if side == "CE":
        return "BULLISH"
    if side == "PE":
        return "BEARISH"
    return "NEUTRAL"


def _mss_side_aligned(side: str, bias: str) -> bool:
    bias = str(bias or "NEUTRAL").upper()
    if not side or bias == "NEUTRAL":
        return True
    return bias == _mss_expected_bias(side)


def _apply_mss_gate(
    *,
    lifecycle: str,
    side: str,
    market: Dict[str, Any],
    result: Dict[str, Any],
    state: IntelligenceState,
    contradictions: List[str],
    evidence: List[str],
    gates: List[Dict[str, Any]],
) -> str:
    """Use 15m MSS bias to gate/downgrade fresh entries when structure conflicts."""
    if side not in ("CE", "PE") or lifecycle not in ("ENTER", "PREPARE"):
        return lifecycle

    htf = dict(((market or {}).get("mss") or {}).get("15m") or {})
    bias = str(htf.get("bias") or "NEUTRAL").upper()
    aligned = _mss_side_aligned(side, bias)
    gates.append(
        {
            "name": "mss_15m",
            "passed": aligned,
            "detail": f"15m MSS {bias}" if bias != "NEUTRAL" else "15m MSS neutral",
        }
    )

    last_choch = dict(htf.get("last_choch") or {})
    choch_type = str(last_choch.get("type") or "")
    if choch_type == "CHOCH_UP" and side == "CE":
        evidence.append("15m CHoCH up — bullish structure shift")
    elif choch_type == "CHOCH_DOWN" and side == "PE":
        evidence.append("15m CHoCH down — bearish structure shift")

    last_bos = dict(htf.get("last_bos") or {})
    bos_type = str(last_bos.get("type") or "")
    if aligned and bos_type == "BOS_UP" and side == "CE":
        evidence.append("15m BOS up supports CE")
    elif aligned and bos_type == "BOS_DOWN" and side == "PE":
        evidence.append("15m BOS down supports PE")

    if aligned or bias == "NEUTRAL":
        return lifecycle

    contradictions.append(f"15m MSS {bias} conflicts with {side}")
    if lifecycle == "ENTER":
        lifecycle = "PREPARE"
        state.lifecycle = "PREPARE"
        result["action"] = f"PREPARE_{side}"
        result["action_label"] = f"WATCH {side}"
        result["headline"] = f"Do not enter yet — 15m structure is {bias}"
    else:
        lifecycle = "NO_TRADE"
        state.lifecycle = "NO_TRADE"
        result["action"] = "WAIT"
        result["action_label"] = "SIT OUT"
        result["headline"] = f"Sit out — 15m MSS {bias} vs {side} watch"
    return lifecycle


def _tape_crushes_side(side: str, tape: Dict[str, Any], market: Dict[str, Any]) -> bool:
    """True when the option side is being destroyed, not pulled back."""
    if side not in ("CE", "PE") or not tape.get("available"):
        return False
    ce_f = _num(tape.get("ce_fast_pct"))
    pe_f = _num(tape.get("pe_fast_pct"))
    ce_s = _num((market or {}).get("ce_premium_chg_pct"))
    pe_s = _num((market or {}).get("pe_premium_chg_pct"))
    if side == "PE":
        if ce_f >= 3.0 and pe_f <= -5.0:
            return True
        if pe_s <= -12.0 and ce_s >= 0:
            return True
    if side == "CE":
        if pe_f >= 3.0 and ce_f <= -5.0:
            return True
        if ce_s <= -12.0 and pe_s >= 0:
            return True
    return False


def _apply_tape_gate(
    *,
    lifecycle: str,
    side: str,
    tape: Dict[str, Any],
    market: Dict[str, Any],
    result: Dict[str, Any],
    state: IntelligenceState,
    contradictions: List[str],
    gates: List[Dict[str, Any]],
) -> str:
    """Sit out when live tape is paying the opposite premium. Never flip into it."""
    if side not in ("CE", "PE") or lifecycle not in ("ENTER", "PREPARE"):
        return lifecycle

    crushed = _tape_crushes_side(side, tape, market)
    vetoed = _update_tape_veto(state, side, tape)
    blocked = crushed or vetoed
    other = "CE" if side == "PE" else "PE"
    gates.append({
        "name": "premium_tape",
        "passed": not blocked,
        "detail": (
            f"{other} expanding — {side} idea dead"
            if blocked else "tape not opposing"
        ),
    })
    if not blocked:
        return lifecycle

    contradictions.append(f"{other} premium leading vs {side} candidate")
    lifecycle = "NO_TRADE"
    state.lifecycle = "NO_TRADE"
    result["action"] = "WAIT"
    result["action_label"] = "SIT OUT"
    result["headline"] = f"Sit out — {other} tape expanding, do not buy {side}"
    result["confidence"] = "LOW"
    return lifecycle


def _apply_sl_cooldown(
    *,
    lifecycle: str,
    side: str,
    result: Dict[str, Any],
    symbol: str,
    state: IntelligenceState,
    gates: List[Dict[str, Any]],
) -> str:
    """Do not re-offer a strike that just stopped out."""
    if lifecycle not in ("ENTER", "PREPARE") or side not in ("CE", "PE"):
        return lifecycle
    plan = result.get("premium_plan") or {}
    strike = _num(plan.get("strike"))
    if strike <= 0:
        return lifecycle
    try:
        from gann.scalp_journal import recently_stopped_out

        hit = recently_stopped_out(symbol, side, strike, minutes=int(SL_COOLDOWN_MINUTES))
    except Exception:
        hit = False
    gates.append({
        "name": "sl_cooldown",
        "passed": not hit,
        "detail": f"{int(strike)} {side} stopped out — {SL_COOLDOWN_MINUTES}m cooldown" if hit else "clear",
    })
    if not hit:
        return lifecycle
    lifecycle = "NO_TRADE"
    state.lifecycle = "NO_TRADE"
    result["action"] = "WAIT"
    result["action_label"] = "SIT OUT"
    result["headline"] = (
        f"Sit out — {int(strike)} {side} already stopped out, wait {SL_COOLDOWN_MINUTES}m"
    )
    result["confidence"] = "LOW"
    return lifecycle


def _gann_hard_flip(state: IntelligenceState, desired: str, side: str) -> bool:
    """Allow an immediate lifecycle change when Gann structure actually changes."""
    if not state.published:
        return True
    if desired in ("DATA_STALE", "HOLD", "EXIT", "INVALIDATED"):
        return True
    if desired != state.published:
        if side and state.published_side and side != state.published_side:
            return True
        if {state.published, desired} == {"ENTER", "NO_TRADE"}:
            return True
        if {state.published, desired} == {"ENTER", "PREPARE"}:
            return True
    return False


def _stabilize(
    state: IntelligenceState,
    desired: str,
    now: datetime,
    *,
    hard: bool = False,
    side: str = "",
    action: str = "",
    label: str = "",
) -> str:
    """Keep ENTER/PREPARE/NO_TRADE stable for a hold-length window."""
    if hard or not state.published:
        state.published = desired
        state.published_at = now
        state.published_polls = 1
        state.published_side = side
        state.published_action = action
        state.published_label = label
        return desired
    if desired == state.published and (not side or side == state.published_side):
        state.published_polls += 1
        return desired
    elapsed = (now - state.published_at).total_seconds() if state.published_at else 999.0
    same_clock = elapsed < 0.05
    ready = elapsed >= DWELL_SECONDS or (same_clock and state.published_polls >= DWELL_POLLS)
    sticky = state.published in ("ENTER", "PREPARE", "NO_TRADE") and desired in (
        "ENTER", "PREPARE", "NO_TRADE",
    )
    if sticky and not ready and not _gann_hard_flip(state, desired, side):
        state.published_polls += 1
        return state.published
    state.published = desired
    state.published_at = now
    state.published_polls = 1
    state.published_side = side
    state.published_action = action
    state.published_label = label
    return desired


def _cpr_lane(cpr_context: Dict[str, Any]) -> str:
    position = str(cpr_context.get("position") or "")
    if position == "BELOW_BC":
        return "below"
    if position == "ABOVE_TC":
        return "above"
    if position == "INSIDE_CPR":
        return "inside"
    return "unknown"


def _oi_lean(market: Dict[str, Any]) -> str:
    pcr = market.get("pcr")
    try:
        pcr = float(pcr) if pcr is not None else None
    except (TypeError, ValueError):
        pcr = None
    if pcr is None:
        return "MIXED"
    if pcr >= 1.05:
        return "PE"
    if pcr <= 0.95:
        return "CE"
    return "MIXED"


def _ob_hint(blocks: List[Dict[str, Any]], spot: float) -> Dict[str, Any]:
    rows = list(blocks or [])
    if not rows:
        return {"available": False, "label": "—", "detail": "No OB"}
    in_zone = [b for b in rows if b.get("in_zone")]
    focus = sorted(in_zone or rows, key=lambda b: float(b.get("distance") or 999))[:1]
    row = focus[0]
    mid = round((float(row.get("zone_low") or 0) + float(row.get("zone_high") or 0)) / 2.0, 0)
    kind = "Demand" if row.get("ob_type") == "bullish" else "Supply"
    move = str((row.get("expected_move") or {}).get("code") or "WATCH")
    return {
        "available": True,
        "label": f"{kind} {mid:.0f}",
        "detail": f"{kind} OB @ {mid:.0f} ({move})",
        "in_zone": bool(row.get("in_zone")),
        "distance": round(float(row.get("distance") or 0), 1),
    }


def _vol_chop_flag(tape: Dict[str, Any], market: Dict[str, Any]) -> str:
    regime = str(market.get("vol_regime") or market.get("vol_label") or "").upper()
    if regime in ("EXTREME", "HIGH"):
        return "EXTREME"
    ce = abs(_num(tape.get("ce_fast_pct")))
    pe = abs(_num(tape.get("pe_fast_pct")))
    if ce >= 2.0 and pe >= 2.0:
        return "CHOP"
    if regime in ("ELEVATED",):
        return "ELEVATED"
    if regime in ("LOW",):
        return "QUIET"
    return "NORMAL"


def _primary_why(result: Dict[str, Any]) -> str:
    why = str(result.get("why") or "").strip()
    if not why:
        return ""
    for sep in ("; ", ". ", ";"):
        if sep in why:
            return why.split(sep, 1)[0].strip()
    return why


def _invalidation_line(side: str, level: Optional[float]) -> str:
    if not level:
        return ""
    px = float(level)
    if side == "PE":
        return f"Invalid if spot reclaims above {px:.0f} and holds."
    if side == "CE":
        return f"Invalid if spot breaks below {px:.0f} and holds."
    return f"Invalid if spot breaks {px:.0f} and holds."


def _range_width(result: Dict[str, Any]) -> float:
    support = (result.get("support") or {}).get("price")
    resistance = (result.get("resistance") or {}).get("price")
    if support is None or resistance is None:
        return 999.0
    return abs(float(resistance) - float(support))


def _level_dist_for_side(result: Dict[str, Any], side: str) -> float:
    if side == "PE":
        return float((result.get("resistance") or {}).get("distance") or 999)
    if side == "CE":
        return float((result.get("support") or {}).get("distance") or 999)
    return 999.0


def _assess_entry_quality(
    *,
    lifecycle: str,
    side: str,
    result: Dict[str, Any],
    spot: float,
    cpr_context: Dict[str, Any],
    tape: Dict[str, Any],
    market: Dict[str, Any],
    blocks: List[Dict[str, Any]],
    invalidation: Optional[float],
) -> tuple:
    """Return (quality, reason, should_downgrade_enter)."""
    concerns: List[str] = []
    vol = _vol_chop_flag(tape, market)
    width = _range_width(result)
    level_dist = _level_dist_for_side(result, side)
    ob = _ob_hint(blocks, spot)

    if vol in ("CHOP", "EXTREME"):
        concerns.append(f"vol {vol}")
    if vol == "CHOP" and width <= CHOP_RANGE_MAX:
        concerns.append(f"inside {width:.0f}-pt chop range")
    if cpr_context.get("position") == "INSIDE_CPR" and width <= NARROW_CPR_MAX:
        concerns.append("index inside narrow CPR")
    if side == "PE" and invalidation and spot >= float(invalidation) - AT_INVALIDATION_MAX:
        concerns.append(f"spot within {AT_INVALIDATION_MAX:.0f} pts of reclaim level")
    if side == "CE" and invalidation and spot <= float(invalidation) + AT_INVALIDATION_MAX:
        concerns.append(f"spot within {AT_INVALIDATION_MAX:.0f} pts of break level")
    if not ob.get("in_zone") and level_dist > OB_FAR_MAX:
        concerns.append(f"level {level_dist:.0f} pts away, OB not in zone")
    if level_dist <= AT_INVALIDATION_MAX:
        lvl_src = "resistance" if side == "PE" else "support"
        concerns.append(f"at {lvl_src} — wait for confirmation")

    should_downgrade = lifecycle == "ENTER" and bool(concerns)
    reason = "; ".join(concerns)

    if should_downgrade or (lifecycle == "PREPARE" and concerns):
        quality = "WEAK"
    elif lifecycle == "ENTER" and not concerns and (ob.get("in_zone") or level_dist >= BUY_BUFFER):
        quality = "STRONG"
    elif lifecycle == "ENTER":
        quality = "OK"
    else:
        quality = "OK" if lifecycle == "PREPARE" else "WEAK"

    if lifecycle == "ENTER" and not concerns:
        reason = "location and context support entry"
    elif not reason:
        reason = "setup qualified"

    return quality, reason, should_downgrade


def _gann_brief(result: Dict[str, Any], invalidation: Optional[float], side: str = "") -> List[str]:
    why = _primary_why(result) or str(result.get("why") or "").strip()
    plan = str(result.get("next") or "").strip()
    avoid = str(result.get("avoid") or "").strip()
    inv = _invalidation_line(side, invalidation)
    if inv:
        if avoid and inv.lower() not in avoid.lower():
            avoid = f"{avoid} {inv}".strip()
        elif not avoid:
            avoid = inv
    brief = [why, plan, avoid]
    return [line for line in brief if line]


def _confluence_maps(
    result: Dict[str, Any],
    cpr_context: Dict[str, Any],
    side: str,
    blocks: List[Dict[str, Any]],
) -> Dict[str, bool]:
    support_src = str((result.get("support") or {}).get("source") or "")
    resist_src = str((result.get("resistance") or {}).get("source") or "")
    src = f"{support_src} {resist_src}".upper()
    aligned_cpr = (
        (side == "CE" and cpr_context.get("bias") == "BULLISH")
        or (side == "PE" and cpr_context.get("bias") == "BEARISH")
    )
    has_ob = bool([b for b in (blocks or []) if b.get("in_zone")]) or "OB" in src
    return {
        "be": "BE" in src,
        "gann": "GANN" in src,
        "ob": has_ob,
        "cpr": bool(aligned_cpr),
        "vwap": "VWAP" in src,
    }


def _advisor_payload(
    *,
    lifecycle: str,
    side: str,
    result: Dict[str, Any],
    confidence_pct: int,
    tape: Dict[str, Any],
    cpr_context: Dict[str, Any],
    confluence_maps: Dict[str, bool],
    plan: Optional[Dict[str, Any]],
    invalidation: Optional[float],
    session: Optional[Dict[str, Any]] = None,
    market: Optional[Dict[str, Any]] = None,
    blocks: Optional[List[Dict[str, Any]]] = None,
    spot: float = 0.0,
    quality: str = "OK",
    quality_reason: str = "",
    day_context: Optional[Dict[str, Any]] = None,
    trade_map: Optional[Dict[str, Any]] = None,
    setup: Optional[Dict[str, Any]] = None,
    open_position: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    state = {
        "DATA_STALE": "STALE",
        "NO_TRADE": "SIT_OUT",
        "INVALIDATED": "SIT_OUT",
        "PREPARE": "WATCH",
        "ENTER": "BUY",
        "HOLD": "HOLD",
        "EXIT": "EXIT",
    }.get(lifecycle, "SIT_OUT")
    gann_label = str(result.get("action_label") or "").strip()
    if lifecycle == "PREPARE" and side:
        label = f"WATCH {side}"
    elif lifecycle == "ENTER":
        label = gann_label or f"BUY {side}".strip()
    elif lifecycle == "NO_TRADE":
        label = "SIT OUT"
    elif lifecycle == "DATA_STALE":
        label = "STALE"
    elif lifecycle in ("HOLD", "EXIT"):
        label = gann_label or f"{lifecycle} {side}".strip()
    else:
        label = gann_label or "SIT OUT"
    rel = _num(tape.get("slow_relative") or tape.get("fast_relative"))
    brief = _gann_brief(result, invalidation, side)
    primary_why = _primary_why(result) or (brief[0] if brief else "")
    display_headline = str(result.get("headline") or "").strip()
    if quality == "WEAK" and state == "WATCH" and display_headline and not display_headline.lower().startswith("do not enter"):
        display_headline = f"Do not enter yet — {display_headline}"
    ticket = None
    if plan and state in ("WATCH", "BUY", "HOLD", "EXIT"):
        ticket = {
            "strike": plan.get("strike"),
            "side": plan.get("side") or side,
            "entry": plan.get("entry"),
            "t1": plan.get("t1"),
            "t2": plan.get("t2"),
            "sl": plan.get("sl"),
            "invalidation": invalidation,
            "hold_minutes": "15–30",
        }
    ob = _ob_hint(blocks or [], spot)
    pos_summary = None
    if open_position:
        pos_summary = {
            "id": open_position.get("id"),
            "symbol": str(open_position.get("symbol") or "").upper(),
            "option_type": str(open_position.get("option_type") or "").upper(),
            "strike": open_position.get("strike"),
            "trade_mode": str(open_position.get("trade_mode") or "paper").lower(),
        }
    return {
        "state": state,
        "label": label,
        "side": side,
        "headline": display_headline,
        "brief": brief,
        "primary_why": primary_why,
        "quality": quality,
        "quality_reason": quality_reason,
        "confidence_pct": int(confidence_pct),
        "premium_score": int(max(-100, min(100, round(rel * 10)))),
        "cpr_lane": _cpr_lane(cpr_context),
        "session": (session or {}).get("name"),
        "confluence": confluence_maps,
        "ticket": ticket,
        "open_position": pos_summary,
        "reference": {
            "ob": ob,
            "oi": _oi_lean(market or {}),
            "pcr": market.get("pcr") if market else None,
            "vol": _vol_chop_flag(tape or {}, market or {}),
            "ce_pct": tape.get("ce_fast_pct"),
            "pe_pct": tape.get("pe_fast_pct"),
            "mss_5m": ((market or {}).get("mss") or {}).get("5m"),
            "mss_15m": ((market or {}).get("mss") or {}).get("15m"),
        },
        "day_context": day_context or {},
        "trade_map": trade_map or {},
        "setup": setup or {},
    }


def evaluate_trade_intelligence(
    *,
    symbol: str,
    decision: Dict[str, Any],
    spot: float,
    market: Dict[str, Any],
    breakeven: Dict[str, Any],
    blocks: List[Dict[str, Any]],
    tape: Dict[str, Any],
    freshness: Dict[str, Any],
    index_cpr: Dict[str, Any],
    premium_cpr: Dict[str, Any],
    adaptive: Dict[str, Any],
    contracts: Dict[str, Any],
    open_position: Optional[Dict[str, Any]] = None,
    ml_vote: Optional[Dict[str, Any]] = None,
    risk_guard: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Return an enriched copy of the candidate; no order side effects."""
    now = now or datetime.now(IST)
    date = now.astimezone(IST).strftime("%Y-%m-%d")
    symbol = symbol.upper()
    state = _state_for(symbol, date)
    spot = _num(spot)
    if spot > 0:
        state.last_spots.append(spot)
        state.last_spots = state.last_spots[-20:]

    result = deepcopy(decision or {})
    action = str(result.get("action") or "WAIT").upper()
    candidate_side = _candidate_side(action)
    session = market_session(now)
    cpr_context = classify_price(spot, index_cpr)
    quality = _freshness_status(freshness, tape)
    reversal = _reversal_evidence(
        spot=spot, spots=state.last_spots, be=breakeven or {},
        index_cpr=index_cpr or {}, tape=tape or {},
    )
    evidence: List[str] = []
    contradictions: List[str] = []
    gates: List[Dict[str, Any]] = []

    if cpr_context.get("available"):
        evidence.append(f"Index CPR {cpr_context['position']}")
    if tape.get("available"):
        evidence.append(
            f"CE {tape.get('ce_fast_pct')}% / PE {tape.get('pe_fast_pct')}% (30s)"
        )

    if cpr_context.get("available"):
        evidence.append(f"Index CPR {cpr_context['position']}")
    if tape.get("available"):
        evidence.append(
            f"CE {tape.get('ce_fast_pct')}% / PE {tape.get('pe_fast_pct')}% (30s)"
        )

    gates.append({"name": "data_fresh", "passed": quality["fresh"], "detail": ", ".join(quality["failures"]) or "fresh"})
    gates.append({"name": "session_entry", "passed": session["entry_allowed"], "detail": session["reason"]})
    gates.append({"name": "gann_signal", "passed": action in (_ACTIONABLE | _PREPARE), "detail": action})
    gates.append({"name": "risk_budget", "passed": True, "detail": "kill switch disabled"})

    position_side = str((open_position or {}).get("option_type") or "").upper()
    candidate_headline = str(result.get("headline") or "")
    if position_side in ("CE", "PE"):
        invalid = (position_side == "CE" and reversal["bearish_confirmed"]) or (
            position_side == "PE" and reversal["bullish_confirmed"]
        )
        desired = "EXIT" if invalid else "HOLD"
        lifecycle = _stabilize(
            state, desired, now, hard=True, side=position_side,
            action=result.get("action") or "", label=result.get("action_label") or "",
        )
        state.lifecycle, state.side = lifecycle, position_side
        result["candidate_action"] = action
        result["candidate_headline"] = candidate_headline
        if invalid:
            contradictions.append(f"{position_side} thesis invalidated by opposite reclaim")
        result["action"] = f"{lifecycle}_{position_side}"
        result["action_label"] = f"{lifecycle} {position_side}"
        if invalid:
            result["headline"] = (
                f"EXIT {position_side} advised — thesis invalidated (manual exit or SL line)"
            )
        elif candidate_side and candidate_side != position_side:
            result["headline"] = (
                f"HOLD {position_side} — manage SL. Next idea is {candidate_side}; "
                f"do not reverse yet."
            )
        else:
            result["headline"] = f"HOLD {position_side} — thesis intact; manage the single SL line"
    elif not quality["fresh"]:
        lifecycle = _stabilize(state, "DATA_STALE", now, hard=True)
        state.lifecycle = lifecycle
        result.update(
            action="WAIT", action_label="DATA STALE", confidence="LOW",
            headline="No trade — live intelligence inputs are stale",
            why=", ".join(quality["failures"]),
            avoid="Do not enter until fresh index and both premium ticks resume.",
        )
    else:
        desired = _lifecycle_from_gann_action(action)
        side = candidate_side or state.side
        hard = _gann_hard_flip(state, desired, side)
        if desired == "PREPARE" and side:
            result["action_label"] = f"WATCH {side}"
        elif desired == "NO_TRADE":
            result["action"] = "WAIT"
            result["action_label"] = "SIT OUT"
        lifecycle = _stabilize(
            state,
            desired,
            now,
            hard=hard,
            side=side,
            action=str(result.get("action") or ""),
            label=str(result.get("action_label") or ""),
        )
        if lifecycle != desired:
            if state.published_label:
                result["action_label"] = state.published_label
            if state.published_action:
                result["action"] = state.published_action
        elif desired == "PREPARE" and side:
            result["action_label"] = f"WATCH {side}"
        elif lifecycle == "NO_TRADE":
            result["action"] = "WAIT"
            result["action_label"] = "SIT OUT"
        state.lifecycle, state.side = lifecycle, _candidate_side(result.get("action")) or side or state.side

    lifecycle = state.lifecycle
    side = position_side or _candidate_side(result.get("action")) or state.side
    if not position_side:
        lifecycle = _apply_mss_gate(
            lifecycle=lifecycle,
            side=side,
            market=market or {},
            result=result,
            state=state,
            contradictions=contradictions,
            evidence=evidence,
            gates=gates,
        )
        side = _candidate_side(result.get("action")) or side or state.side
        lifecycle = _apply_tape_gate(
            lifecycle=lifecycle,
            side=side,
            tape=tape or {},
            market=market or {},
            result=result,
            state=state,
            contradictions=contradictions,
            gates=gates,
        )
        side = _candidate_side(result.get("action")) or side or state.side
        lifecycle = _apply_sl_cooldown(
            lifecycle=lifecycle,
            side=side,
            result=result,
            symbol=symbol,
            state=state,
            gates=gates,
        )
        side = _candidate_side(result.get("action")) or side or state.side
        state.lifecycle = lifecycle
    live_plan = result.get("premium_plan") or {}
    if side in ("CE", "PE") and live_plan:
        side_cpr = dict((premium_cpr or {}).get(side.lower()) or {})
        premium_context = classify_price(_num(live_plan.get("entry")), side_cpr)
        if premium_context.get("available"):
            live_plan["premium_cpr"] = premium_context
            if _num(premium_context.get("next_price")) > _num(live_plan.get("entry")):
                live_plan["cpr_target"] = round(_num(premium_context.get("next_price")), 2)
    ml = dict(ml_vote or {})
    if ml.get("available") and side:
        ml_dir = str(ml.get("direction") or "").upper()
        expected = "BUY" if side == "CE" else "SELL"
        ml["agrees"] = ml_dir == expected
        ml["contradicts"] = ml_dir not in ("", "NEUTRAL", expected)

    confluence = 0
    if cpr_context.get("available") and (
        (side == "CE" and cpr_context.get("bias") == "BULLISH")
        or (side == "PE" and cpr_context.get("bias") == "BEARISH")
    ):
        confluence += 1
    if side == "CE" and reversal.get("bull_tape") or side == "PE" and reversal.get("bear_tape"):
        confluence += 1
    mss_htf = dict(((market or {}).get("mss") or {}).get("15m") or {})
    if _mss_side_aligned(side, str(mss_htf.get("bias") or "NEUTRAL")) and str(mss_htf.get("bias") or "") != "NEUTRAL":
        confluence += 1
    if result.get("support") or result.get("resistance"):
        confluence += 1
    if ml.get("agrees"):
        confluence += 1

    confidence_pct = _confidence(result.get("confidence"), confluence - len(contradictions), ml)
    next_outlook = _next_session_outlook(
        side=side, cpr_context=cpr_context, tape=tape, contradictions=contradictions
    )
    confluence_maps = _confluence_maps(result, cpr_context, side, blocks or [])
    invalidation = None
    if side == "PE":
        invalidation = (result.get("resistance") or {}).get("price")
    elif side == "CE":
        invalidation = (result.get("support") or {}).get("price")

    entry_quality = "OK"
    quality_reason = ""
    day_ctx = dict(result.get("day_context") or {})
    trade_style = str(day_ctx.get("trade_style") or "")
    skip_chop_gate = trade_style in ("EMA_PULLBACK", "NO_TRADE") or result.get("mode") == "day_engine"
    if lifecycle == "ENTER" and side in ("CE", "PE") and not position_side and not skip_chop_gate:
        entry_quality, quality_reason, downgrade = _assess_entry_quality(
            lifecycle=lifecycle,
            side=side,
            result=result,
            spot=spot,
            cpr_context=cpr_context,
            tape=tape or {},
            market=market or {},
            blocks=blocks or [],
            invalidation=invalidation,
        )
        if downgrade:
            lifecycle = "PREPARE"
            state.lifecycle = "PREPARE"
            result["action"] = f"PREPARE_{side}"
            result["action_label"] = f"WATCH {side}"
            lvl = invalidation
            src = (result.get("resistance") if side == "PE" else result.get("support")) or {}
            src_name = str(src.get("source") or ("resistance" if side == "PE" else "support"))
            if lvl:
                result["headline"] = (
                    f"Do not enter yet — {quality_reason} at {float(lvl):.0f} ({src_name})"
                )
            else:
                result["headline"] = f"Do not enter yet — {quality_reason}"

    if day_ctx:
        tm = result.get("trade_map") or {}
        conf = (tm.get("confluence") or {}).get("score", 0)
        if trade_style == "EMA_PULLBACK" and conf >= 4:
            entry_quality = "STRONG"
            quality_reason = f"Trend day EMA + Gann center confluence ({conf}/5)"
        elif trade_style == "NO_TRADE":
            entry_quality = "WEAK"
            quality_reason = day_ctx.get("premium_activity") or "range dead"
        elif trade_style == "LEVEL_SCALP":
            entry_quality = "OK"
            quality_reason = f"Active range — {day_ctx.get('premium_activity', 'premium lead')}"

    setup_payload = dict(result.get("setup") or {})
    if setup_payload:
        phase_map = {
            "ENTER": "ENTER",
            "PREPARE": "WAITING",
            "NO_TRADE": "SIT_OUT",
            "DATA_STALE": "SIT_OUT",
            "HOLD": "HOLD",
            "EXIT": "EXIT",
        }
        setup_payload["phase"] = phase_map.get(lifecycle, setup_payload.get("phase") or "SIT_OUT")
        if lifecycle == "ENTER" and side:
            setup_payload["grade"] = "A"
        result["setup"] = setup_payload

    advisor = _advisor_payload(
        lifecycle=lifecycle,
        side=side,
        result=result,
        confidence_pct=confidence_pct,
        tape=tape or {},
        cpr_context=cpr_context,
        confluence_maps=confluence_maps,
        plan=live_plan or None,
        invalidation=invalidation,
        session=session,
        market=market or {},
        blocks=blocks or [],
        spot=spot,
        quality=entry_quality,
        quality_reason=quality_reason,
        day_context=day_ctx,
        trade_map=result.get("trade_map") or {},
        setup=result.get("setup") or {},
        open_position=open_position,
    )
    result["trade_intelligence"] = {
        "version": 1,
        "lifecycle": lifecycle,
        "advisory_only_exit": True,
        "session": session,
        "freshness": {**freshness, **quality},
        "tape": tape,
        "index_cpr": {**(index_cpr or {}), "context": cpr_context},
        "premium_cpr": premium_cpr or {},
        "reversal": reversal,
        "confluence_score": confluence,
        "confidence_pct": confidence_pct,
        "evidence": evidence,
        "contradictions": contradictions,
        "gates": gates,
        "ml_vote": ml,
        "next_session": next_outlook,
        "advisor": advisor,
        "generated_at": now.astimezone(IST).isoformat(),
    }
    result["advisor"] = advisor
    result["setup"] = advisor.get("setup") or result.get("setup") or {}
    if open_position and advisor.get("open_position"):
        result["open_position"] = advisor["open_position"]
    result["confidence_pct"] = confidence_pct
    result["lifecycle"] = lifecycle
    return result


def _next_session_outlook(
    *, side: str, cpr_context: Dict[str, Any], tape: Dict[str, Any], contradictions: List[str]
) -> Dict[str, Any]:
    """Transparent heuristic probability; journal calibration will replace priors."""
    bull = 50
    reasons = []
    if cpr_context.get("bias") == "BULLISH":
        bull += 12
        reasons.append("index above CPR TC")
    elif cpr_context.get("bias") == "BEARISH":
        bull -= 12
        reasons.append("index below CPR BC")
    relative = _num(tape.get("slow_relative"))
    if relative >= 2:
        bull += 10
        reasons.append("CE leads on confirmation tape")
    elif relative <= -2:
        bull -= 10
        reasons.append("PE leads on confirmation tape")
    bull -= min(8, len(contradictions) * 3) if side == "CE" else 0
    bull += min(8, len(contradictions) * 3) if side == "PE" else 0
    bull = max(20, min(80, bull))
    if 45 <= bull <= 55:
        label, probability = "RANGE", 100 - abs(bull - 50)
    elif bull > 55:
        label, probability = "CONTINUATION_UP", bull
    else:
        label, probability = "CONTINUATION_DOWN", 100 - bull
    return {
        "label": label,
        "probability_pct": int(round(probability)),
        "bullish_probability_pct": int(round(bull)),
        "bearish_probability_pct": int(round(100 - bull)),
        "reasons": reasons or ["mixed evidence"],
        "calibrated": False,
        "note": "Heuristic prior until enough journal outcomes exist",
    }
