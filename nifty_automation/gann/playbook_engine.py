"""Playbook engine: BREAK_CAPTURE vs FAILED_RECLAIM + conflict veto.

Separates two edges that must never share the same entry rules:
  A) BREAK_CAPTURE  — pre-load near level, enter on expansion breach
  B) FAILED_RECLAIM — only after bounce dies back at broken level

Also classifies break candle quality: EXPANSION vs SWEEP.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

# How close to a support counts as "coiling" for pre-break arm
COIL_PCT = 0.0012  # 0.12%
COIL_MIN_PTS = 12.0
COIL_MAX_PTS = 55.0  # too far = not coiling

# Impulse window: break capture only while event is fresh
IMPULSE_MAX_BARS = 2  # 5m bars; after this → no BREAK_CAPTURE enter

# Key support names we care about for PE break-capture
_PE_LEVELS = ("WL", "PDL", "S2", "S3", "S4", "S1", "BC", "OI_Support", "VWAP", "wS1", "wBC")
_CE_LEVELS = ("WH", "PDH", "R2", "R3", "R4", "R1", "TC", "OI_Resist", "VWAP", "wR1", "wTC")


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _coil_tol(spot: float) -> float:
    return max(COIL_MIN_PTS, min(COIL_MAX_PTS, spot * COIL_PCT))


def _confirm_side(cpr: Dict[str, Any]) -> Tuple[str, str]:
    confirm = cpr.get("confirm") or {}
    prem = str(confirm.get("premium_lead") or cpr.get("premium_lead") or "").upper()
    flow = str(confirm.get("order_flow") or cpr.get("flow_hint") or "").upper()
    if prem not in ("CE", "PE"):
        prem = "NONE"
    if flow not in ("CE", "PE"):
        flow = "NONE"
    return prem, flow


def conflict_veto(side: str, cpr_rules: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Hard block ENTER when tape disagrees with intended side."""
    side_u = str(side or "").upper()
    cpr = cpr_rules or {}
    prem, flow = _confirm_side(cpr)
    reasons: List[str] = []
    if side_u == "PE":
        if prem == "CE":
            reasons.append("CE premium leading against PE")
        if flow == "CE":
            reasons.append("flow/futures bid against PE")
    elif side_u == "CE":
        if prem == "PE":
            reasons.append("PE premium leading against CE")
        if flow == "PE":
            reasons.append("flow/futures ask against CE")
    return {
        "veto": bool(reasons),
        "reasons": reasons,
        "premium_lead": prem,
        "flow": flow,
    }


