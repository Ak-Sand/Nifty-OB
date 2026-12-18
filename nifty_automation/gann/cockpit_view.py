"""Cockpit projector: map quant live_signal → 4-state trader strip DTO.

Plain English only. No playbook codes, coil, breach, Fit/Room/Needs.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from gann import strike_ranker
from gann.live_confidence import live_conf_min

_FORBIDDEN = (
    "coil",
    "breach",
    "break_capture",
    "failed_reclaim",
    "sweep_watch",
    "prebreak",
    "pre-break",
    "expansion breach",
    "playbook",
)

_SETUP_SCORE_FLOOR = 45
_BUY_STICKY_BARS = 2
_CONF_SOFT_FLOOR = 55


def build_rule_checklist(
    *,
    packet: Dict[str, Any],
    state: str,
    setup_score: int,
    confidence_pct: int,
    funds: Optional[Dict[str, Any]] = None,
    open_position: bool = False,
) -> Dict[str, Any]:
    """Frozen 7-rule checklist for cockpit strip + detail popup."""
    from gann.frozen_rulebook import build_frozen_rule_checklist

    pkt = dict(packet)
    if funds is not None:
        pkt["funds"] = funds
    m1 = pkt.get("m1_setup") if isinstance(pkt.get("m1_setup"), dict) else {}
    # Always prefer the full m1 frozen payload (has rules + EMA); slim stamps lack rules
    m1_fr = m1.get("frozen_rulebook") if isinstance(m1.get("frozen_rulebook"), dict) else {}
    pkt_fr = pkt.get("frozen_rulebook") if isinstance(pkt.get("frozen_rulebook"), dict) else {}
    if isinstance(m1_fr.get("rules"), dict):
        pkt["frozen_rulebook"] = m1_fr
    elif isinstance(pkt_fr.get("rules"), dict):
        pkt["frozen_rulebook"] = pkt_fr
    return build_frozen_rule_checklist(
        packet=pkt,
        state=state,
        open_position=open_position,
    )


def _legacy_build_rule_checklist(
    *,
    packet: Dict[str, Any],
    state: str,
    setup_score: int,
    confidence_pct: int,
    funds: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Deprecated 14-chip checklist — kept for reference only."""
    az = packet.get("a_zone") if isinstance(packet.get("a_zone"), dict) else {}
    ticket = az.get("ticket") if isinstance(az.get("ticket"), dict) else (
        packet.get("a_zone_ticket") if isinstance(packet.get("a_zone_ticket"), dict) else {}
    )
    edge = az.get("edge_score") if isinstance(az.get("edge_score"), dict) else {}
    h1 = az.get("h1_trend") if isinstance(az.get("h1_trend"), dict) else {}
    phase = str(az.get("phase") or "").upper()
    phase_detail = az.get("phase_detail") if isinstance(az.get("phase_detail"), dict) else {}
    side = str(
        az.get("side")
        or az.get("allowed_side")
        or phase_detail.get("side")
        or ""
    ).upper()
    az_reason = str(az.get("reason") or "")
    h1_trend = str(h1.get("trend") or az.get("h1_trend") or "").upper()
    if isinstance(az.get("h1_trend"), dict):
        h1_trend = str((az.get("h1_trend") or {}).get("trend") or h1_trend).upper()
    buy_ok = bool(az.get("buy_ok"))
    setup_valid = bool(az.get("setup_valid"))
    conf_floor = int(live_conf_min())
    funds = funds if isinstance(funds, dict) else (
        packet.get("funds") if isinstance(packet.get("funds"), dict) else {}
    )

    def rule(
        rid: str,
        name: str,
        ok: bool,
        detail: str,
        *,
        blocking: bool = False,
    ) -> Dict[str, Any]:
        return {
            "id": rid,
            "name": name,
            "ok": bool(ok),
            "status": "OK" if ok else "FAIL",
            "detail": detail,
            "blocking": bool(blocking and not ok),
        }

    rules: List[Dict[str, Any]] = []

    # 1) A-Zone available
    az_on = bool(az.get("available", True)) and bool(az)
    rules.append(rule(
        "azone_on",
        "A-Zone on",
        az_on,
        "A-Zone engine is enabled and returned a ladder/phase for this symbol."
        if az_on else "A-Zone is off or not available — no edge checklist from zones.",
        blocking=True,
    ))

    # 2) Ladder / active zone
    active = az.get("active_zone") if isinstance(az.get("active_zone"), dict) else {}
    has_zone = _num(active.get("high")) > 0 and _num(active.get("low")) > 0
    ztxt = (
        f"Active band {active.get('low')}–{active.get('high')} (H={active.get('height')})."
        if has_zone else "No active A-Zone band locked for today."
    )
    rules.append(rule("azone_band", "Zone band ready", has_zone, ztxt, blocking=True))

    # 3) Phase
    phase_ok = phase in (
        "APPROACHING", "EDGE_TOUCH", "PULLBACK_OK", "EDGE_REJECT", "BREAK_OUT"
    )
    phase_plain = {
        "APPROACHING": "Price is approaching a zone edge.",
        "EDGE_TOUCH": "Price is at the zone edge.",
        "PULLBACK_OK": "Break happened — pullback entry window is open.",
        "EDGE_REJECT": "Zone edge rejected (fade path).",
        "BREAK_OUT": "Breakout candle seen — waiting for pullback.",
        "IN_RANGE": "Price is inside the zone — no edge trigger yet.",
        "INVALID": "Break failed (through fib 0.6) — setup invalid.",
        "NO_RANGE": "No usable zone range.",
    }.get(phase, f"Phase is {phase or '—'}.")
    rules.append(rule(
        "azone_phase",
        "Edge phase",
        phase_ok,
        f"{phase or '—'}: {phase_plain}",
        blocking=phase in ("INVALID", "NO_RANGE", "IN_RANGE"),
    ))

    # 4) Side
    side_ok = side in ("CE", "PE")
    rules.append(rule(
        "side",
        "CE / PE side",
        side_ok,
        f"Trade side = {side}." if side_ok else "No CE/PE side chosen yet.",
        blocking=True,
    ))

    # 5) 1m setup (replaces 1H trend permission)
    m1 = packet.get("m1_setup") if isinstance(packet.get("m1_setup"), dict) else (
        packet.get("bubble_15m") if isinstance(packet.get("bubble_15m"), dict) else {}
    )
    m1_side = str(m1.get("side") or "").upper()
    m1_bub = str(m1.get("bubble_state") or m1.get("status") or "IDLE").upper()
    m1_score = int(_num(m1.get("score")))
    m1_comment = str(m1.get("commentary") or "")
    m1_ok = True
    if m1_bub in ("IDLE",) and side_ok and str(m1.get("path") or "").upper() == "CHOP":
        m1_ok = False
    if side_ok and m1_side in ("CE", "PE") and m1_side != side and m1_bub in ("ARMED", "ACTIVE", "FORMING", "VALID", "PREPARE"):
        # Soft: side mismatch with live 1m thesis
        m1_ok = m1_bub in ("FORMING", "PREPARE")
    m1_detail = m1_comment or (
        f"1m bubble {m1_bub}" + (f" · {m1_side}" if m1_side else "") + (f" · score {m1_score}" if m1_score else "")
    )
    if h1_trend:
        m1_detail = f"{m1_detail} (1H map {h1_trend}, not a gate)"
    rules.append(rule(
        "m1_setup",
        "1m setup / next-15m",
        m1_ok,
        m1_detail,
        blocking=m1_bub in ("IDLE",) and "trend_block" in az_reason.lower(),
    ))

    # Keep legacy id for older UI chips but non-blocking informational
    rules.append(rule(
        "h1_trend",
        "1H map (info)",
        True,
        f"1H structure {h1_trend or '—'} — levels only; permission is 1m.",
        blocking=False,
    ))

    # 6) Edge bias from vol / OB / flow
    bias = str(edge.get("edge_bias") or "UNCLEAR").upper()
    p_break = _num(edge.get("p_break"))
    p_reject = _num(edge.get("p_reject"))
    evidence = ", ".join(str(x) for x in (edge.get("evidence") or [])[:5]) or "no extra evidence yet"
    if phase == "EDGE_REJECT":
        edge_ok = bias in ("REJECT", "UNCLEAR") or p_reject >= p_break
        edge_detail = (
            f"Reject path. Break {p_break:.0%} vs Reject {p_reject:.0%} ({bias}). {evidence}."
        )
    elif phase in ("BREAK_OUT", "PULLBACK_OK"):
        edge_ok = bias in ("BREAK", "UNCLEAR") or p_break >= p_reject
        edge_detail = (
            f"Break path. Break {p_break:.0%} vs Reject {p_reject:.0%} ({bias}). {evidence}."
        )
    else:
        edge_ok = True
        edge_detail = (
            f"Edge read: Break {p_break:.0%} / Reject {p_reject:.0%} ({bias}). {evidence}."
        )
    rules.append(rule("edge_bias", "Vol / OB edge read", edge_ok, edge_detail))

    # 7) Premium ticket — pricing-native or Gann square
    sq = packet.get("square_scalp") if isinstance(packet.get("square_scalp"), dict) else {}
    plan = sq.get("premium_plan") if isinstance(sq.get("premium_plan"), dict) else {}
    px = packet.get("pricing_ticket") if isinstance(packet.get("pricing_ticket"), dict) else {}
    active_eng = str(packet.get("active_engine") or "").lower()
    use_px = (
        active_eng == "pricing_native"
        and bool(px.get("available"))
        and _num(px.get("entry")) > 0
        and _num(px.get("target")) > _num(px.get("entry"))
        and not px.get("blocks_entry")
    )
    step_tag = str(plan.get("step_tag") or sq.get("step_tag") or ("pricing" if use_px else ""))
    gann_step = int(plan.get("gann_step") or sq.get("gann_step") or 0)
    at_center = bool(ticket.get("at_center"))
    fit = _num(ticket.get("fit"))
    satisfied = bool(ticket.get("satisfied"))
    square_ready = bool(sq.get("ok") or (plan.get("entry") and plan.get("target")))
    # Under pricing_native, A-Zone Gann ticket must not pass this rule
    gann_ok = bool(
        use_px
        or (
            active_eng != "pricing_native"
            and (sq.get("ok") or square_ready or buy_ok or satisfied or (at_center and fit >= 0.85))
        )
    )
    strike_n = _num(
        (px.get("strike") if use_px else None)
        or (plan.get("strike") if active_eng != "pricing_native" else None)
        or (ticket.get("strike") if active_eng != "pricing_native" else None)
        or az.get("selected_strike")
    )
    side_lab = str(
        (px.get("side") if use_px else None)
        or (plan.get("side") if active_eng != "pricing_native" else None)
        or (ticket.get("side") if active_eng != "pricing_native" else None)
        or az.get("side")
        or ""
    ).upper()
    strike_lab = (
        f"strike {int(strike_n) if strike_n == int(strike_n) else strike_n} {side_lab}"
        if strike_n > 0 and side_lab in ("CE", "PE")
        else ""
    )
    if use_px:
        gann_detail = (
            (f"{strike_lab} · " if strike_lab else "")
            + f"Pricing E {px.get('entry')} → T1 {px.get('t1')} / T {px.get('target')} · "
            + f"SL {px.get('sl')} · ΔP +{px.get('expected_dp')} · {px.get('richness') or 'FAIR'}."
        )
        if px.get("alerts"):
            gann_detail += " Soft: " + ", ".join(px.get("alerts") or []) + "."
    elif active_eng == "pricing_native":
        gann_ok = False
        soft = px.get("soft") if isinstance(px.get("soft"), dict) else {}
        if soft.get("thin_runway") or soft.get("low_rr") or px.get("blocks_entry"):
            gann_detail = (
                (f"{strike_lab} · " if strike_lab else "")
                + f"Pricing blocked — ΔP {px.get('expected_dp')} RR {px.get('rr')} "
                + f"(need ≥{px.get('need_pts')} idx). "
                + (", ".join(px.get("alerts") or []) or "thin/low RR")
            )
        else:
            gann_detail = (
                (f"{strike_lab} · " if strike_lab else "")
                + "Waiting for pricing runway (Δ/γ ticket not ready)."
            )
    elif step_tag or plan.get("entry"):
        gann_detail = (
            (f"{strike_lab} · " if strike_lab else "")
            + (f"{step_tag} " if step_tag else "")
            + f"E {plan.get('entry')} → T {plan.get('target')} · LTP {plan.get('ltp') or ticket.get('ltp')}."
        )
        if gann_step >= 2:
            gann_detail += " (not center-only — mid ladder step OK)."
    elif ticket:
        gann_detail = (
            (f"{strike_lab} · " if strike_lab else "")
            + f"Premium center {ticket.get('center')} · LTP {ticket.get('ltp')} · "
            f"fit {fit:.2f} · at center={'yes' if at_center else 'no'}."
        )
        if az_reason:
            gann_detail += f" Engine note: {az_reason}."
    else:
        gann_ok = False
        gann_detail = "No premium ticket yet (need side + phase / pricing runway)."
    rules.append(rule(
        "gann_ticket",
        "Premium ticket ready",
        gann_ok,
        gann_detail,
        blocking=phase in ("PULLBACK_OK", "EDGE_TOUCH", "EDGE_REJECT", "APPROACHING", "IN_RANGE"),
    ))

    # 7b) Bubble mid-range / edge tracking
    bub = packet.get("move_bubble") if isinstance(packet.get("move_bubble"), dict) else {}
    bub_active = bool(bub.get("active"))
    bub_status = str(bub.get("status") or "IDLE").upper()
    loc = str(bub.get("location") or sq.get("location") or "")
    bub_ok = bub_active or bub_status in ("ACTIVE", "PREPARE")
    bub_detail = (
        f"Bubble {bub_status} · loc {loc or '—'} · room {_num(bub.get('room_pts')):.0f}/"
        f"{_num(bub.get('need_pts')):.0f} pts · {bub.get('reason') or ''}."
        if bub else "MoveBubble not attached on this tick."
    )
    rules.append(rule(
        "bubble",
        "Bubble tracking",
        bub_ok,
        bub_detail,
        blocking=False,
    ))

    # 7c) One-square confirm (pullback + vol + OB)
    sq_confirm = bool(sq.get("ok"))
    sq_detail = (
        f"{step_tag or 'square'} confirm OK."
        if sq_confirm else
        f"Waiting square confirm: {sq.get('reason') or '—'} "
        f"(pull={sq.get('pullback')} vol={sq.get('vol_ok')} ob={sq.get('ob_ok')})."
    )
    rules.append(rule(
        "square_confirm",
        "1m square confirm",
        sq_confirm or not bub_ok,
        sq_detail if bub_ok else "No active bubble — square confirm idle.",
        blocking=False,
    ))

    # 8) Setup score
    setup_ok = setup_score >= _SETUP_SCORE_FLOOR
    rules.append(rule(
        "setup_score",
        "Setup score",
        setup_ok,
        f"Setup {setup_score}/100 (need ≥{_SETUP_SCORE_FLOOR}).",
    ))

    # 9) Live confidence
    conf_ok = confidence_pct >= conf_floor if confidence_pct > 0 else False
    rules.append(rule(
        "live_conf",
        "Live confidence",
        conf_ok,
        f"Confidence {confidence_pct}% (floor {conf_floor}%)."
        if confidence_pct > 0 else f"Confidence not ready yet (floor {conf_floor}%).",
        blocking=True,
    ))

    # 10) Funds — never default to OK; missing/incomplete feed is a block
    if funds and funds.get("ok") is True:
        funds_ok = True
        funds_detail = (
            f"Funds OK — available ₹{_num(funds.get('available_balance')):,.0f}."
            if funds.get("available_balance") is not None
            else "Funds OK."
        )
    elif funds and funds.get("ok") is False:
        funds_ok = False
        funds_detail = (
            f"Need ₹{_num(funds.get('amount_needed')):,.0f}, "
            f"have ₹{_num(funds.get('available_balance')):,.0f} "
            f"(short ₹{_num(funds.get('shortfall')):,.0f})."
        )
    elif funds:
        funds_ok = False
        funds_detail = "Funds check incomplete on this tick."
    else:
        funds_ok = False
        funds_detail = "Funds feed not attached on this tick."
    rules.append(rule("funds", "Funds enough", funds_ok, funds_detail, blocking=True))

    # 11) CPR place_ok is the buy gate (Gann square_ok does not authorize entry)
    fr_gate = packet.get("frozen_rulebook") if isinstance(packet.get("frozen_rulebook"), dict) else {}
    life_gate = fr_gate.get("lifecycle") if isinstance(fr_gate.get("lifecycle"), dict) else {}
    cpr_place = fr_gate.get("place_ok")
    if cpr_place is None:
        cpr_place = life_gate.get("place_ok")
    entry_ok = bool(cpr_place is True) or bool(buy_ok and cpr_place is not False)
    rules.append(rule(
        "buy_ok",
        "CPR place_ok",
        entry_ok,
        (
            f"CPR place_ok — {life_gate.get('side') or fr_gate.get('entry_side') or side} ready."
            if cpr_place is True else
            "buy_ok true but CPR place_ok missing — waiting lifecycle."
            if buy_ok else
            f"CPR place_ok false (setup_valid={setup_valid}, reason={az_reason or '—'})."
        ),
        blocking=True,
    ))

    passed = sum(1 for r in rules if r["ok"])
    failed = [r for r in rules if not r["ok"]]
    blockers = [r for r in rules if r.get("blocking") and not r["ok"]]

    st = str(state or "").upper()
    if st == "BUY" and entry_ok and not blockers:
        decision = "BUY"
        summary = (
            f"BUY {side_lab or side}: {step_tag or (phase or '—')}, 1H {h1_trend or '—'}, "
            f"conf {confidence_pct}%. All critical entry gates passed."
        )
    elif st == "BUY" and entry_ok and blockers:
        top = blockers[0]
        decision = "WAITING"
        summary = (
            f"BUY signal blocked — {top['name']}. {top['detail']}"
        )
    elif st == "ARMED":
        decision = "ARMED"
        summary = (
            f"ARMED {side_lab or side or ''}: watching for trigger. "
            f"{len(blockers)} blocker(s) still open." if blockers else
            f"ARMED {side_lab or side or ''}: setup valid — waiting for entry trigger."
        )
    elif st == "IN_TRADE":
        decision = "IN_TRADE"
        summary = "Already in a trade — strip shows position management, not a fresh entry."
    elif st == "WAITING":
        decision = "WAITING"
        top = blockers[0] if blockers else (failed[0] if failed else None)
        summary = (
            f"WAITING — next gate: {top['name']}. {top['detail']}"
            if top else "WAITING — conditions forming, no hard block."
        )
    else:
        decision = "NO_TRADE"
        top = blockers[0] if blockers else (failed[0] if failed else None)
        if top and top["id"] == "h1_trend":
            summary = (
                f"NO TRADE — 1H trend does not agree "
                f"(want {side or 'side'}, 1H is {h1_trend or '—'}). "
                "That is why you see trend_block."
            )
        elif top:
            summary = f"NO TRADE — failed: {top['name']}. {top['detail']}"
        else:
            summary = "NO TRADE — conditions not aligned for entry."

    return {
        "decision": decision,
        "summary": summary,
        "passed": passed,
        "total": len(rules),
        "rules": rules,
    }