def classify_break_quality(
    *,
    candles: Optional[List[Dict[str, Any]]] = None,
    event: Optional[Dict[str, Any]] = None,
    path: Optional[Dict[str, Any]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """EXPANSION vs SWEEP on/near the break event."""
    cpr = cpr_rules or {}
    event = event or {
        "event_side": cpr.get("event_side"),
        "event_price": cpr.get("event_price"),
        "event_level": cpr.get("event_level"),
        "bars_ago": cpr.get("bars_ago"),
    }
    path = path or {"path": cpr.get("path")}
    rows = [c for c in (candles or []) if _num(c.get("close")) > 0]
    bars_ago = int(event.get("bars_ago") if event.get("bars_ago") is not None else 99)
    level = _num(event.get("event_price"))
    side = str(event.get("event_side") or "")
    path_name = str(path.get("path") or cpr.get("path") or "").upper()

    score_exp = 0
    score_swp = 0
    evidence: List[str] = []

    # Path signals
    if path_name == "RECLAIM":
        score_swp += 3
        evidence.append("path reclaim = sweep risk")
    elif path_name in ("REJECT", "HOLD", "HELD"):
        score_exp += 1
        evidence.append(f"path {path_name.lower()}")

    # Tape agreement with breakdown/breakout direction
    prem, flow = _confirm_side(cpr)
    if side == "DOWNSIDE_BREAK":
        if prem == "PE":
            score_exp += 1
        if prem == "CE":
            score_swp += 2
            evidence.append("CE lead on downside break")
        if flow == "PE":
            score_exp += 1
        if flow == "CE":
            score_swp += 2
            evidence.append("bid/CE flow on downside break")
    elif side == "UPSIDE_BREAK":
        if prem == "CE":
            score_exp += 1
        if prem == "PE":
            score_swp += 2
        if flow == "CE":
            score_exp += 1
        if flow == "PE":
            score_swp += 2

    # Break candle shape (the event bar)
    if rows and bars_ago < len(rows) and level > 0:
        idx = len(rows) - 1 - max(0, bars_ago)
        idx = max(0, min(len(rows) - 1, idx))
        bar = rows[idx]
        o = _num(bar.get("open"))
        h = _num(bar.get("high")) or max(o, _num(bar.get("close")))
        l = _num(bar.get("low")) or min(o, _num(bar.get("close")))
        c = _num(bar.get("close"))
        rng = max(h - l, 1e-6)
        body = abs(c - o)
        close_pos = (c - l) / rng  # 0=low, 1=high

        if side == "DOWNSIDE_BREAK":
            # Expansion: close in lower 35%, decent body, stays below level
            if c < level and close_pos <= 0.35:
                score_exp += 2
                evidence.append("break candle closed weak")
            if body / rng >= 0.55:
                score_exp += 1
                evidence.append("impulsive body")
            # Sweep: long lower wick then reclaim-ish close
            lower_wick = min(o, c) - l
            if lower_wick / rng >= 0.35 and close_pos >= 0.45:
                score_swp += 2
                evidence.append("long lower wick / absorption")
            if c > level:
                score_swp += 3
                evidence.append("closed back above level")
        elif side == "UPSIDE_BREAK":
            if c > level and close_pos >= 0.65:
                score_exp += 2
                evidence.append("break candle closed strong")
            if body / rng >= 0.55:
                score_exp += 1
            upper_wick = h - max(o, c)
            if upper_wick / rng >= 0.35 and close_pos <= 0.55:
                score_swp += 2
                evidence.append("long upper wick / absorption")
            if c < level:
                score_swp += 3
                evidence.append("closed back below level")

    if score_swp >= 3 and score_swp > score_exp:
        quality = "SWEEP"
    elif score_exp >= 2 and score_exp > score_swp:
        quality = "EXPANSION"
    elif score_swp > score_exp:
        quality = "SWEEP"
    elif score_exp > score_swp:
        quality = "EXPANSION"
    else:
        quality = "MIXED"

    return {
        "quality": quality,
        "score_expansion": score_exp,
        "score_sweep": score_swp,
        "evidence": evidence,
        "bars_ago": bars_ago,
        "impulse_alive": bars_ago <= IMPULSE_MAX_BARS,
    }


def _nearest_support(structure: Dict[str, Any], spot: float) -> Optional[Dict[str, Any]]:
    holding = list(structure.get("holding_supports") or [])
    if holding:
        return holding[0]
    ns = structure.get("nearest_support")
    if ns:
        return ns
    # fallback key levels above/below
    keys = structure.get("key_levels") or {}
    best = None
    best_dist = 1e18
    for name in _PE_LEVELS:
        px = _num(keys.get(name))
        if px <= 0:
            continue
        dist = abs(spot - px)
        if dist < best_dist:
            best_dist = dist
            best = {"name": name, "price": px, "dist": spot - px}
    return best


def detect_prebreak_coil(
    *,
    spot: float,
    cpr_rules: Optional[Dict[str, Any]] = None,
    side_hint: str = "PE",
) -> Dict[str, Any]:
    """True when price is coiling into a key level with weak opposing tape."""
    cpr = cpr_rules or {}
    structure = cpr.get("structure") or {}
    spot = _num(spot)
    if spot <= 0:
        return {"coiling": False}

    side_hint = str(side_hint or "PE").upper()
    tol = _coil_tol(spot)
    target = None
    if side_hint == "PE":
        target = _nearest_support(structure, spot)
        # Prefer named major levels if within coil distance
        keys = structure.get("key_levels") or {}
        for name in ("WL", "PDL", "OI_Support", "S2", "S3"):
            px = _num(keys.get(name))
            if px <= 0:
                continue
            dist = spot - px
            if 0 <= dist <= tol * 1.4 or (-tol * 0.35 <= dist <= 0):
                target = {"name": name, "price": px, "dist": dist}
                break
    else:
        nr = structure.get("nearest_resist")
        target = nr
        keys = structure.get("key_levels") or {}
        for name in ("WH", "PDH", "OI_Resist", "R2", "R1"):
            px = _num(keys.get(name))
            if px <= 0:
                continue
            dist = px - spot
            if 0 <= dist <= tol * 1.4 or (-tol * 0.35 <= dist <= 0):
                target = {"name": name, "price": px, "dist": -dist}
                break

    if not target or _num(target.get("price")) <= 0:
        return {"coiling": False}

    px = _num(target.get("price"))
    dist = abs(spot - px)
    if dist > tol * 1.5:
        return {"coiling": False, "level": target, "reason": "too_far"}

    prem, flow = _confirm_side(cpr)
    location = str(cpr.get("location") or "")
    weak_ok = True
    reasons = [f"coiling into {target.get('name')} ({px:.0f})"]
    if side_hint == "PE":
        # Want not strong CE defense
        if prem == "CE" and flow == "CE":
            weak_ok = False
            reasons.append("strong CE tape — not pre-break PE")
        elif location in ("BELOW_BC",) or prem in ("PE", "NONE") or flow in ("PE", "NONE"):
            reasons.append("tape not defending hard")
    else:
        if prem == "PE" and flow == "PE":
            weak_ok = False
        elif prem in ("CE", "NONE") or flow in ("CE", "NONE"):
            reasons.append("tape not defending hard")

    return {
        "coiling": bool(weak_ok),
        "level": target,
        "dist": round(dist, 2),
        "tol": round(tol, 2),
        "reasons": reasons,
        "side_hint": side_hint,
    }


def resolve_playbook(
    *,
    spot: float,
    cpr_rules: Optional[Dict[str, Any]] = None,
    candles: Optional[List[Dict[str, Any]]] = None,
    decision: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Main entry: attach playbook + quality + gates for orchestrator/WHEN."""
    cpr = dict(cpr_rules or {})
    stage = str(cpr.get("stage") or "").upper()
    bias = str(cpr.get("bias") or "").upper()
    path = str(cpr.get("path") or "").upper()
    bars_ago = cpr.get("bars_ago")
    bars_ago_i = int(bars_ago) if bars_ago is not None else 99
    event_level = cpr.get("event_level")

    quality = classify_break_quality(candles=candles, cpr_rules=cpr)
    coil_pe = detect_prebreak_coil(spot=spot, cpr_rules=cpr, side_hint="PE")
    coil_ce = detect_prebreak_coil(spot=spot, cpr_rules=cpr, side_hint="CE")

    playbook = "NONE"
    side = ""
    arm_reason = ""
    enter_ok = False
    abort_reasons: List[str] = []
    mode = "NONE"  # PREBREAK | IMPULSE | RECLAIM | SCAN

    # --- Active break event path ---
    if stage in ("CONTINUE_TREND", "SWEEP_REVERSAL", "WATCH_BREAK", "NO_TRADE") and event_level:
        if quality["quality"] == "SWEEP" or stage == "SWEEP_REVERSAL":
            # Sweep → do not BREAK_CAPTURE; optional reverse later is separate
            playbook = "SWEEP_WATCH"
            mode = "SWEEP"
            side = "CE" if str(cpr.get("event_side") or "") == "DOWNSIDE_BREAK" else "PE"
            if stage == "SWEEP_REVERSAL" and bias in ("CE", "PE"):
                side = bias
            abort_reasons.append("break quality SWEEP — no chase breakdown/breakout")
            if quality["impulse_alive"] is False:
                abort_reasons.append("impulse window dead")
        elif stage == "CONTINUE_TREND" and bias in ("CE", "PE"):
            if bars_ago_i <= IMPULSE_MAX_BARS and quality["quality"] == "EXPANSION":
                playbook = "BREAK_CAPTURE"
                mode = "IMPULSE"
                side = bias
                enter_ok = True
                arm_reason = f"expansion break of {event_level}"
            elif bars_ago_i <= IMPULSE_MAX_BARS and quality["quality"] == "MIXED":
                playbook = "BREAK_CAPTURE"
                mode = "IMPULSE"
                side = bias
                enter_ok = False
                arm_reason = f"mixed break of {event_level} — wait micro-hold"
            elif path in ("REJECT",) and bars_ago_i > IMPULSE_MAX_BARS:
                playbook = "FAILED_RECLAIM"
                mode = "RECLAIM"
                side = bias
                enter_ok = True
                arm_reason = f"failed reclaim at {event_level}"
            else:
                playbook = "BREAK_CAPTURE" if bars_ago_i <= IMPULSE_MAX_BARS else "FAILED_RECLAIM"
                mode = "IMPULSE" if bars_ago_i <= IMPULSE_MAX_BARS else "RECLAIM"
                side = bias
                enter_ok = False
                if bars_ago_i > IMPULSE_MAX_BARS:
                    abort_reasons.append(
                        f"impulse expired (bars_ago={bars_ago_i}) — miss window, don't chase"
                    )
                if quality["quality"] != "EXPANSION":
                    abort_reasons.append(f"break quality {quality['quality']} — no ENTER yet")
        elif stage == "WATCH_BREAK":
            playbook = "BREAK_CAPTURE"
            mode = "IMPULSE"
            # bias may be NO_TRADE on break candle — infer from event side
            es = str(cpr.get("event_side") or "")
            side = "PE" if es == "DOWNSIDE_BREAK" else ("CE" if es == "UPSIDE_BREAK" else "")
            enter_ok = False
            arm_reason = f"break printing at {event_level} — wait close quality"
        elif coil_pe.get("coiling") or coil_ce.get("coiling"):
            # fall through to prebreak below
            pass

    # --- Pre-break coil (the real edge user wants) ---
    if playbook in ("NONE",) or (stage in ("SCAN_LEVEL", "IDLE", "NO_TRADE", "RANGE_EDGE") and not enter_ok):
        if coil_pe.get("coiling"):
            playbook = "BREAK_CAPTURE"
            mode = "PREBREAK"
            side = "PE"
            enter_ok = False
            arm_reason = "; ".join(coil_pe.get("reasons") or ["pre-break coil PE"])
        elif coil_ce.get("coiling"):
            playbook = "BREAK_CAPTURE"
            mode = "PREBREAK"
            side = "CE"
            enter_ok = False
            arm_reason = "; ".join(coil_ce.get("reasons") or ["pre-break coil CE"])

    # Conflict veto always wins against enter
    veto = conflict_veto(side, cpr) if side else {"veto": False, "reasons": [], "premium_lead": "NONE", "flow": "NONE"}
    if veto.get("veto"):
        enter_ok = False
        abort_reasons.extend(list(veto.get("reasons") or []))

    # SWEEP playbook never enters continuation of the break direction
    if playbook == "SWEEP_WATCH":
        enter_ok = False

    # FAILED_RECLAIM needs reject path + no conflict
    if playbook == "FAILED_RECLAIM":
        if path not in ("REJECT", "HOLD", "HELD") and stage != "CONTINUE_TREND":
            enter_ok = False
            abort_reasons.append("waiting failed reclaim print")

    # Already through event level on 1m — stop PREBREAK wait (no 5m close required)
    ev_px = _num(cpr.get("event_price"))
    if (
        playbook == "BREAK_CAPTURE"
        and mode in ("PREBREAK", "IMPULSE")
        and not enter_ok
        and side in ("CE", "PE")
        and ev_px > 0
        and not veto.get("veto")
        and playbook != "SWEEP_WATCH"
    ):
        if side == "CE" and spot >= ev_px + 5:
            enter_ok = True
            mode = "IMPULSE"
            arm_reason = arm_reason or f"already through {event_level} — 1m chase"
        elif side == "PE" and spot <= ev_px - 5:
            enter_ok = True
            mode = "IMPULSE"
            arm_reason = arm_reason or f"already through {event_level} — 1m chase"

    ui_label = {
        "BREAK_CAPTURE": "Break capture",
        "FAILED_RECLAIM": "Failed reclaim",
        "SWEEP_WATCH": "Sweep watch",
        "NONE": "No playbook",
    }.get(playbook, playbook)

    return {
        "playbook": playbook,
        "playbook_label": ui_label,
        "mode": mode,
        "side": side if side in ("CE", "PE") else "",
        "arm": bool(side in ("CE", "PE") and playbook in ("BREAK_CAPTURE", "FAILED_RECLAIM")),
        "enter_ok": bool(enter_ok and side in ("CE", "PE")),
        "arm_reason": arm_reason,
        "abort_reasons": abort_reasons[:4],
        "break_quality": quality,
        "coil": coil_pe if side == "PE" else (coil_ce if side == "CE" else {}),
        "conflict": veto,
        "impulse_max_bars": IMPULSE_MAX_BARS,
        "event_level": event_level,
        "event_price": _num(cpr.get("event_price")) or None,
        "bars_ago": bars_ago_i if bars_ago is not None else None,
    }