def apply_funds_to_cockpit(cockpit: Dict[str, Any], funds: Dict[str, Any]) -> None:
    """Attach live funds and rebuild the rules checklist (project() runs before funds)."""
    if not isinstance(cockpit, dict) or not isinstance(funds, dict):
        return
    cockpit["funds"] = funds
    az = cockpit.get("a_zone") if isinstance(cockpit.get("a_zone"), dict) else {}
    packet = {
        "a_zone": az,
        "a_zone_ticket": az.get("ticket") if isinstance(az.get("ticket"), dict) else None,
        "funds": funds,
        "frozen_rulebook": cockpit.get("frozen_rulebook"),
        "m1_setup": cockpit.get("m1_setup"),
    }
    checklist = build_rule_checklist(
        packet=packet,
        state=str(cockpit.get("state") or ""),
        setup_score=int(cockpit.get("setup_score") or 0),
        confidence_pct=int(cockpit.get("confidence_pct") or 0),
        funds=funds,
    )
    cockpit["rules"] = checklist.get("rules") or []
    cockpit["rules_passed"] = checklist.get("passed")
    cockpit["rules_total"] = checklist.get("total")
    cockpit["decision"] = checklist.get("decision")
    cockpit["decision_summary"] = checklist.get("summary") or cockpit.get("decision_summary") or ""


LOT_SIZES = {
    "NIFTY": 65,
    "BANKNIFTY": 15,
    "SENSEX": 20,  # BSE Sensex F&O lot (was 10 — outdated)
}


def _ensure_cpr_desk(
    packet: Dict[str, Any],
    *,
    spot: float,
    life: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Always produce a desk snapshot for cockpit — never leave the strip blank.

    Prefer lifecycle desk; else rebuild from cpr_rules + 1m bars. On failure,
    return a degraded placeholder so UI can show retry instead of stale silence.
    """
    import time

    life = life if isinstance(life, dict) else {}
    desk = life.get("cpr_desk") if isinstance(life.get("cpr_desk"), dict) else None
    if not desk or not desk.get("available"):
        desk = packet.get("cpr_desk") if isinstance(packet.get("cpr_desk"), dict) else None
    if not desk or not desk.get("available"):
        try:
            from gann.level_lifecycle import _extract_desk_inputs

            rules = packet.get("cpr_rules") if isinstance(packet.get("cpr_rules"), dict) else {}
            bars = packet.get("candles_1m") if isinstance(packet.get("candles_1m"), list) else None
            pack = _extract_desk_inputs(rules, spot=_num(spot), bars_1m=bars)
            built = pack.get("desk") if isinstance(pack.get("desk"), dict) else {}
            if built:
                desk = built
        except Exception as exc:
            desk = {
                "available": False,
                "plain_words": "Desk rebuild failed — retrying",
                "feed_ok": False,
                "error": str(exc)[:120],
            }
    if not isinstance(desk, dict):
        desk = {
            "available": False,
            "plain_words": "Desk warming up — waiting for CPR/ATR",
            "feed_ok": False,
        }
    out = dict(desk)
    out["built_at"] = time.time()
    out["feed_ok"] = bool(out.get("available"))
    if not out.get("plain_words"):
        out["plain_words"] = (
            "CPR desk live"
            if out.get("available")
            else "Desk warming up — waiting for CPR/ATR"
        )
    packet["cpr_desk"] = out
    return out


def _day_cpr_levels(packet: Optional[Dict[str, Any]]) -> Dict[str, float]:
    """Daily CPR TC / BC / Pivot for live location (Above TC / Inside CPR / …)."""
    pkt = packet if isinstance(packet, dict) else {}
    cpr_rules = pkt.get("cpr_rules") if isinstance(pkt.get("cpr_rules"), dict) else {}
    daily = cpr_rules.get("daily") if isinstance(cpr_rules.get("daily"), dict) else {}
    cpr = (
        cpr_rules.get("cpr")
        if isinstance(cpr_rules.get("cpr"), dict)
        else daily.get("cpr") if isinstance(daily.get("cpr"), dict) else daily
    )
    if not isinstance(cpr, dict) or not cpr:
        cpr = {}
    mtf = cpr_rules.get("mtf") if isinstance(cpr_rules.get("mtf"), dict) else {}
    day = mtf.get("day") if isinstance(mtf.get("day"), dict) else {}
    cur = day.get("current") if isinstance(day.get("current"), dict) else {}
    if isinstance(cur, dict) and cur:
        merged = dict(cur)
        merged.update({k: v for k, v in cpr.items() if _num(v) > 0})
        cpr = merged
    # Fallbacks from index_cpr / premium packet stamps
    for src in (
        pkt.get("index_cpr") if isinstance(pkt.get("index_cpr"), dict) else None,
        pkt.get("daily_cpr") if isinstance(pkt.get("daily_cpr"), dict) else None,
    ):
        if not src:
            continue
        for k in ("tc", "bc", "pivot"):
            if _num(cpr.get(k)) <= 0 and _num(src.get(k)) > 0:
                cpr[k] = src.get(k)
    return {
        "day_tc": _num(cpr.get("tc") or cpr.get("TC")),
        "day_bc": _num(cpr.get("bc") or cpr.get("BC")),
        "day_pivot": _num(cpr.get("pivot") or cpr.get("P") or cpr.get("p")),
    }


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _fmt_level(price: float) -> str:
    if price <= 0:
        return ""
    if abs(price - round(price)) < 0.05:
        return f"{int(round(price)):,}"
    return f"{price:,.1f}"


def _cpr_pilot_premium_plan(
    *,
    packet: Dict[str, Any],
    candidate: Optional[Dict[str, Any]],
    side: str,
    life: Optional[Dict[str, Any]],
    spot: float,
) -> Optional[Dict[str, Any]]:
    """Display ticket from live option LTP / pricing oracle — never Gann squares."""
    life = life if isinstance(life, dict) else {}
    reg = life.get("regime") if isinstance(life.get("regime"), dict) else {}
    cpr_side = str(
        life.get("side")
        or reg.get("trend_side")
        or side
        or (candidate or {}).get("side")
        or ""
    ).upper()
    if cpr_side not in ("CE", "PE"):
        return None

    px = packet.get("pricing_ticket") if isinstance(packet.get("pricing_ticket"), dict) else {}
    lock_meta = packet.get("cpr_fvg_lock") if isinstance(packet.get("cpr_fvg_lock"), dict) else {}
    fvg_locked = bool(px.get("fvg_lock") or lock_meta.get("active") or str(px.get("engine") or "") == "cpr_fvg_lock")
    sq = packet.get("square_scalp") if isinstance(packet.get("square_scalp"), dict) else {}
    both = sq.get("both") if isinstance(sq.get("both"), dict) else {}
    ce_blk = both.get("CE") if isinstance(both.get("CE"), dict) else {}
    pe_blk = both.get("PE") if isinstance(both.get("PE"), dict) else {}

    ltp = 0.0
    strike = 0.0
    if cpr_side == "CE":
        if str(px.get("side") or "").upper() == "CE":
            ltp = _num(px.get("mark") or px.get("entry"))
        if ltp <= 0 and str((candidate or {}).get("side") or "").upper() == "CE":
            ltp = _num((candidate or {}).get("premium"))
        if ltp <= 0:
            ltp = _num(packet.get("ltp_ce") or packet.get("seed_ce") or ce_blk.get("ltp"))
        if str(px.get("side") or "").upper() == "CE":
            strike = _num(px.get("strike"))
        if strike <= 0:
            strike = _num((candidate or {}).get("strike") or sq.get("strike") or packet.get("atm_strike"))
    else:
        if str(px.get("side") or "").upper() == "PE":
            ltp = _num(px.get("mark") or px.get("entry"))
        if ltp <= 0 and str((candidate or {}).get("side") or "").upper() == "PE":
            ltp = _num((candidate or {}).get("premium"))
        if ltp <= 0:
            ltp = _num(packet.get("ltp_pe") or packet.get("seed_pe") or pe_blk.get("ltp"))
        if str(px.get("side") or "").upper() == "PE":
            strike = _num(px.get("strike"))
        if strike <= 0:
            strike = _num((candidate or {}).get("strike") or sq.get("strike") or packet.get("atm_strike"))

    # Prefer stamped pricing ticket when side matches (or FVG lock — never rebuild)
    if (str(px.get("side") or "").upper() == cpr_side or fvg_locked) and _num(px.get("entry")) > 0:
        blocked = bool(px.get("blocks_entry") or not px.get("available")) and not fvg_locked
        tgt_ok = _num(px.get("target")) > _num(px.get("entry"))
        eng = "cpr_fvg_lock" if fvg_locked else "cpr_pilot"
        step = "fvg_lock" if fvg_locked else ("pricing_blocked" if blocked or not tgt_ok else "pricing")
        if blocked or not tgt_ok:
            return {
                "strike": _num(px.get("strike") or strike) or None,
                "side": cpr_side,
                "entry": None,
                "target": None,
                "t1": None,
                "sl": None,
                "sl_source": "pricing_oracle",
                "ltp": _num(px.get("mark") or px.get("entry") or ltp) or None,
                "ladder_brief": None,
                "ok": False,
                "engine": eng,
                "expected_dp": px.get("expected_dp"),
                "richness": px.get("richness"),
                "rr": px.get("rr"),
                "alerts": list(px.get("alerts") or []),
                "commentary": px.get("commentary") or "",
                "blocks_entry": True,
                "fvg_lock": fvg_locked,
                "gann_step": None,
                "step_tag": step,
                "gann1": None,
                "gann2": None,
                "gann3": None,
                "gann4": None,
            }
        return {
            "strike": _num(px.get("strike") or strike) or None,
            "side": cpr_side or str(px.get("side") or "").upper(),
            "entry": _num(px.get("entry")),
            "target": _num(px.get("target")),
            "t1": _num(px.get("t1")) or None,
            "sl": _num(px.get("sl")) or None,
            "sl_source": "cpr_fvg_lock" if fvg_locked else "pricing_oracle",
            "ltp": _num(px.get("mark") or px.get("entry") or ltp) or None,
            "ladder_brief": None,
            "ok": True,
            "engine": eng,
            "expected_dp": px.get("expected_dp"),
            "richness": px.get("richness"),
            "rr": px.get("rr"),
            "alerts": list(px.get("alerts") or []),
            "commentary": px.get("commentary") or "",
            "blocks_entry": False,
            "fvg_lock": fvg_locked,
            "gann_step": None,
            "step_tag": step,
            "gann1": None,
            "gann2": None,
            "gann3": None,
            "gann4": None,
        }

    # While FVG-locked, never call pricing_oracle.build_ticket (would chase LTP)
    if fvg_locked:
        return None

    if ltp <= 0:
        return None
    if strike <= 0 and _num(spot) > 0:
        step = 50.0 if _num(spot) < 50000 else 100.0
        strike = round(_num(spot) / step) * step

    life_ticket = life.get("ticket") if isinstance(life.get("ticket"), dict) else {}
    need_pts = _num(life_ticket.get("index_pts")) or 40.0
    delta = _num(life_ticket.get("delta")) or _num((candidate or {}).get("delta")) or 0.5
    try:
        from gann import pricing_oracle
        built = pricing_oracle.build_ticket(
            ltp=ltp,
            need_pts=need_pts,
            delta=delta,
            side=cpr_side,
            strike=strike,
            spot=_num(spot),
            symbol=str(packet.get("symbol") or ""),
        )
    except Exception:
        return None
    if _num(built.get("entry")) <= 0:
        return None
    return {
        "strike": _num(built.get("strike") or strike) or None,
        "side": cpr_side,
        "entry": _num(built.get("entry")),
        "target": _num(built.get("target")) or None,
        "t1": _num(built.get("t1")) or None,
        "sl": _num(built.get("sl")) or None,
        "sl_source": "pricing_oracle",
        "ltp": round(ltp, 2),
        "ladder_brief": None,
        "ok": bool(built.get("available")) and not built.get("blocks_entry"),
        "engine": "cpr_pilot",
        "expected_dp": built.get("expected_dp"),
        "richness": built.get("richness"),
        "rr": built.get("rr"),
        "alerts": list(built.get("alerts") or []),
        "commentary": built.get("commentary") or "",
        "blocks_entry": bool(built.get("blocks_entry")),
        "fvg_lock": False,
        "gann_step": None,
        "step_tag": "pricing" if built.get("available") else "pricing_blocked",
        "gann1": None,
        "gann2": None,
        "gann3": None,
        "gann4": None,
    }


def _scrub_fvg_wait_copy(text: str) -> str:
    """Never show FVG wait language on cockpit — Magnet confirm is VWAP."""
    s = str(text or "")
    if not s:
        return ""
    s = re.sub(
        r"\b(?:need(?:s)?|wait(?:ing)?)\s+(?:1m\s+|5m\s+)?FVG\b",
        "need VWAP agree",
        s,
        flags=re.I,
    )
    s = re.sub(r"\bretest needs\s+(?:1m\s+|5m\s+)?FVG\b", "needs VWAP agree", s, flags=re.I)
    s = re.sub(r"\b(?:1m|5m)\s+FVG\b", "VWAP agree", s, flags=re.I)
    s = re.sub(r"\bFVG\b", "VWAP", s, flags=re.I)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s


def _enrich_cpr_status(life: Dict[str, Any], spot: float) -> str:
    """Intraday status only (magnet / VWAP / trend). Week CPR lives in muted Week meta — never here."""
    status = _scrub_fvg_wait_copy(str(life.get("status_line") or ""))
    active = life.get("active") if isinstance(life.get("active"), dict) else None
    reg = life.get("regime") if isinstance(life.get("regime"), dict) else {}
    trend = str(reg.get("trend_side") or life.get("base_side") or "")
    mr = str(reg.get("mean_reversion_side") or "")
    if active:
        lab = str(active.get("label") or "L")
        L = _num(active.get("price"))
        px = _num(spot)
        rel = ""
        if L > 0 and px > 0:
            if px > L + 5:
                rel = "above"
            elif px < L - 5:
                rel = "below"
            else:
                rel = "at"
        base = _scrub_fvg_wait_copy(str(life.get("status_line") or life.get("trigger") or ""))
        # Drop any week crumbs that leaked into status_line (week = muted meta only)
        base_l = base.lower()
        if (
            base_l.startswith("week ")
            or "above_w" in base_l
            or "below_w" in base_l
            or "inside_w" in base_l
            or base_l.startswith("wait — week")
            or base_l.startswith("wait - week")
        ):
            trig = _scrub_fvg_wait_copy(str(life.get("trigger") or ""))
            base = trig if trig else f"Wait — {rel} {lab}".strip()
        if "no nearby" in base.lower() and L > 0:
            base = f"Wait — {rel} {lab}@{L:.0f}"
            if not life.get("place_ok"):
                if life.get("vwap_ok") is False:
                    base += " · need VWAP agree"
                else:
                    base += " · wait VWAP agree"
        bits = []
        bits.append(base if base else f"{rel} {lab}".strip())
        if life.get("vwap_ok") is False:
            bits.append("need VWAP agree")
        if trend or mr:
            bits.append(f"trend {trend or '—'} / MR {mr or '—'}")
        # Dedupe while preserving order
        seen = set()
        out = []
        for b in bits:
            if b and b not in seen:
                seen.add(b)
                out.append(b)
        return " · ".join(out)
    mags = life.get("magnets") if isinstance(life.get("magnets"), list) else []
    if mags and "no nearby" in status.lower():
        # Should not happen once chase works — still avoid lying
        return "Wait — CPR levels loaded · pick nearest retest"
    return status


def _bias_from_side(side: str) -> str:
    s = str(side or "").upper()
    if s == "CE":
        return "BULLISH"
    if s == "PE":
        return "BEARISH"
    return "NEUTRAL"


def _h1_structure_label(h1: Optional[Dict[str, Any]]) -> str:
    block = h1 if isinstance(h1, dict) else {}
    trend = str(block.get("trend") or "CHOP").upper()
    structure = str(block.get("structure") or "").replace("_", " ").title()
    if trend in ("UP", "DOWN"):
        return trend
    if structure:
        return f"Chop ({structure})"
    return "Chop"


def _session_reason_prefix(
    reason: str,
    session_trend: Optional[Dict[str, Any]],
) -> str:
    r = str(reason or "").strip()
    st = session_trend if isinstance(session_trend, dict) else {}
    label = str(st.get("label") or "").upper()
    if label not in ("BEARISH", "BULLISH") or not r:
        return r
    if "1h chop" not in r.lower():
        return r
    disp = str(st.get("display") or label.title())
    return f"Session {disp} · {r}"


def _setup_score(best: Optional[Dict[str, Any]]) -> int:
    if not best:
        return 0
    raw = _num(best.get("score"))
    # Ranker scores are typically ~0–100 already; clamp.
    if raw <= 1.5:
        raw *= 100.0
    return int(max(0, min(100, round(raw))))


def _confidence_pct(best: Optional[Dict[str, Any]]) -> int:
    if not best:
        return 0
    p = _num(best.get("p_target_mid_est") or best.get("p_target_before_sl_est"))
    if p > 0:
        return int(max(5, min(95, round(p * 100))))
    label = str(best.get("confidence") or "").upper()
    return {"HIGH": 78, "MED": 62, "LOW": 48}.get(label, 50)


def _setup_label(packet: Dict[str, Any], playbook: Optional[Dict[str, Any]]) -> str:
    pb = playbook or {}
    name = str(pb.get("playbook") or packet.get("playbook") or "").upper()
    stage = str(packet.get("cpr_stage") or "").upper()
    quality = str(
        (pb.get("break_quality") or {}).get("quality")
        or packet.get("break_quality")
        or ""
    ).upper()
    parts: List[str] = []
    if stage in ("CONTINUE_TREND",):
        parts.append("Trend")
    elif stage in ("RANGE_EDGE",):
        parts.append("Range edge")
    elif stage in ("SWEEP_REVERSAL",):
        parts.append("Reversal")
    elif stage in ("WATCH_BREAK",):
        parts.append("Level watch")
    if name == "BREAK_CAPTURE":
        parts.append("level break")
    elif name == "FAILED_RECLAIM":
        parts.append("failed bounce")
    elif quality == "EXPANSION":
        parts.append("momentum")
    if not parts:
        bias = _bias_from_side(str(packet.get("side") or ""))
        if bias != "NEUTRAL":
            parts.append(bias.title())
        else:
            parts.append("Setup")
    # unique, title-ish
    seen = []
    for p in parts:
        t = p.strip()
        if t and t.lower() not in {x.lower() for x in seen}:
            seen.append(t)
    return " + ".join(seen[:3])


def _event_level(packet: Dict[str, Any], playbook: Optional[Dict[str, Any]]) -> float:
    pb = playbook or {}
    for src in (
        pb.get("event_price"),
        packet.get("event_price"),
        (packet.get("playbook_detail") or {}).get("event_price"),
    ):
        px = _num(src)
        if px > 0:
            return px
    # CPR event_price often nested
    cpr_stage = packet.get("cpr_stage")
    _ = cpr_stage
    detail = packet.get("playbook_detail") or {}
    px = _num(detail.get("event_price") or packet.get("event_level_price"))
    if px > 0:
        return px
    # Sometimes event_level is a name; event_price on insight structure
    structure = packet.get("structure") or {}
    for key in ("event_price", "oi_support", "oi_resist"):
        block = structure.get(key)
        if isinstance(block, dict):
            px = _num(block.get("price") or block.get("strike"))
            if px > 0:
                return px
        else:
            px = _num(block)
            if px > 0:
                return px
    return 0.0


def build_ticket(
    *,
    symbol: str,
    best: Optional[Dict[str, Any]],
    packet: Optional[Dict[str, Any]] = None,
    recommended_lots: int = 1,
    lot_size: Optional[int] = None,
    frozen: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Premium ticket: entry / target / sl / qty / rr / prob."""
    packet = packet or {}
    active = str(packet.get("active_engine") or "").lower()
    if frozen and frozen.get("entry"):
        ft_eng = str(frozen.get("engine") or "").lower()
        # Sticky ticket from the other engine must not win after a switch
        mismatch = (
            (active == "pricing_native" and ft_eng and ft_eng != "pricing_native")
            or (active == "gann_square" and ft_eng == "pricing_native")
        )
        if not mismatch:
            ticket = dict(frozen)
            # refresh mark only
            if best and _num(best.get("premium")) > 0:
                ticket["mark"] = round(_num(best.get("premium")), 2)
            return ticket

    # Prefer pricing-native ticket when that engine stamped the packet
    pt = packet.get("pricing_ticket") if isinstance(packet.get("pricing_ticket"), dict) else {}
    if (
        active == "pricing_native"
        and bool(pt.get("available"))
        and not pt.get("blocks_entry")
        and _num(pt.get("entry")) > 0
        and _num(pt.get("target")) > _num(pt.get("entry"))
    ):
        sym = str(symbol or packet.get("symbol") or "").upper()
        lots = max(1, int(recommended_lots or pt.get("recommended_lots") or 1))
        ls = int(lot_size or pt.get("lot_size") or LOT_SIZES.get(sym, 1) or 1)
        entry = _num(pt.get("entry"))
        target = _num(pt.get("target"))
        sl = _num(pt.get("sl"))
        if sl <= 0:
            sl = round(max(0.05, entry - _num(pt.get("sl_pts"))), 2)
        risk = max(0.01, entry - sl)
        reward = max(0.0, target - entry)
        mark = _num(best.get("premium")) if best else 0.0
        if mark <= 0:
            mark = _num(pt.get("mark") or entry)
        return {
            "entry": round(entry, 2),
            "target": round(target, 2),
            "t1": round(_num(pt.get("t1")), 2) if _num(pt.get("t1")) > 0 else None,
            "sl": round(sl, 2),
            "qty": lots * ls,
            "recommended_lots": lots,
            "lot_size": ls,
            "rr": round(reward / risk, 2) if risk > 0 else _num(pt.get("rr")),
            "prob_target_pct": _confidence_pct(best) if best else 70,
            "setup_label": pt.get("setup_label") or "Pricing Δ/γ runway",
            "mark": round(mark, 2),
            "target_pts": round(_num(pt.get("target_pts") or (target - entry)), 1),
            "sl_pts": round(_num(pt.get("sl_pts") or (entry - sl)), 1),
            "engine": "pricing_native",
            "expected_dp": pt.get("expected_dp"),
            "richness": pt.get("richness"),
            "alerts": pt.get("alerts") or [],
        }

    if not best or _num(best.get("premium")) <= 0:
        return None

    sym = str(symbol or packet.get("symbol") or "").upper()
    entry = _num(best.get("premium"))
    lo_t, hi_t = strike_ranker.target_band(sym)
    mid_t = _num(packet.get("target_mid"))
    if mid_t <= 0:
        mid_t = (lo_t + hi_t) / 2.0
    sl_loss = _num(best.get("sl_premium_loss") or packet.get("sl_premium_loss"))
    if sl_loss <= 0:
        sl_loss = 0.6 * mid_t

    target = round(entry + mid_t, 2)
    sl = round(max(0.05, entry - sl_loss), 2)
    risk = max(0.01, entry - sl)
    reward = max(0.0, target - entry)
    rr = round(reward / risk, 2) if risk > 0 else 0.0

    lots = max(1, int(recommended_lots or 1))
    ls = int(lot_size or LOT_SIZES.get(sym, 1) or 1)
    qty = lots * ls

    prob = _confidence_pct(best)
    return {
        "entry": round(entry, 2),
        "target": target,
        "sl": sl,
        "qty": qty,
        "recommended_lots": lots,
        "lot_size": ls,
        "rr": rr,
        "prob_target_pct": prob,
        "setup_label": _setup_label(packet, packet.get("playbook_detail")),
        "mark": round(entry, 2),
        "target_pts": round(mid_t, 1),
        "sl_pts": round(sl_loss, 1),
    }


def plain_trigger(
    *,
    packet: Dict[str, Any],
    playbook: Optional[Dict[str, Any]] = None,
    bar_tf: str = "1M",
) -> str:
    """One plain-English waiting/trigger line (1m only — no 5m waits)."""
    # Prefer level-lifecycle trigger when we have an active L / fork phase
    fr = packet.get("frozen_rulebook") if isinstance(packet.get("frozen_rulebook"), dict) else {}
    m1p = packet.get("m1_setup") if isinstance(packet.get("m1_setup"), dict) else {}
    life = fr.get("lifecycle") if isinstance(fr.get("lifecycle"), dict) else None
    if not life and isinstance(m1p.get("frozen_rulebook"), dict):
        life = (m1p.get("frozen_rulebook") or {}).get("lifecycle")
    if isinstance(life, dict) and life.get("trigger") and (
        life.get("active") or str(life.get("phase") or "") in (
            "FORK_WATCH", "APPROACH", "ENTRY_CE", "ENTRY_PE", "IN_TRADE"
        )
    ):
        return str(life.get("trigger"))

    pb = playbook or packet.get("playbook_detail") or {}
    side = str(packet.get("side") or (packet.get("best") or {}).get("side") or pb.get("side") or "").upper()
    mode = str(pb.get("mode") or packet.get("playbook_mode") or "").upper()
    name = str(pb.get("playbook") or packet.get("playbook") or "").upper()
    quality = str((pb.get("break_quality") or {}).get("quality") or packet.get("break_quality") or "").upper()
    level = _event_level(packet, pb)
    if level <= 0:
        level = _num(packet.get("event_price"))
    lvl = _fmt_level(level)
    tf = "1M"

    perm = packet.get("mtf_permission") if isinstance(packet.get("mtf_permission"), dict) else {}
    if not perm and isinstance(packet.get("mtf"), dict):
        mtf = packet["mtf"]
        if isinstance(mtf.get("permission"), dict):
            perm = mtf["permission"]
    if is_sweep_hard_escape(perm):
        if lvl:
            return f"Bounce CE — waiting for {tf} confirm above {lvl}" if str(perm.get("allowed_side") or "").upper() == "CE" and str(perm.get("regime") or "") == "SUPPORT_RECLAIM" else (
                f"Setup — waiting for {tf} confirm near {lvl}"
            )
        regime = str(perm.get("regime") or "").upper()
        if regime == "BE_EXPANSION":
            return f"Outside BE — {tf} continuation"
        if regime == "BE_REVERSE":
            return f"BE reject — waiting for {tf} confirm"
        return f"Bounce CE — waiting for {tf} confirm"

    if name == "SWEEP_WATCH" or quality == "SWEEP":
        if lvl:
            return f"Stand down — fake break / absorption at {lvl}"
        return "Stand down — fake break / absorption"

    # Already through L → never say "wait for close above"
    spot = _num(packet.get("spot") or packet.get("index_spot"))
    if mode == "PREBREAK" or (name == "BREAK_CAPTURE" and not pb.get("enter_ok")):
        if side == "CE" and lvl and spot > 0 and level > 0 and spot >= level + 5:
            return f"Break through {lvl} — entry open"
        if side == "PE" and lvl and spot > 0 and level > 0 and spot <= level - 5:
            return f"Break through {lvl} — entry open"
        if side == "CE" and lvl:
            return f"Waiting for {tf} close above {lvl}"
        if side == "PE" and lvl:
            return f"Waiting for {tf} close below {lvl}"
        if side == "CE":
            return f"Waiting for {tf} close above resistance"
        if side == "PE":
            return f"Waiting for {tf} close below support"
        return f"Waiting for {tf} level confirmation"

    if name == "FAILED_RECLAIM":
        if side == "CE" and lvl:
            return f"Waiting for failed bounce back above {lvl}"
        if side == "PE" and lvl:
            return f"Waiting for failed bounce back under {lvl}"
        return "Waiting for failed bounce confirmation"

    if quality == "EXPANSION" and pb.get("enter_ok"):
        if lvl:
            return f"Break confirmed at {lvl}"
        return "Break confirmed — conditions aligned"

    timing = str(packet.get("timing") or "").upper()
    if timing in ("ARMED",):
        if side == "CE" and lvl and spot > 0 and level > 0 and spot >= level + 5:
            return f"Break through {lvl} — entry open"
        if side == "PE" and lvl and spot > 0 and level > 0 and spot <= level - 5:
            return f"Break through {lvl} — entry open"
        if side == "CE" and lvl:
            return f"At {lvl} — wait 1m hold or break"
        if side == "PE" and lvl:
            return f"At {lvl} — wait 1m hold or break"
        return f"Waiting for {tf} hold or break at level"

    if timing in ("COOLDOWN",):
        left = packet.get("cooldown_bars_left")
        if left:
            return f"Cooldown — {left} bar(s) left"
        return "Cooldown — next setup soon"

    if side in ("CE", "PE") and lvl:
        return f"At {lvl} — wait 1m hold or break"

    if side in ("CE", "PE"):
        return "Setup developing — waiting for 1m trigger"
    return "Mapping levels — no entry side yet"


def plain_reason(
    *,
    packet: Dict[str, Any],
    playbook: Optional[Dict[str, Any]] = None,
) -> str:
    """NO TRADE reason in plain English."""
    pb = playbook or packet.get("playbook_detail") or {}
    name = str(pb.get("playbook") or packet.get("playbook") or "").upper()
    stage = str(packet.get("cpr_stage") or "").upper()
    conflict = pb.get("conflict") or {}
    aborts = list(pb.get("abort_reasons") or [])
    best = packet.get("best") or {}
    score = _setup_score(best if isinstance(best, dict) else None)
    quality = str((pb.get("break_quality") or {}).get("quality") or packet.get("break_quality") or "").upper()
    level = _event_level(packet, pb)
    lvl = _fmt_level(level)

    if conflict.get("veto"):
        reasons = [str(r) for r in (conflict.get("reasons") or []) if r]
        # Sanitize jargon in conflict reasons
        cleaned = []
        for r in reasons:
            low = r.lower()
            if "conflict" in low or "lead" in low or "tape" in low or "vwap" in low or "premium" in low:
                cleaned.append("CE/PE tape conflict")
            else:
                cleaned.append(_sanitize(r))
        if cleaned:
            return cleaned[0]
        return "CE/PE tape conflict"

    perm = packet.get("mtf_permission") if isinstance(packet.get("mtf_permission"), dict) else {}
    if not perm and isinstance(packet.get("mtf"), dict):
        mtf = packet["mtf"]
        if isinstance(mtf.get("permission"), dict):
            perm = mtf["permission"]
    if is_sweep_hard_escape(perm):
        return str(perm.get("reason") or "BE / reclaim setup")

    if name == "SWEEP_WATCH" or quality == "SWEEP":
        if lvl:
            return f"Fake break / absorption at {lvl} — do not chase"
        return "Fake break / absorption — do not chase"

    if stage in ("NO_TRADE", "SIT_OUT", "IDLE"):
        return "Market state poor for new entries"

    if str(packet.get("timing") or "").upper() in ("ABORT",):
        if aborts:
            return _sanitize(str(aborts[0]))
        return "Setup aborted — stand down"

    if best and str(best.get("fit") or "") == "Hard" and not pb.get("arm"):
        return "Insufficient expected move for target"

    if score and score < _SETUP_SCORE_FLOOR and str(packet.get("side") or ""):
        return f"Setup score {score}/100 too weak"

    if aborts:
        return _sanitize(str(aborts[0]))

    if not packet.get("side") and not best:
        return "No clear directional bias"

    return "Conditions not aligned for entry"


def _sanitize(text: str) -> str:
    t = str(text or "")
    repl = {
        "break quality SWEEP — no chase breakdown/breakout": "Fake break — do not chase",
        "break quality MIXED — no ENTER yet": "Break unclear — wait for confirmation",
        "break quality EXPANSION": "Break with momentum",
        "impulse window dead": "Move already spent — too late to chase",
        "waiting failed reclaim print": "Waiting for failed bounce",
        "SWEEP": "fake break",
        "EXPANSION": "momentum",
        "PREBREAK": "near level",
        "coil": "near level",
        "breach": "close beyond level",
    }
    low = t.lower()
    for k, v in repl.items():
        if k.lower() in low:
            return v
    # strip known codes
    out = t
    for bad in ("BREAK_CAPTURE", "FAILED_RECLAIM", "SWEEP_WATCH", "PREBREAK", "IMPULSE"):
        out = out.replace(bad, "").replace(bad.replace("_", " "), "")
    out = " ".join(out.split()).strip(" —·|-")
    return out or "Stand down"


def contains_forbidden(text: str) -> bool:
    low = str(text or "").lower()
    return any(tok in low for tok in _FORBIDDEN)


def is_support_reclaim_escape(perm: Optional[Dict[str, Any]]) -> bool:
    """True when MTF unlocked bounce CE — sweep must not hard-block ARMED/BUY."""
    if not isinstance(perm, dict) or not perm.get("setup_valid"):
        return False
    regime = str(perm.get("regime") or "").upper()
    phase = str(perm.get("phase") or "").upper()
    allowed = str(perm.get("allowed_side") or "").upper()
    return allowed == "CE" and (regime == "SUPPORT_RECLAIM" or phase == "BOUNCE_CE")


def is_be_rule_escape(perm: Optional[Dict[str, Any]]) -> bool:
    """YES B/C — BE reverse or expansion may escape SWEEP_WATCH hard NO_TRADE."""
    if not isinstance(perm, dict) or not perm.get("setup_valid"):
        return False
    regime = str(perm.get("regime") or "").upper()
    allowed = str(perm.get("allowed_side") or "").upper()
    return allowed in ("CE", "PE") and regime in ("BE_EXPANSION", "BE_REVERSE")


def is_sweep_hard_escape(perm: Optional[Dict[str, Any]]) -> bool:
    return is_support_reclaim_escape(perm) or is_be_rule_escape(perm)


def _live_conf_pct(packet: Dict[str, Any]) -> int:
    raw = _num(packet.get("live_confidence_pct"))
    if raw > 0:
        return int(raw)
    detail = packet.get("live_confidence") if isinstance(packet.get("live_confidence"), dict) else {}
    return int(_num(detail.get("live_confidence_pct")))


def _cpr_lifecycle(packet: Dict[str, Any]) -> Dict[str, Any]:
    fr = packet.get("frozen_rulebook") if isinstance(packet.get("frozen_rulebook"), dict) else {}
    life = fr.get("lifecycle") if isinstance(fr.get("lifecycle"), dict) else {}
    if life:
        return life
    m1 = packet.get("m1_setup") if isinstance(packet.get("m1_setup"), dict) else {}
    m1fr = m1.get("frozen_rulebook") if isinstance(m1.get("frozen_rulebook"), dict) else {}
    life2 = m1fr.get("lifecycle") if isinstance(m1fr.get("lifecycle"), dict) else {}
    return life2 if isinstance(life2, dict) else {}


def resolve_state(
    packet: Dict[str, Any],
    *,
    open_position: Optional[Dict[str, Any]] = None,
    signal_event: Optional[Dict[str, Any]] = None,
) -> str:
    if open_position:
        return "IN_TRADE"

    # CPR pilot: BUY only when lifecycle/frozen place_ok (no Gann square_ok path).
    # place_ok wins over timing ABORT — stale MTF abort must not kill a CPR entry.
    life = _cpr_lifecycle(packet)
    fr = packet.get("frozen_rulebook") if isinstance(packet.get("frozen_rulebook"), dict) else {}
    m1 = packet.get("m1_setup") if isinstance(packet.get("m1_setup"), dict) else {}
    m1fr = m1.get("frozen_rulebook") if isinstance(m1.get("frozen_rulebook"), dict) else {}
    place_ok = fr.get("place_ok")
    if place_ok is None:
        place_ok = life.get("place_ok")
    if place_ok is None:
        place_ok = m1fr.get("place_ok")
    cpr_side = str(
        life.get("side")
        or fr.get("entry_side")
        or m1fr.get("entry_side")
        or ""
    ).upper()
    timing = str(packet.get("timing") or "").upper().replace("_", " ")
    when = str(packet.get("when_state") or "").upper()
    if place_ok is True and cpr_side in ("CE", "PE"):
        # Sticky signal_event keeps BUY even if live conf dips (still CPR-gated)
        if signal_event and signal_event.get("active"):
            return "BUY"
        live = _live_conf_pct(packet)
        if live > 0 and live < live_conf_min() and not (signal_event and signal_event.get("active")):
            return "WAITING"
        return "BUY"

    # CPR-only: never ARMED/BUY from Gann square_scalp / move_bubble.
    # WAITING when lifecycle has an active magnet but not place_ok yet.
    if life.get("active") and place_ok is not True:
        return "WAITING"
    if (timing == "ENTER" or when == "TRIGGERED") and place_ok is True:
        live = _live_conf_pct(packet)
        if live > 0 and live < live_conf_min():
            return "WAITING"
        return "BUY"
    mtf = packet.get("mtf") if isinstance(packet.get("mtf"), dict) else {}
    perm = packet.get("mtf_permission") if isinstance(packet.get("mtf_permission"), dict) else {}
    if not perm and isinstance(mtf.get("permission"), dict):
        perm = mtf["permission"]
    micro = packet.get("micro") if isinstance(packet.get("micro"), dict) else {}

    pb = packet.get("playbook_detail") or {}
    name = str(pb.get("playbook") or packet.get("playbook") or "").upper()
    stage = str(packet.get("cpr_stage") or "").upper()
    conflict = bool((pb.get("conflict") or {}).get("veto"))
    quality = str((pb.get("break_quality") or {}).get("quality") or packet.get("break_quality") or "").upper()
    best = packet.get("best") if isinstance(packet.get("best"), dict) else None
    score = int(_num(packet.get("setup_score") or perm.get("setup_score") or _setup_score(best)))
    reclaim = is_sweep_hard_escape(perm)

    # ABORT only when CPR has not authorized entry
    if timing == "ABORT":
        return "NO_TRADE"
    if stage in ("NO_TRADE", "SIT_OUT"):
        return "NO_TRADE"
    # Sweep blocks chase of the fake break — not BE expansion / reverse / support reclaim
    if (name == "SWEEP_WATCH" or quality == "SWEEP") and not reclaim:
        return "NO_TRADE"
    if conflict and not reclaim:
        return "NO_TRADE"

    regime = str(perm.get("regime") or "").upper()
    waiting_micro = bool(perm.get("waiting_for_micro"))
    phase = str(perm.get("phase") or "").upper()
    if mtf.get("available") or perm:
        if not perm.get("setup_valid"):
            # Soft micro disagreement — keep WAITING with structure candidate (not dead NO_TRADE)
            if waiting_micro or phase == "WAIT_MICRO":
                if timing == "ARMED" or when == "ARMED":
                    return "WAITING"
                return "WAITING"
            if regime in ("BLOCKED", "CHOP", "RANGE_BIAS", "COUNTER"):
                return "NO_TRADE"
            if str(micro.get("state") or "").upper() == "MICRO_CHOP":
                return "NO_TRADE"
            # preferred side but not armed yet
            if timing == "ARMED" or when == "ARMED":
                return "WAITING"
            return "NO_TRADE" if regime else "WAITING"
        # setup_valid (includes SUPPORT_RECLAIM CE)
        if timing == "ARMED" or when == "ARMED":
            return "ARMED"
        return "ARMED" if best else "WAITING"

    if best and str(best.get("fit")) == "Hard" and not pb.get("arm") and not pb.get("enter_ok"):
        return "NO_TRADE"
    if score and score < _SETUP_SCORE_FLOOR and stage in ("IDLE", "SCAN_LEVEL") and not pb.get("arm"):
        return "NO_TRADE"
    if timing == "ARMED" or when == "ARMED":
        return "ARMED"
    return "WAITING"


def build_position_block(
    open_position: Dict[str, Any],
    *,
    ticket: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    entry = _num(open_position.get("entry_ltp") or open_position.get("entry") or open_position.get("avg_price"))
    mark = _num(open_position.get("current_ltp") or open_position.get("mark") or entry)
    side = str(open_position.get("option_type") or open_position.get("side") or "").upper()
    strike = _num(open_position.get("strike"))
    # Prefer explicit qty from broker/local; else lot_size (= total units). Never lot*num_lots.
    explicit_qty = int(_num(open_position.get("qty"), 0) or 0)
    lot_size = int(_num(open_position.get("lot_size"), 0) or 0)
    num_lots = int(_num(open_position.get("num_lots"), 1) or 1)
    sym = str(open_position.get("symbol") or "").upper()
    if explicit_qty > 0:
        qty = explicit_qty
    elif lot_size > 0:
        qty = lot_size
    else:
        qty = max(1, num_lots) * int(LOT_SIZES.get(sym, 1) or 1)
    pnl_pt = round(mark - entry, 2) if entry > 0 else 0.0
    # Broker/synced pnl is authoritative — never invent from mark−entry when present
    pnl_source = str(open_position.get("pnl_source") or "").lower()
    if open_position.get("pnl") is not None:
        try:
            pnl = round(float(open_position.get("pnl")), 2)
            if qty > 0 and (pnl_source == "dhan" or entry <= 0):
                pnl_pt = round(pnl / qty, 2)
        except (TypeError, ValueError):
            pnl = round(pnl_pt * qty, 2) if qty else pnl_pt
    else:
        pnl = round(pnl_pt * qty, 2) if qty else pnl_pt

    # Only show SL/target if the user/broker risk layer set them — never invent
    sl = _num(open_position.get("sl") or open_position.get("sl_price"))
    target = _num(open_position.get("target") or open_position.get("target_price"))
    from_dhan = pnl_source == "dhan" or str(open_position.get("source") or "").lower() == "dhan"
    trade_mode = str(
        open_position.get("trade_mode") or open_position.get("mode") or ("live" if from_dhan else "paper")
    ).lower()
    if trade_mode not in ("paper", "live"):
        trade_mode = "live" if from_dhan else "paper"

    # Broker-style unrealized: (LTP − avg) × qty when local; Dhan uPnL when provided
    if not from_dhan and entry > 0 and qty > 0:
        pnl = round((mark - entry) * qty, 2)
        pnl_pt = round(mark - entry, 2)

    sl_valid = sl > 0 and (entry <= 0 or sl < entry)
    tgt_valid = target > 0 and (entry <= 0 or target > entry)

    status = "Open"
    if tgt_valid and mark >= target:
        status = "Near target"
    elif sl_valid and mark <= sl:
        status = "Near stop"
    elif pnl_pt > 0:
        status = "In profit"
    elif pnl_pt < 0:
        status = "In drawdown"

    return {
        "id": open_position.get("id"),
        "symbol": open_position.get("symbol"),
        "strike": strike,
        "side": side,
        "entry": round(entry, 2) if entry else None,
        "avg": round(entry, 2) if entry else None,
        "mark": round(mark, 2) if mark else None,
        "pnl": pnl,
        "pnl_pts": pnl_pt,
        "pnl_source": pnl_source or ("dhan" if from_dhan else "local"),
        "source": "dhan" if from_dhan else (open_position.get("source") or "local"),
        "trading_symbol": open_position.get("trading_symbol"),
        "product": open_position.get("product"),
        "realized_pnl": open_position.get("realized_pnl"),
        "sl": round(sl, 2) if sl > 0 else None,
        "target": round(target, 2) if target > 0 else None,
        "qty": qty,
        "num_lots": num_lots,
        "status": status,
        "trade_mode": trade_mode,
    }


def project(
    packet: Dict[str, Any],
    *,
    open_position: Optional[Dict[str, Any]] = None,
    signal_event: Optional[Dict[str, Any]] = None,
    spot: float = 0.0,
    bar_tf: str = "1M",
    clock: Optional[str] = None,
    recommended_lots: int = 1,
    lot_size: Optional[int] = None,
    position_advice: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Project live_signal packet → cockpit DTO for the strip."""
    packet = packet or {}
    pb = packet.get("playbook_detail") if isinstance(packet.get("playbook_detail"), dict) else {}
    best = packet.get("best") if isinstance(packet.get("best"), dict) else None
    sym = str(packet.get("symbol") or "").upper()
    side = str(
        (signal_event or {}).get("side")
        or (best or {}).get("side")
        or packet.get("side")
        or pb.get("side")
        or ""
    ).upper()
    if side not in ("CE", "PE"):
        side = ""

    state = resolve_state(packet, open_position=open_position, signal_event=signal_event)
    m1_gate = packet.get("m1_setup") if isinstance(packet.get("m1_setup"), dict) else {}
    place_ok = m1_gate.get("place_ok")
    if place_ok is None:
        fr0 = packet.get("frozen_rulebook") if isinstance(packet.get("frozen_rulebook"), dict) else {}
        place_ok = fr0.get("place_ok")
    if state == "BUY" and place_ok is False and not open_position:
        state = "WAITING"
    advice = position_advice if isinstance(position_advice, dict) else None
    if not advice and isinstance(packet.get("position_advice"), dict):
        advice = packet["position_advice"]

    mtf = packet.get("mtf") if isinstance(packet.get("mtf"), dict) else {}
    perm = packet.get("mtf_permission") if isinstance(packet.get("mtf_permission"), dict) else {}
    if not perm and isinstance(mtf.get("permission"), dict):
        perm = mtf["permission"]
    micro = packet.get("micro") if isinstance(packet.get("micro"), dict) else {}
    h1_block = mtf.get("h1") if isinstance(mtf.get("h1"), dict) else {}
    session_trend = (
        packet.get("session_trend")
        if isinstance(packet.get("session_trend"), dict)
        else mtf.get("session_trend")
    )
    h1_structure = _h1_structure_label(h1_block)

    active_eng = str(packet.get("active_engine") or "").lower()
    frozen_ticket = None
    if signal_event and isinstance(signal_event.get("ticket"), dict):
        ft = signal_event["ticket"]
        ft_eng = str(ft.get("engine") or "").lower()
        # Ignore sticky ticket from the other engine after a switch
        if active_eng == "pricing_native" and ft_eng and ft_eng != "pricing_native":
            frozen_ticket = None
        elif active_eng == "gann_square" and ft_eng == "pricing_native":
            frozen_ticket = None
        else:
            frozen_ticket = ft

    ticket = build_ticket(
        symbol=sym,
        best=best,
        packet=packet,
        recommended_lots=recommended_lots,
        lot_size=lot_size,
        frozen=frozen_ticket if state in ("BUY", "ARMED") else None,
    )
    # Overlay active-engine plan onto cockpit ticket (pricing Δ/γ or Gann E→T).
    # Skip live reprice when FVG lock freezes E/T/SL (mark only).
    sq = packet.get("square_scalp") if isinstance(packet.get("square_scalp"), dict) else {}
    plan = sq.get("premium_plan") if isinstance(sq.get("premium_plan"), dict) else {}
    px_live = packet.get("pricing_ticket") if isinstance(packet.get("pricing_ticket"), dict) else {}
    fvg_lock = packet.get("cpr_fvg_lock") if isinstance(packet.get("cpr_fvg_lock"), dict) else {}
    fvg_locked = bool(fvg_lock.get("active") or px_live.get("fvg_lock"))
    use_px_overlay = (
        not fvg_locked
        and active_eng == "pricing_native"
        and bool(px_live.get("available"))
        and _num(px_live.get("entry")) > 0
        and _num(px_live.get("target")) > _num(px_live.get("entry"))
        and not px_live.get("blocks_entry")
    )
    if fvg_locked and state in ("BUY", "ARMED", "WAITING") and _num(px_live.get("entry")) > 0:
        if ticket is None:
            ticket = {}
        ticket = dict(ticket)
        entry = _num(px_live.get("entry"))
        target = _num(px_live.get("target"))
        sl = _num(px_live.get("sl"))
        mark = _num(px_live.get("mark") or entry)
        ticket["entry"] = entry
        ticket["mark"] = mark
        if target > 0:
            ticket["target"] = target
            ticket["target_pts"] = round(max(0.0, target - entry), 2)
        if sl > 0:
            ticket["sl"] = sl
            ticket["sl_pts"] = round(max(0.0, entry - sl), 2)
        if _num(px_live.get("t1")) > 0:
            ticket["t1"] = round(_num(px_live.get("t1")), 2)
        ticket["setup_label"] = px_live.get("setup_label") or "CPR FVG lock"
        ticket["engine"] = "cpr_fvg_lock"
        ticket["fvg_lock"] = True
        if entry > 0 and sl > 0 and target > entry and not ticket.get("rr"):
            risk = max(entry - sl, 0.01)
            ticket["rr"] = round((target - entry) / risk, 2)
    elif state in ("BUY", "ARMED") and (
        use_px_overlay or plan.get("entry") or sq.get("entry")
    ):
        if use_px_overlay:
            entry = _num(px_live.get("entry"))
            target = _num(px_live.get("target"))
            sl = _num(px_live.get("sl"))
            mark = _num(px_live.get("mark") or entry)
            label = px_live.get("setup_label") or "Pricing Δ/γ runway"
            eng_tag = "pricing_native"
        else:
            entry = _num(plan.get("entry") or sq.get("entry"))
            target = _num(plan.get("target") or sq.get("target"))
            sl = _num(plan.get("sl") or sq.get("sl"))
            mark = _num(plan.get("ltp") or entry)
            step = str(plan.get("step_tag") or sq.get("step_tag") or "")
            if step == "pricing" or str(plan.get("engine") or sq.get("engine") or "") == "pricing_native":
                label = plan.get("setup_label") or "Pricing Δ/γ runway"
                eng_tag = "pricing_native"
            else:
                label = "Square scalp E→T"
                eng_tag = "gann_square"
        if ticket is None:
            ticket = {}
        ticket = dict(ticket)
        if entry > 0:
            ticket["entry"] = entry
            ticket["mark"] = mark
        if target > 0:
            ticket["target"] = target
            ticket["target_pts"] = round(max(0.0, target - entry), 2)
        if sl > 0:
            ticket["sl"] = sl
            ticket["sl_pts"] = round(max(0.0, entry - sl), 2)
        if use_px_overlay and _num(px_live.get("t1")) > 0:
            ticket["t1"] = round(_num(px_live.get("t1")), 2)
        ticket["setup_label"] = label
        ticket["engine"] = eng_tag
        if use_px_overlay:
            ticket["expected_dp"] = px_live.get("expected_dp")
            ticket["richness"] = px_live.get("richness")
            ticket["alerts"] = list(px_live.get("alerts") or [])
            if _num(px_live.get("rr")) > 0:
                ticket["rr"] = _num(px_live.get("rr"))
        if entry > 0 and sl > 0 and target > entry and not ticket.get("rr"):
            risk = max(entry - sl, 0.01)
            ticket["rr"] = round((target - entry) / risk, 2)
    candidate = None
    if state == "IN_TRADE" and open_position:
        candidate = {
            "strike": _num(open_position.get("strike")),
            "side": str(open_position.get("option_type") or open_position.get("side") or "").upper(),
            "premium": _num(open_position.get("current_ltp") or open_position.get("entry_ltp")),
        }
    elif signal_event and state == "BUY" and frozen_ticket is not None:
        candidate = {
            "strike": _num(signal_event.get("strike") or (best or {}).get("strike")),
            "side": str(signal_event.get("side") or side).upper(),
            "premium": _num((signal_event.get("ticket") or {}).get("entry") or (best or {}).get("premium")),
        }
    elif best:
        candidate = {
            "strike": _num(best.get("strike")),
            "side": str(best.get("side") or side).upper(),
            "premium": _num(best.get("premium")),
        }
    # Prefer active-engine strike/side on bubble path
    sq0 = packet.get("square_scalp") if isinstance(packet.get("square_scalp"), dict) else {}
    plan0 = sq0.get("premium_plan") if isinstance(sq0.get("premium_plan"), dict) else {}
    px0 = packet.get("pricing_ticket") if isinstance(packet.get("pricing_ticket"), dict) else {}
    if state in ("BUY", "ARMED") and active_eng == "pricing_native" and (
        px0.get("strike") or plan0.get("strike") or sq0.get("strike")
    ):
        candidate = {
            "strike": _num(px0.get("strike") or plan0.get("strike") or sq0.get("strike")),
            "side": str(px0.get("side") or plan0.get("side") or sq0.get("side") or side).upper(),
            "premium": _num(
                px0.get("mark") or plan0.get("ltp") or plan0.get("entry")
                or (candidate or {}).get("premium")
            ),
        }
    elif state in ("BUY", "ARMED") and (plan0.get("strike") or sq0.get("strike")):
        candidate = {
            "strike": _num(plan0.get("strike") or sq0.get("strike")),
            "side": str(plan0.get("side") or sq0.get("side") or side).upper(),
            "premium": _num(plan0.get("ltp") or plan0.get("entry") or (candidate or {}).get("premium")),
        }
    bias = _bias_from_side(
        str((candidate or {}).get("side") or side)
        if state != "IN_TRADE"
        else str((candidate or {}).get("side") or "")
    )

    setup_score = int(_num(packet.get("setup_score") or perm.get("setup_score") or _setup_score(best)))
    # Conf = regime-aware live confidence when present; else ranker / setup fallback
    live_detail = packet.get("live_confidence") if isinstance(packet.get("live_confidence"), dict) else {}
    live_conf = int(_num(packet.get("live_confidence_pct") or live_detail.get("live_confidence_pct")))
    if live_conf > 0:
        confidence_pct = live_conf
    else:
        ranker_conf = _confidence_pct(best) if best else 0
        confidence_pct = ranker_conf if ranker_conf > 0 else setup_score
    regime_mult = _num(live_detail.get("regime_mult"), 1.0) if live_detail else None

    micro_label = str(micro.get("label") or "").upper()
    micro_state = str(micro.get("state") or "").upper()
    micro_strength = int(_num(micro.get("strength")))
    if not micro_label and micro_state:
        micro_label = micro_state.replace("MICRO_", "")

    trigger = plain_trigger(packet=packet, playbook=pb, bar_tf=bar_tf or "1M")
    if state == "ARMED":
        trigger = trigger or "At level — wait 1m hold or break"
    reason = ""
    phase = str(perm.get("phase") or "").upper()
    timing_u = str(packet.get("timing") or "").upper().replace("_", " ")
    when_u = str(packet.get("when_state") or "").upper()
    if state == "NO_TRADE":
        reason = str(perm.get("reason") or "") or plain_reason(packet=packet, playbook=pb)
    elif (
        state == "WAITING"
        and live_conf > 0
        and live_conf < live_conf_min()
        and (timing_u == "ENTER" or when_u == "TRIGGERED")
        and not (signal_event and signal_event.get("active"))
    ):
        reason = f"Live confidence {live_conf}% below {int(live_conf_min())}% floor"
        trigger = trigger or "Waiting for higher-confidence regime alignment"
    elif state == "WAITING" and perm.get("waiting_for_micro"):
        side_lbl = str(perm.get("structure_side") or candidate and candidate.get("side") or "").upper()
        reason = str(perm.get("reason") or "Waiting for micro flow to agree")
        trigger = f"Structure {side_lbl or 'ok'} · blocked by micro — wait for turn"
    elif state in ("WAITING", "ARMED") and phase == "BOUNCE_CE":
        reason = str(perm.get("reason") or "Support reclaim CE")
        trigger = trigger or "Bounce CE — wait for 1m confirm"
    elif state in ("WAITING", "ARMED") and phase.startswith("EXPAND"):
        reason = str(perm.get("reason") or "BE expansion")
        trigger = trigger or "Outside BE — continuation"
    elif state in ("WAITING", "ARMED") and phase.startswith("REVERSE"):
        reason = str(perm.get("reason") or "BE reverse")
        trigger = trigger or "Reject from BE — wait for 1m confirm"
    elif state in ("WAITING", "ARMED") and phase.startswith("TRAVEL"):
        reason = str(perm.get("reason") or "Travel into BE")
        trigger = trigger or "Approaching BE — wait for touch / reverse"
    elif state == "ARMED" and phase == "BOUNCE_CE":
        trigger = "Support reclaim — waiting for 1m CE trigger"

    if reason and state in ("NO_TRADE", "WAITING"):
        reason = _session_reason_prefix(reason, session_trend)

    if state == "BUY" and candidate and candidate.get("strike"):
        title = f"BUY {sym} {_fmt_level(candidate['strike'])} {candidate.get('side') or side}"
    elif state == "ARMED":
        if phase == "BOUNCE_CE":
            title = "ARMED — Bounce CE"
        elif phase.startswith("EXPAND"):
            title = f"ARMED — Expand {phase[-2:]}"
        elif phase.startswith("REVERSE"):
            title = f"ARMED — Reverse {phase[-2:]}"
        else:
            title = f"ARMED — {bias}" if bias != "NEUTRAL" else "ARMED"
    elif state == "NO_TRADE":
        title = "NO TRADE"
    elif state == "IN_TRADE":
        title = "IN TRADE"
    else:
        if phase.startswith("TRAVEL"):
            title = f"WAITING — travel {phase[-2:]}"
        elif perm.get("waiting_for_micro"):
            title = "WAITING — micro"
        elif phase == "BOUNCE_CE":
            title = "WAITING — bounce CE"
        elif phase.startswith("REVERSE"):
            title = f"WAITING — reverse {phase[-2:]}"
        else:
            title = "WAITING"

    market_state = str(packet.get("cpr_stage") or "").replace("_", " ").title() or "—"
    # market_state finalized after position block
    _be_market = None
    if phase.startswith("EXPAND"):
        _be_market = "BE Expansion"
    elif phase.startswith("REVERSE"):
        _be_market = "BE Reverse"
    elif phase.startswith("TRAVEL"):
        _be_market = "BE Travel"
    elif phase == "BOUNCE_CE":
        _be_market = "Support Reclaim"

    position = None
    advice_line = ""
    if state == "IN_TRADE" and open_position:
        pos_best = {
            "premium": _num(open_position.get("entry_ltp") or open_position.get("entry")),
            "sl_premium_loss": _num((ticket or {}).get("sl_pts") or packet.get("sl_premium_loss")),
            "p_target_mid_est": (best or {}).get("p_target_mid_est"),
            "confidence": (best or {}).get("confidence"),
            "score": (best or {}).get("score"),
        }
        if not ticket and pos_best["premium"] > 0:
            ticket = build_ticket(
                symbol=sym,
                best=pos_best,
                packet=packet,
                recommended_lots=int(_num(open_position.get("num_lots"), 1) or 1),
                lot_size=int(_num(open_position.get("lot_size"), LOT_SIZES.get(sym, 1)) or 1),
            )
        position = build_position_block(open_position, ticket=ticket)
        if advice:
            label = str(advice.get("label") or "").strip()
            headline = str(advice.get("headline") or "").strip()
            action = str(advice.get("action") or "").upper()
            side_a = str(advice.get("side") or "").upper()
            if not label and action in ("HOLD", "EXIT"):
                label = f"{action} {side_a}".strip()
            advice_line = label or headline
            if label and headline and headline.lower() not in label.lower():
                # Prefer short label; headline often repeats HOLD/EXIT
                short = headline
                if len(short) > 72:
                    short = short[:69] + "…"
                advice_line = f"{label} — {short}" if label != headline else label
            elif headline and not label:
                advice_line = headline[:96] + ("…" if len(headline) > 96 else "")
            if advice and not advice.get("label") and label:
                advice = {**advice, "label": label}
            if advice_line:
                advice = {**(advice or {}), "line": advice_line}

    if _be_market:
        market_state = _be_market
    elif perm.get("waiting_for_micro"):
        market_state = f"{market_state} · Micro wait".strip(" ·")
    cockpit = {
        "state": state,
        "title": title,
        "bias": bias,
        "candidate": candidate,
        "setup_score": setup_score,
        "confidence_pct": confidence_pct,  # regime-aware live confidence when attached
        "regime_mult": round(regime_mult, 3) if regime_mult is not None else None,
        "live_confidence": live_detail or None,
        "trigger": trigger if state in ("WAITING", "ARMED") else "",
        "reason": reason if state in ("NO_TRADE", "WAITING") else "",
        "phase": phase or None,
        "ticket": ticket if state in ("BUY", "WAITING", "ARMED") else (ticket if state == "IN_TRADE" else None),
        "position": position,
        "position_advice": advice if state == "IN_TRADE" and advice else None,
        "micro": {
            "state": micro_state,
            "label": micro_label,
            "strength": micro_strength,
        } if micro else None,
        "spot": round(_num(spot), 2) if spot else None,
        "bar_tf": bar_tf,
        "clock": clock,
        "symbol": sym,
        "feed": packet.get("feed") or "LIVE",
        "market_state": market_state,
        "session_trend": session_trend if isinstance(session_trend, dict) else None,
        "h1_structure": h1_structure,
        "funds": packet.get("funds") if isinstance(packet.get("funds"), dict) else None,
        "a_zone": {
            "phase": (packet.get("a_zone") or {}).get("phase"),
            "buy_ok": (packet.get("a_zone") or {}).get("buy_ok"),
            "reason": (packet.get("a_zone") or {}).get("reason"),
            "h1_trend": ((packet.get("a_zone") or {}).get("h1_trend") or {}).get("trend"),
            "active_zone": (packet.get("a_zone") or {}).get("active_zone"),
            "support_zone": (packet.get("a_zone") or {}).get("support_zone"),
            "resistance_zone": (packet.get("a_zone") or {}).get("resistance_zone"),
            "stack": ((packet.get("a_zone") or {}).get("ladder") or {}).get("stack"),
            "edge_score": (packet.get("a_zone") or {}).get("edge_score"),
            "phase_detail": (packet.get("a_zone") or {}).get("phase_detail"),
            "ticket": (packet.get("a_zone") or {}).get("ticket")
                or packet.get("a_zone_ticket"),
            "setup_valid": (packet.get("a_zone") or {}).get("setup_valid"),
            "available": (packet.get("a_zone") or {}).get("available"),
        } if isinstance(packet.get("a_zone"), dict) else None,
        "bubble": {
            "status": "IDLE",
            "room_pts": 0,
            "need_pts": 0,
            "quality": "NONE",
            "mins_left": 0,
            "side": side or "",
            "phase": "",
            "active": False,
            "reason": "waiting",
        },
        "premium_plan": None,
    }

    bub = packet.get("move_bubble") if isinstance(packet.get("move_bubble"), dict) else {}
    sq = packet.get("square_scalp") if isinstance(packet.get("square_scalp"), dict) else {}
    plan = sq.get("premium_plan") if isinstance(sq.get("premium_plan"), dict) else {}
    if bub:
        cockpit["bubble"] = {
            "status": str(bub.get("status") or ("ACTIVE" if bub.get("active") else "IDLE")).upper(),
            "room_pts": round(_num(bub.get("room_pts")), 1),
            "need_pts": round(_num(bub.get("need_pts")), 1),
            "quality": str(bub.get("quality") or "NONE").upper(),
            "mins_left": round(_num(bub.get("mins_left")), 1),
            "side": str(bub.get("side") or plan.get("side") or side or "").upper(),
            "phase": str(bub.get("phase") or "").upper(),
            "location": str(bub.get("location") or sq.get("location") or ""),
            "active": bool(bub.get("active")),
            "reason": bub.get("reason") or "waiting",
        }
    shift = packet.get("azone_shift") if isinstance(packet.get("azone_shift"), dict) else None
    if shift:
        act = shift.get("active") if isinstance(shift.get("active"), dict) else {}
        cockpit["azone_shift"] = {
            "direction": str(shift.get("direction") or ""),
            "from_id": shift.get("from_id"),
            "to_id": shift.get("to_id"),
            "low": act.get("low"),
            "high": act.get("high"),
            "label": (
                f"ZONE {shift.get('direction') or 'SHIFT'} → "
                f"{_fmt_level(_num(act.get('low')))}–{_fmt_level(_num(act.get('high')))}"
            ),
        }
    else:
        cockpit["azone_shift"] = None
    prep15 = packet.get("bubble_15m") if isinstance(packet.get("bubble_15m"), dict) else None
    m1 = packet.get("m1_setup") if isinstance(packet.get("m1_setup"), dict) else prep15
    if m1 and str(m1.get("engine") or "") == "m1_setup":
        fc = m1.get("forecast") if isinstance(m1.get("forecast"), dict) else {}
        cockpit["m1_setup"] = {
            "status": str(m1.get("status") or "IDLE").upper(),
            "mode": str(m1.get("mode") or "").upper(),
            "side": str(m1.get("side") or "").upper() or None,
            "bubble_state": str(m1.get("bubble_state") or "IDLE").upper(),
            "allow_5m_arm": bool(m1.get("allow_5m_arm")),
            "allow_1m_entry": bool(m1.get("allow_1m_entry")),
            "score": m1.get("score"),
            "confidence": fc.get("confidence", m1.get("confidence")),
            "range_lo": m1.get("range_lo", fc.get("range_lo")),
            "range_hi": m1.get("range_hi", fc.get("range_hi")),
            "path": m1.get("path") or fc.get("path"),
            "level": m1.get("level"),
            "commentary": m1.get("commentary") or "",
            "reason": m1.get("reason") or "",
            "quality": m1.get("quality"),
            "evidence": m1.get("evidence") or [],
            "bar_time_1m": m1.get("bar_time_1m"),
            "locked": bool(
                (m1.get("locked_magnet") or {}).get("price")
                if isinstance(m1.get("locked_magnet"), dict)
                else (m1.get("level") or {}).get("locked")
            ),
            "expansion_ok": m1.get("expansion_ok"),
            "required_pts": m1.get("required_pts"),
            "regime": m1.get("regime") or (packet.get("day_regime") or {}).get("regime"),
            "max_squares": m1.get("max_squares") or (packet.get("day_regime") or {}).get("max_squares"),
            "reclaim": bool(m1.get("reclaim")),
            "spot_near_L": m1.get("spot_near_L"),
        }
    else:
        cockpit["m1_setup"] = None

    regime = packet.get("day_regime") if isinstance(packet.get("day_regime"), dict) else None
    if regime:
        cockpit["day_regime"] = {
            "regime": regime.get("regime"),
            "max_squares": regime.get("max_squares"),
            "evidence": regime.get("evidence") or [],
            "ib": regime.get("ib"),
        }
    else:
        cockpit["day_regime"] = None

    chain = packet.get("bubble_chain") if isinstance(packet.get("bubble_chain"), dict) else None
    if chain:
        cockpit["bubble_chain"] = {
            "status": chain.get("status"),
            "square_hit": chain.get("square_hit"),
            "max_squares": chain.get("max_squares"),
            "next_target": chain.get("next_target"),
            "action": chain.get("action"),
            "mins_left": chain.get("mins_left"),
            "trail_sl": chain.get("trail_sl"),
            "lot_mode": chain.get("lot_mode"),
            "reason": chain.get("reason"),
        }
    else:
        cockpit["bubble_chain"] = None
    cockpit["reclaim_abort"] = bool(packet.get("reclaim_abort"))
    # CPR pilot owns the decision strip — never advertise Gann as the cockpit engine
    cockpit["active_engine"] = "cpr_pilot"

    if prep15:
        cockpit["bubble_15m"] = {
            "status": str(prep15.get("status") or "IDLE").upper(),
            "mode": str(prep15.get("mode") or "").upper(),
            "side": str(prep15.get("side") or "").upper() or None,
            "h1": (prep15.get("h1") or {}).get("trend") if isinstance(prep15.get("h1"), dict) else None,
            "h1_permission": (prep15.get("h1") or {}).get("permission") if isinstance(prep15.get("h1"), dict) else "ALLOW",
            "allow_5m_arm": bool(prep15.get("allow_5m_arm")),
            "allow_1m_entry": bool(prep15.get("allow_1m_entry")),
            "mins_left": prep15.get("mins_left"),
            "reason": prep15.get("reason") or "",
            "quality": prep15.get("quality"),
            "horizon_min": prep15.get("horizon_min"),
            "commentary": prep15.get("commentary") or "",
            "engine": prep15.get("engine") or "m1_setup",
            "bubble_state": prep15.get("bubble_state"),
            "range_lo": prep15.get("range_lo"),
            "range_hi": prep15.get("range_hi"),
            "score": prep15.get("score"),
        }
    else:
        cockpit["bubble_15m"] = None

    # Premium strip filled after lifecycle (live LTP only — never Gann 144→169)
    px = packet.get("pricing_ticket") if isinstance(packet.get("pricing_ticket"), dict) else {}
    cockpit["premium_plan"] = None
    cockpit["pricing_ticket"] = {
        "available": bool(px.get("available")),
        "richness": px.get("richness"),
        "expected_dp": px.get("expected_dp"),
        "need_pts": px.get("need_pts"),
        "rr": px.get("rr"),
        "alerts": list(px.get("alerts") or []),
        "commentary": px.get("commentary") or "",
        "soft": px.get("soft") or {},
        "blocks_entry": bool(px.get("blocks_entry")),
        "engine": px.get("engine") or "pricing_native",
    } if px else None
    cockpit["pricing_alerts"] = list(packet.get("pricing_alerts") or (px.get("alerts") if px else []) or [])


    packet_for_rules = dict(packet)
    packet_for_rules["spot"] = packet_for_rules.get("spot") or spot
    checklist = build_rule_checklist(
        packet=packet_for_rules,
        state=state,
        setup_score=int(setup_score or 0),
        confidence_pct=int(confidence_pct or 0),
        funds=cockpit.get("funds"),
        open_position=bool(open_position),
    )
    cockpit["rules"] = checklist.get("rules") or []
    cockpit["rules_passed"] = checklist.get("passed")
    cockpit["rules_total"] = checklist.get("total")
    cockpit["decision"] = checklist.get("decision")
    cockpit["decision_summary"] = checklist.get("summary") or reason or ""
    fr_ck = checklist.get("frozen_rulebook") if isinstance(checklist.get("frozen_rulebook"), dict) else {}
    if fr_ck:
        # Keep rules dict so funds refresh does not re-evaluate without candles
        cockpit["frozen_rulebook"] = {
            "detail_line": fr_ck.get("detail_line"),
            "place_ok": fr_ck.get("place_ok"),
            "path": fr_ck.get("path"),
            "entry_side": fr_ck.get("entry_side"),
            "trend_15m": fr_ck.get("trend_15m"),
            "trend_1m": fr_ck.get("trend_1m"),
            "level_checks": fr_ck.get("level_checks"),
            "ema5": fr_ck.get("ema5"),
            "ema12": fr_ck.get("ema12"),
            "ema_gap": fr_ck.get("ema_gap"),
            "target_level": fr_ck.get("target_level"),
            "target_label": fr_ck.get("target_label"),
            "ema_runway_ok": fr_ck.get("ema_runway_ok"),
            "ema_runway_detail": fr_ck.get("ema_runway_detail"),
            "rules": fr_ck.get("rules"),
            "magnet": fr_ck.get("magnet"),
            "lifecycle": fr_ck.get("lifecycle"),
            "index_ticket": fr_ck.get("index_ticket"),
        }
        life = fr_ck.get("lifecycle") if isinstance(fr_ck.get("lifecycle"), dict) else {}
        # Checklist evaluates frozen after resolve_state — upgrade strip when CPR authorizes
        fr_side = str(
            (life or {}).get("side") or fr_ck.get("entry_side") or ""
        ).upper()
        if (
            fr_ck.get("place_ok") is True
            and fr_side in ("CE", "PE")
            and state in ("NO_TRADE", "WAITING", "ARMED")
            and not open_position
        ):
            state = "BUY"
            cockpit["state"] = "BUY"
            cockpit["title"] = f"BUY {sym} {fr_side}".strip() if sym else f"BUY {fr_side}"
            cockpit["decision"] = "BUY"
        if life:
            # Slim magnets: active + nearest up/down only (not full whitelist dump)
            slim_mags = []
            for m in (life.get("up_magnet"), life.get("down_magnet"), life.get("active")):
                if isinstance(m, dict) and m.get("label"):
                    slim_mags.append({
                        "label": m.get("label"),
                        "price": m.get("price"),
                        "kind": m.get("kind"),
                        "tag": m.get("tag"),
                        "role": m.get("role"),
                    })
            cockpit["level_lifecycle"] = {
                "phase": life.get("phase"),
                "active": life.get("active"),
                "up_magnet": life.get("up_magnet"),
                "down_magnet": life.get("down_magnet"),
                "path": life.get("path"),
                "side": life.get("side"),
                "leg": life.get("leg"),
                "decision": life.get("decision"),
                "trigger": life.get("trigger"),
                "place_ok": life.get("place_ok"),
                "ticket": life.get("ticket"),
                "status_line": life.get("status_line"),
                "trend_15m": life.get("trend_15m"),
                "base_side": life.get("base_side"),
                "chase": life.get("chase"),
                "regime": life.get("regime"),
                "fvg": life.get("fvg"),
                "fvg_reject": life.get("fvg_reject"),
                "m15": life.get("m15"),
                "ema_detail": life.get("ema_detail"),
                "week_line": life.get("week_line"),
                "damp_continuation": life.get("damp_continuation"),
                "cpr_desk": life.get("cpr_desk"),
                "playbook": life.get("playbook"),
                "premium_eligibility": life.get("premium_eligibility"),
                "conviction": life.get("conviction"),
                "magnets": slim_mags,
            }
            if life.get("week_line"):
                cockpit["week_line"] = life.get("week_line")
            reg = life.get("regime") if isinstance(life.get("regime"), dict) else {}
            if reg:
                day_lv = _day_cpr_levels(packet)
                cockpit["cpr_regime"] = {
                    "trend_side": reg.get("trend_side"),
                    "mean_reversion_side": reg.get("mean_reversion_side"),
                    "day_slope": reg.get("day_slope"),
                    "week_slope": reg.get("week_slope"),
                    "day_width": reg.get("day_width"),
                    "week_width": reg.get("week_width"),
                    "day_character": reg.get("day_character"),
                    "spot_vs_week": reg.get("spot_vs_week"),
                    "week_prefer_side": reg.get("week_prefer_side"),
                    "damp_continuation": reg.get("damp_continuation"),
                    "week_line": reg.get("week_line") or life.get("week_line"),
                    "day_tc": day_lv.get("day_tc") or None,
                    "day_bc": day_lv.get("day_bc") or None,
                    "day_pivot": day_lv.get("day_pivot") or None,
                }
            enriched = _enrich_cpr_status(life, _num(spot))
            if enriched:
                cockpit["status_line"] = enriched
                life["status_line"] = enriched
                if cockpit.get("level_lifecycle"):
                    cockpit["level_lifecycle"]["status_line"] = enriched
            if state == "IN_TRADE":
                cockpit["status_line"] = "Manage — in trade to premium target / SL"
            elif state == "BUY" and (life.get("place_ok") or fr_ck.get("place_ok")):
                cockpit["status_line"] = f"Start — BUY {life.get('side') or fr_ck.get('entry_side') or ''}".strip()
            if (
                life.get("trigger")
                and state in ("WAITING", "ARMED", "NO_TRADE", "BUY")
                and (life.get("active") or str(life.get("phase") or "") in (
                    "FORK_WATCH", "APPROACH", "ENTRY_CE", "ENTRY_PE", "IN_TRADE"
                ))
            ):
                # Prefer enriched status over raw "No nearby…" trigger for hero why-row
                trig = str(life.get("trigger") or "")
                if "no nearby" in trig.lower() and enriched:
                    cockpit["trigger"] = enriched
                else:
                    cockpit["trigger"] = trig
                if not cockpit.get("status_line") and life.get("status_line"):
                    cockpit["status_line"] = str(life.get("status_line"))
            # CPR pilot TRADE strip: live LTP only (never Gann squares)
            cockpit["premium_plan"] = _cpr_pilot_premium_plan(
                packet=packet,
                candidate=candidate if isinstance(candidate, dict) else None,
                side=str(life.get("side") or fr_ck.get("entry_side") or side or ""),
                life=life,
                spot=_num(spot),
            )
        else:
            cockpit["premium_plan"] = _cpr_pilot_premium_plan(
                packet=packet,
                candidate=candidate if isinstance(candidate, dict) else None,
                side=str(fr_ck.get("entry_side") or side or ""),
                life=None,
                spot=_num(spot),
            )
    else:
        # No frozen lifecycle — still never fall back to Gann E→T
        cockpit["premium_plan"] = _cpr_pilot_premium_plan(
            packet=packet,
            candidate=candidate if isinstance(candidate, dict) else None,
            side=str(side or ""),
            life=None,
            spot=_num(spot),
        )
    # Preserve full m1 frozen for later checklist rebuilds
    m1_full = packet.get("m1_setup") if isinstance(packet.get("m1_setup"), dict) else {}
    if isinstance(cockpit.get("m1_setup"), dict) and isinstance(m1_full.get("frozen_rulebook"), dict):
        cockpit["m1_setup"]["frozen_rulebook"] = m1_full.get("frozen_rulebook")

    for key in ("title", "trigger", "reason"):
        if contains_forbidden(str(cockpit.get(key) or "")):
            if key == "trigger":
                cockpit[key] = "Waiting for confirmation"
            elif key == "reason":
                cockpit[key] = "Conditions not aligned for entry"
            else:
                cockpit[key] = state.replace("_", " ")

    if ticket and contains_forbidden(str(ticket.get("setup_label") or "")):
        ticket["setup_label"] = "Setup"

    fl = packet.get("cpr_fvg_lock") if isinstance(packet.get("cpr_fvg_lock"), dict) else None
    if fl:
        cockpit["cpr_fvg_lock"] = {
            "active": bool(fl.get("active")),
            "side": fl.get("side"),
            "entry": fl.get("entry"),
            "target": fl.get("target"),
            "sl": fl.get("sl"),
            "strike": fl.get("strike"),
            "until": fl.get("until"),
            "locked_at": fl.get("locked_at"),
            "unlock_reason": fl.get("unlock_reason"),
            "premium_ticket": fl.get("premium_ticket"),
            "playbook": fl.get("playbook"),
        }
    else:
        cockpit["cpr_fvg_lock"] = None

    # Always stamp CPR desk (even without lifecycle) so left panel never goes blank
    life_for_desk = None
    if isinstance(cockpit.get("level_lifecycle"), dict):
        life_for_desk = cockpit["level_lifecycle"]
    elif isinstance(cockpit.get("frozen_rulebook"), dict):
        life_for_desk = (cockpit["frozen_rulebook"] or {}).get("lifecycle")
    desk = _ensure_cpr_desk(packet, spot=_num(spot) or _num(packet.get("spot")), life=life_for_desk)
    cockpit["cpr_desk"] = desk
    cockpit["cpr_regime"] = dict(cockpit.get("cpr_regime") or {})
    cockpit["cpr_regime"]["cpr_desk"] = desk
    cockpit["cpr_regime"]["game_plan"] = desk.get("game_plan")
    cockpit["cpr_regime"]["relationship"] = desk.get("relationship_label") or desk.get("relationship")
    cockpit["cpr_regime"]["playbook"] = desk.get("playbook")
    cockpit["cpr_regime"]["plain_words"] = desk.get("plain_words")
    cockpit["cpr_regime"]["premium_eligibility"] = desk.get("premium_eligibility")
    cockpit["cpr_regime"]["conviction"] = desk.get("conviction")
    if desk.get("prefer_side"):
        cockpit["cpr_regime"]["week_prefer_side"] = desk.get("prefer_side")
    if desk.get("damp_chase") is not None:
        cockpit["cpr_regime"]["damp_continuation"] = desk.get("damp_chase")
    day_panel = desk.get("daily") if isinstance(desk.get("daily"), dict) else {}
    if day_panel.get("width_class"):
        cockpit["cpr_regime"]["day_width"] = day_panel.get("width_class")
    week_panel = desk.get("weekly") if isinstance(desk.get("weekly"), dict) else {}
    if week_panel.get("width_class"):
        cockpit["cpr_regime"]["week_width"] = week_panel.get("width_class")

    # Advisory CPR flow signal (OI + futures stack/CVD + VWAP/ATR) — no automation
    try:
        from gann.cpr_flow_signal import build_cpr_flow_signal

        life_lc = life_for_desk if isinstance(life_for_desk, dict) else {}
        active_mag = life_lc.get("active") if isinstance(life_lc.get("active"), dict) else {}
        if not active_mag and isinstance(packet.get("level_lifecycle"), dict):
            active_mag = (packet.get("level_lifecycle") or {}).get("active") or {}
        phase = str(life_lc.get("phase") or "").upper()
        near = phase in ("AT_L", "APPROACH", "FORK_WATCH", "HOLD", "REJECT", "BREAK", "") or bool(active_mag)
        oflow = packet.get("order_flow") if isinstance(packet.get("order_flow"), dict) else {}
        if not oflow and isinstance(cockpit.get("order_flow"), dict):
            oflow = cockpit.get("order_flow") or {}
        fut_meta = oflow.get("futures_meta") if isinstance(oflow.get("futures_meta"), dict) else {}
        cpr_rules = packet.get("cpr_rules") if isinstance(packet.get("cpr_rules"), dict) else {}
        if not cpr_rules and isinstance(life_lc.get("cpr_rules"), dict):
            cpr_rules = life_lc.get("cpr_rules") or {}
        flow_sig = build_cpr_flow_signal(
            spot=_num(spot) or _num(packet.get("spot")),
            active_magnet=active_mag if isinstance(active_mag, dict) else {},
            desk=desk,
            cpr_rules=cpr_rules,
            order_flow=oflow,
            symbol=str(packet.get("symbol") or cockpit.get("symbol") or "NIFTY"),
            futures_security_id=str(fut_meta.get("security_id") or ""),
            near_magnet=bool(near and active_mag),
        )
        cockpit["cpr_flow_signal"] = flow_sig
        cockpit["cpr_regime"]["cpr_flow_signal"] = flow_sig
        if isinstance(desk, dict):
            desk = dict(desk)
            desk["flow_signal"] = flow_sig
            cockpit["cpr_desk"] = desk
            cockpit["cpr_regime"]["cpr_desk"] = desk
    except Exception:
        cockpit["cpr_flow_signal"] = {
            "available": False,
            "side": "WAIT",
            "summary": "CPR flow signal unavailable",
            "advisory_only": True,
        }
    # Prefer desk wait why when WAITING and not place_ok
    life_po = False
    if isinstance(life_for_desk, dict):
        life_po = bool(life_for_desk.get("place_ok"))
    if (
        str(cockpit.get("state") or "").upper() in ("WAITING", "ARMED", "NO_TRADE")
        and desk.get("wait_why")
        and not life_po
    ):
        elig = desk.get("premium_eligibility") if isinstance(desk.get("premium_eligibility"), dict) else {}
        why = str(desk.get("wait_why") or "")
        if elig and not elig.get("ok") and _num(elig.get("target_premium_cap")) <= 0:
            why = f"Waiting — {elig.get('reason') or 'vol too thin for ₹20'}"
        cockpit["status_line"] = why
        if isinstance(cockpit.get("level_lifecycle"), dict):
            cockpit["level_lifecycle"]["status_line"] = why

    import time as _time
    cockpit["updated_at"] = _time.time()
    cockpit["desk_feed_ok"] = bool(desk.get("feed_ok"))

    return cockpit
