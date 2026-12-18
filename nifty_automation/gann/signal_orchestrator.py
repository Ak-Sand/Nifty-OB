"""Live signal orchestrator: sticky WHERE + WHEN on completed 5m bars.

In-memory per symbol. Advisory only — does not place orders.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from gann import (
    a_zone,
    cockpit_view,
    live_confidence,
    market_insight,
    playbook_engine,
    strike_ranker,
    when_state_machine,
)
from gann.engines import get_active_engine
from gann.live_confidence import live_conf_min

_LOCK = threading.RLock()
_SESSIONS: Dict[str, Dict[str, Any]] = {}

_STICKY_SCORE_MARGIN = 8.0
_STICKY_BEAT_BARS = 2
_BUY_STICKY_BARS = 2


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _cpr_fingerprint(cpr_rules: Optional[Dict[str, Any]]) -> str:
    cpr = cpr_rules or {}
    parts = [
        str(cpr.get("stage") or ""),
        str(cpr.get("bias") or ""),
        str(cpr.get("path") or ""),
        str(cpr.get("event_level") or ""),
        str(cpr.get("event_price") or ""),
        str(cpr.get("location") or ""),
    ]
    scores = ((cpr.get("confirm") or {}).get("scores") or {})
    parts.append(f"s{scores.get('sweep')}:{scores.get('continue')}")
    return "|".join(parts)


def _session(symbol: str) -> Dict[str, Any]:
    sym = str(symbol or "").upper()
    with _LOCK:
        sess = _SESSIONS.get(sym)
        if sess is None:
            sess = {
                "symbol": sym,
                "when_state": "WAIT",
                "signal_lock": False,
                "cooldown_bars_left": 0,
                "sticky_best": None,
                "alts": [],
                "rank_meta": {},
                "beat_count": 0,
                "beat_strike": None,
                "last_bar_time": None,
                "last_cpr_fp": None,
                "last_pb_fp": None,
                "last_packet": None,
                "last_signal": None,
                "signal_event": None,
                "buy_bars_left": 0,
                "move_bubble": None,
                "bubble_filled": False,
                "azone_active_id": None,
                "azone_shift": None,
                "last_spot": 0.0,
                "updated_at": 0.0,
            }
            _SESSIONS[sym] = sess
        return sess


def reset_symbol(symbol: str) -> None:
    with _LOCK:
        _SESSIONS.pop(str(symbol or "").upper(), None)


def mark_bubble_filled(symbol: str) -> None:
    """Close MoveBubble lifecycle after a successful auto 1-lot fill."""
    sess = _session(symbol)
    with _LOCK:
        sess["bubble_filled"] = True
        bub = sess.get("move_bubble") if isinstance(sess.get("move_bubble"), dict) else {}
        if bub:
            bub = dict(bub)
            bub["status"] = "FILLED"
            bub["active"] = False
            sess["move_bubble"] = bub


def clear_bubble_session(symbol: str) -> None:
    """Clear chain / locked magnet after structure abort flatten."""
    sess = _session(symbol)
    with _LOCK:
        sess["bubble_chain"] = None
        sess["bubble_filled"] = False
        m1 = sess.get("m1_setup") if isinstance(sess.get("m1_setup"), dict) else None
        if m1:
            m1 = dict(m1)
            m1["locked_magnet"] = None
            m1["reclaim"] = False
            sess["m1_setup"] = m1
        bub = sess.get("move_bubble") if isinstance(sess.get("move_bubble"), dict) else None
        if bub:
            bub = dict(bub)
            bub["status"] = "KILLED"
            bub["active"] = False
            sess["move_bubble"] = bub


def clear_sticky_signals_all() -> None:
    """Drop frozen BUY tickets across sessions (e.g. after engine switch)."""
    with _LOCK:
        for sess in _SESSIONS.values():
            if isinstance(sess, dict):
                _clear_signal_event(sess)
                sess["bubble_chain"] = None
                sess["bubble_filled"] = False


def _side_from_cpr(cpr_rules: Optional[Dict[str, Any]], decision: Optional[Dict[str, Any]] = None) -> str:
    cpr = cpr_rules or {}
    bias = str(cpr.get("bias") or "").upper()
    if bias in ("CE", "PE"):
        return bias
    # Fallback: trade intelligence / decision side
    d = decision or {}
    ti = d.get("trade_intelligence") or {}
    adv = d.get("advisor") or ti.get("advisor") or {}
    setup = adv.get("setup") or d.get("setup") or {}
    side = str(setup.get("side") or adv.get("side") or d.get("side") or "").upper()
    if side in ("CE", "PE"):
        stage = str(cpr.get("stage") or setup.get("phase") or "").upper()
        if stage in ("NO_TRADE", "SIT_OUT"):
            return ""
        return side
    return ""


def _apply_mtf_side_gate(
    side: str,
    mtf: Optional[Dict[str, Any]],
) -> Tuple[str, Dict[str, Any]]:
    """Gate CPR/playbook side with MTF permission. Returns (side, permission dict)."""
    mtf = mtf or {}
    perm = mtf.get("permission") if isinstance(mtf.get("permission"), dict) else {}
    if not mtf.get("available") and not perm:
        return side, perm
    allowed = str(perm.get("allowed_side") or "").upper()
    preferred = str(perm.get("preferred_side") or "").upper()
    structure = str(perm.get("structure_side") or "").upper()
    setup_valid = bool(perm.get("setup_valid"))
    regime = str(perm.get("regime") or "")
    waiting = bool(perm.get("waiting_for_micro"))

    if setup_valid and allowed in ("CE", "PE"):
        return allowed, perm
    # Soft micro wait / reclaim candidate — keep structure side for ranking
    if waiting and structure in ("CE", "PE"):
        return structure, perm
    if regime == "SUPPORT_RECLAIM" and structure == "CE":
        return "CE", perm
    if regime in ("BLOCKED", "CHOP", "RANGE_BIAS") and not setup_valid and not waiting:
        return "", perm
    if preferred in ("CE", "PE") and not setup_valid:
        # Keep preferred for candidate ranking context, but mark invalid via perm
        return preferred, perm
    if side in ("CE", "PE") and preferred and side != preferred and not setup_valid:
        return preferred or "", perm
    return side, perm


def _apply_reclaim_playbook_escape(
    playbook: Dict[str, Any],
    mtf_perm: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Sweep watch blocks chasing the fake break — not BE expansion / reverse / reclaim.

    When MTF unlocks SUPPORT_RECLAIM / BE_EXPANSION / BE_REVERSE, morph SWEEP_WATCH
    so WHEN can ARMED → TRIGGERED and cockpit is not hard NO_TRADE.
    """
    pb = dict(playbook or {})
    if str(pb.get("playbook") or "").upper() != "SWEEP_WATCH":
        return pb
    perm = mtf_perm if isinstance(mtf_perm, dict) else {}
    if not cockpit_view.is_sweep_hard_escape(perm):
        return pb
    side = str(perm.get("allowed_side") or "").upper()
    if side not in ("CE", "PE"):
        return pb
    regime = str(perm.get("regime") or "").upper()
    out = dict(pb)
    if regime == "BE_EXPANSION":
        out["playbook"] = "BREAK_CAPTURE"
        out["playbook_label"] = "BE expansion"
        out["mode"] = "IMPULSE"
    elif regime == "BE_REVERSE":
        out["playbook"] = "FAILED_RECLAIM"
        out["playbook_label"] = "BE reverse"
        out["mode"] = "RECLAIM"
    else:
        out["playbook"] = "FAILED_RECLAIM"
        out["playbook_label"] = "Support reclaim bounce"
        out["mode"] = "RECLAIM"
        side = "CE"
    out["side"] = side
    out["arm"] = True
    out["enter_ok"] = True
    out["arm_reason"] = str(perm.get("reason") or f"{regime} {side}")
    out["abort_reasons"] = [
        r
        for r in list(out.get("abort_reasons") or [])
        if "sweep" not in str(r).lower() and "chase" not in str(r).lower()
    ]
    # BE expansion/reverse thesis overrides stale CE/PE tape conflict from the break candle
    if isinstance(out.get("conflict"), dict):
        out["conflict"] = {
            **out["conflict"],
            "veto": False,
            "reasons": [],
        }
    return out


def _candidate_from_row(row: Dict[str, Any], rank_meta: Dict[str, Any]) -> Dict[str, Any]:
    em = (rank_meta.get("expected_move") or {}).get("points")
    return {
        "strike": row.get("strike"),
        "side": row.get("side"),
        "premium": row.get("premium"),
        "fit": row.get("fit"),
        "confidence": row.get("confidence"),
        "score": row.get("score"),
        "feasibility": row.get("feasibility"),
        "required_move_mid": row.get("required_move_mid"),
        "needs_pts": row.get("required_move_mid"),
        "room_pts": em,
        "p_target_lo_est": row.get("p_target_lo_est"),
        "p_target_hi_est": row.get("p_target_hi_est"),
        "p_target_mid_est": row.get("p_target_mid_est"),
        "p_target_before_sl_est": row.get("p_target_before_sl_est"),
        "delta": row.get("delta"),
        "gamma": row.get("gamma"),
        "iv": row.get("iv"),
        "oi": row.get("oi"),
        "sl_premium_loss": rank_meta.get("sl_premium_loss"),
    }


def _clock_ist() -> str:
    from datetime import datetime, timedelta, timezone

    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist).strftime("%H:%M")


def _enrich_pos_meta(open_position: Optional[Dict[str, Any]], sym: str) -> Optional[Dict[str, Any]]:
    if not open_position:
        return None
    return {
        "id": open_position.get("id"),
        "symbol": open_position.get("symbol") or sym,
        "strike": open_position.get("strike"),
        "option_type": open_position.get("option_type") or open_position.get("side"),
        "trade_mode": open_position.get("trade_mode") or open_position.get("mode"),
        "entry_ltp": open_position.get("entry_ltp") or open_position.get("entry"),
        "current_ltp": open_position.get("current_ltp") or open_position.get("mark"),
        "lot_size": open_position.get("lot_size"),
        "num_lots": open_position.get("num_lots"),
        "pnl": open_position.get("pnl"),
        "pnl_source": open_position.get("pnl_source"),
        "source": open_position.get("source"),
        "qty": open_position.get("qty"),
        "sl": open_position.get("sl") or open_position.get("sl_price"),
        "target": open_position.get("target") or open_position.get("target_price"),
        "entry_time": open_position.get("entry_time"),
        "trading_symbol": open_position.get("trading_symbol"),
        "product": open_position.get("product"),
        "realized_pnl": open_position.get("realized_pnl"),
    }


def _clear_signal_event(sess: Dict[str, Any]) -> None:
    sess["signal_event"] = None
    sess["buy_bars_left"] = 0


def _freeze_buy_event(
    sess: Dict[str, Any],
    *,
    packet: Dict[str, Any],
    bar_time: Optional[int],
) -> None:
    best = sess.get("sticky_best") or packet.get("best") or {}
    az_ticket = packet.get("a_zone_ticket")
    if not isinstance(az_ticket, dict):
        az = packet.get("a_zone") if isinstance(packet.get("a_zone"), dict) else {}
        az_ticket = az.get("ticket") if isinstance(az.get("ticket"), dict) else None
    ticket = None
    # Prefer pricing-native ticket when that engine stamped the packet
    pt = packet.get("pricing_ticket") if isinstance(packet.get("pricing_ticket"), dict) else {}
    active = str(packet.get("active_engine") or "").lower()
    if (
        active == "pricing_native"
        and bool(pt.get("available"))
        and not pt.get("blocks_entry")
        and _num(pt.get("entry")) > 0
        and _num(pt.get("target")) > _num(pt.get("entry"))
        and _num(pt.get("sl")) > 0
    ):
        from gann.cockpit_view import LOT_SIZES

        sym = str(sess.get("symbol") or packet.get("symbol") or "").upper()
        ls = int(pt.get("lot_size") or LOT_SIZES.get(sym, 65) or 65)
        ticket = {
            "entry": round(_num(pt.get("entry")), 2),
            "target": round(_num(pt.get("target")), 2),
            "t1": round(_num(pt.get("t1")), 2) if _num(pt.get("t1")) > 0 else None,
            "sl": round(_num(pt.get("sl")), 2),
            "qty": ls,
            "recommended_lots": 1,
            "lot_size": ls,
            "rr": pt.get("rr"),
            "prob_target_pct": int(round(100 * _num(best.get("fit"), 0.7))),
            "setup_label": pt.get("setup_label") or "Pricing Δ/γ runway",
            "mark": round(_num(pt.get("mark") or pt.get("entry")), 2),
            "target_pts": round(_num(pt.get("target_pts")), 1),
            "sl_pts": round(_num(pt.get("sl_pts")), 1),
            "engine": "pricing_native",
            "expected_dp": pt.get("expected_dp"),
            "richness": pt.get("richness"),
            "alerts": pt.get("alerts") or [],
        }
    # Under pricing_native never freeze A-Zone Gann levels
    if (
        not ticket
        and active != "pricing_native"
        and isinstance(az_ticket, dict)
        and _num(az_ticket.get("entry")) > 0
    ):
        sym = str(sess.get("symbol") or packet.get("symbol") or "").upper()
        from gann.cockpit_view import LOT_SIZES

        ls = int(LOT_SIZES.get(sym, 65) or 65)
        entry = _num(az_ticket.get("entry") or az_ticket.get("center"))
        target = _num(az_ticket.get("target") or az_ticket.get("t1"))
        sl_pts = _num(az_ticket.get("sl_pts"))
        sl = _num(az_ticket.get("sl_premium"))
        if sl <= 0 and entry > 0 and sl_pts > 0:
            sl = round(max(0.05, entry - sl_pts), 2)
        target_pts = _num(az_ticket.get("target_pts"))
        if target_pts <= 0 and target > entry:
            target_pts = round(target - entry, 2)
        risk = max(0.01, entry - sl) if entry > 0 and sl > 0 else 0.01
        reward = max(0.0, target - entry)
        ticket = {
            "entry": round(entry, 2),
            "target": round(target, 2),
            "sl": round(sl, 2) if sl > 0 else round(max(0.05, entry * 0.88), 2),
            "qty": ls,
            "recommended_lots": 1,
            "lot_size": ls,
            "rr": round(reward / risk, 2) if risk > 0 else 0.0,
            "prob_target_pct": int(round(100 * _num(az_ticket.get("fit"), 0.7))),
            "setup_label": f"A-Zone {packet.get('a_zone', {}).get('phase') or 'BUY'}",
            "mark": round(_num(best.get("premium") or az_ticket.get("ltp") or entry), 2),
            "target_pts": round(target_pts, 1),
            "sl_pts": round(sl_pts, 1) if sl_pts > 0 else round(entry - sl, 1),
            "gann_center": az_ticket.get("center"),
            "gann_t1": az_ticket.get("t1"),
            "engine": "gann_square",
        }
    if not ticket:
        ticket = cockpit_view.build_ticket(
            symbol=str(sess.get("symbol") or ""),
            best=best if isinstance(best, dict) else None,
            packet=packet,
            recommended_lots=1,
        )
    if not ticket:
        return
    # Prefer pricing / square_scalp side+strike over A-Zone when available
    sq = packet.get("square_scalp") if isinstance(packet.get("square_scalp"), dict) else {}
    plan = sq.get("premium_plan") if isinstance(sq.get("premium_plan"), dict) else {}
    side = str(
        (pt.get("side") if active == "pricing_native" else None)
        or plan.get("side")
        or sq.get("side")
        or (az_ticket or {}).get("side")
        or best.get("side")
        or packet.get("side")
        or ""
    ).upper()
    strike = (
        (pt.get("strike") if active == "pricing_native" else None)
        or plan.get("strike")
        or sq.get("strike")
        or (az_ticket or {}).get("strike")
        or best.get("strike")
    )
    sess["signal_event"] = {
        "active": True,
        "side": side,
        "strike": strike,
        "bar_time": bar_time,
        "ts": time.time(),
        "ticket": ticket,
        "engine": active or str(ticket.get("engine") or ""),
    }
    sess["buy_bars_left"] = _BUY_STICKY_BARS

def _tick_buy_event(
    sess: Dict[str, Any],
    *,
    bar_time: Optional[int],
    bar_changed: bool,
    abort: bool,
    side_flip: bool,
    has_position: bool,
) -> None:
    ev = sess.get("signal_event")
    if not ev or not ev.get("active"):
        return
    if has_position or abort or side_flip:
        _clear_signal_event(sess)
        return
    if bar_changed:
        left = int(sess.get("buy_bars_left") or 0) - 1
        sess["buy_bars_left"] = left
        if left <= 0:
            _clear_signal_event(sess)
            return
    # keep ticket frozen; mark refresh happens in cockpit project via best LTP
    ev["bar_time"] = bar_time if bar_time is not None else ev.get("bar_time")


def _stamp_square_scalp(
    packet: Dict[str, Any],
    sess: Dict[str, Any],
    *,
    az: Dict[str, Any],
    best: Optional[Dict[str, Any]],
    seed_ce: float,
    seed_pe: float,
    spot: float,
    symbol: str,
    candles: Optional[List[Dict[str, Any]]] = None,
    candles_1m: Optional[List[Dict[str, Any]]] = None,
    order_blocks: Optional[List[Any]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
    order_flow: Optional[Dict[str, Any]] = None,
) -> None:
    """Dispatch to setup engine; CPR_ONLY stamps pricing path then forces cpr_pilot."""
    engine = get_active_engine()
    engine.stamp(
        {
            "packet": packet,
            "sess": sess,
            "az": az if isinstance(az, dict) else {},
            "best": best,
            "seed_ce": seed_ce,
            "seed_pe": seed_pe,
            "spot": spot,
            "symbol": symbol,
            "candles": candles,
            "candles_1m": candles_1m,
            "order_blocks": order_blocks,
            "cpr_rules": cpr_rules,
            "order_flow": order_flow,
        }
    )
    # CPR-only: never expose Gann square_scalp as decision payload
    try:
        from gann.engines import cpr_only
        if cpr_only():
            packet["active_engine"] = "cpr_pilot"
            # Keep structure for legacy readers but clear Gann E→T so UI cannot show it
            sq = packet.get("square_scalp") if isinstance(packet.get("square_scalp"), dict) else None
            if sq:
                sq = dict(sq)
                sq["ok"] = False
                sq["engine"] = "cpr_pilot"
                sq["entry"] = None
                sq["target"] = None
                sq["premium_plan"] = None
                packet["square_scalp"] = sq
            packet["move_bubble"] = {
                "active": False,
                "status": "IDLE",
                "reason": "cpr_only",
            }
    except Exception:
        packet["active_engine"] = "cpr_pilot"


def _apply_cpr_fvg_lock(
    packet: Dict[str, Any],
    sess: Dict[str, Any],
    *,
    open_position: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Freeze E/T/SL on first strong FVG + place_ok; pin onto packet."""
    try:
        from gann import cpr_fvg_lock

        cpr_fvg_lock.update_session_lock(
            sess, packet, open_position=open_position,
        )
    except Exception:
        pass
    return packet


def _attach_cockpit(
    packet: Dict[str, Any],
    sess: Dict[str, Any],
    *,
    spot: float,
    open_position: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    packet = _apply_cpr_fvg_lock(packet, sess, open_position=open_position)
    packet["event_price"] = packet.get("event_price") or (packet.get("playbook_detail") or {}).get("event_price")
    packet["target_mid"] = (sess.get("rank_meta") or {}).get("target_mid")
    packet["sl_premium_loss"] = (sess.get("rank_meta") or {}).get("sl_premium_loss")
    packet["signal_event"] = sess.get("signal_event")
    packet["cockpit"] = cockpit_view.project(
        packet,
        open_position=open_position,
        signal_event=sess.get("signal_event"),
        spot=spot,
        bar_tf="1M",
        clock=_clock_ist(),
        recommended_lots=1,
    )
    # Mirror desk + freshness onto packet root for UI failover / STALE checks
    ck = packet.get("cockpit") if isinstance(packet.get("cockpit"), dict) else {}
    if isinstance(ck.get("cpr_desk"), dict):
        packet["cpr_desk"] = ck["cpr_desk"]
    import time as _time
    packet["updated_at"] = _time.time()
    if isinstance(ck, dict) and ck.get("updated_at"):
        packet["updated_at"] = ck["updated_at"]
    return packet


def evaluate(
    *,
    symbol: str,
    spot: float,
    oc_data: Optional[Dict[str, Any]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
    decision: Optional[Dict[str, Any]] = None,
    candles: Optional[List[Dict[str, Any]]] = None,
    candles_1m: Optional[List[Dict[str, Any]]] = None,
    strike_round: float = 50.0,
    bar_time: Optional[int] = None,
    bar_closed: bool = True,
    has_open_position: bool = False,
    open_position: Optional[Dict[str, Any]] = None,
    force_refresh_strikes: bool = False,
    mtf: Optional[Dict[str, Any]] = None,
    micro: Optional[Dict[str, Any]] = None,
    market_regime: Optional[Dict[str, Any]] = None,
    order_blocks: Optional[List[Any]] = None,
    order_flow: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run WHERE+WHEN for a symbol; returns live_signal packet for UI.

    Open positions drive cockpit IN_TRADE but must NOT hijack market WHEN timing.
    1m setup engine owns bubble side/gates (A-Zone/CPR remain magnets).
    """
    sym = str(symbol or "").upper()
    sess = _session(sym)
    cpr_rules = cpr_rules or {}
    oc_data = oc_data or {}
    candles = candles or []
    candles_1m = list(candles_1m or [])
    mtf = mtf or cpr_rules.get("mtf") or {}
    micro = micro or cpr_rules.get("micro") or {}
    market_regime = market_regime if isinstance(market_regime, dict) else {}
    spot_n = _num(spot)
    cpr_fp = _cpr_fingerprint(cpr_rules)
    pos_meta = _enrich_pos_meta(open_position if isinstance(open_position, dict) else None, sym)
    if not pos_meta and has_open_position:
        pos_meta = {"id": None, "symbol": sym}

    with _LOCK:
        prev_bar = sess.get("last_bar_time")
        bar_changed = bar_time is not None and prev_bar is not None and bar_time != prev_bar
        same_bar = bar_time is not None and bar_time == sess.get("last_bar_time") and sess.get("last_packet")
        playbook = playbook_engine.resolve_playbook(
            spot=spot_n,
            cpr_rules=cpr_rules,
            candles=candles,
            decision=decision,
        )
        # A-Zone owns permission (replaces MTF + playbook BUY gates)
        be_block = cpr_rules.get("breakeven") if isinstance(cpr_rules.get("breakeven"), dict) else {}
        be_plus = _num(
            cpr_rules.get("upper_breakeven")
            or be_block.get("upper_breakeven")
            or be_block.get("be_plus")
        )
        be_minus = _num(
            cpr_rules.get("lower_breakeven")
            or be_block.get("lower_breakeven")
            or be_block.get("be_minus")
        )
        seed_ce = _num(be_block.get("seed_ce_ltp") or be_block.get("ce_ltp"))
        seed_pe = _num(be_block.get("seed_pe_ltp") or be_block.get("pe_ltp"))
        az = a_zone.evaluate_a_zone(
            symbol=sym,
            spot=spot_n,
            candles_5m=list(candles or []),
            be_plus=be_plus,
            be_minus=be_minus,
            side_seed_ltp={"CE": seed_ce, "PE": seed_pe},
            side_ltp={
                "CE": _num((decision or {}).get("ce_ltp") or seed_ce),
                "PE": _num((decision or {}).get("pe_ltp") or seed_pe),
            },
            m15_bias=str(((mtf or {}).get("m15") or {}).get("bias") or ""),
            order_blocks=order_blocks,
            order_flow=order_flow,
        )
        # Playbook kept for debug annotation only — never aborts A-Zone BUY
        abort_now = False
        early_perm = {}
        playbook = _apply_reclaim_playbook_escape(playbook, early_perm)
        pb_fp = (
            f"az|{az.get('phase')}|{az.get('side')}|"
            f"{az.get('buy_ok')}|{az.get('reason')}"
        )
        last_timing = str((sess.get("last_packet") or {}).get("timing") or "")
        sticky_side = str((sess.get("sticky_best") or {}).get("side") or "")
        sticky_now = sess.get("sticky_best") if isinstance(sess.get("sticky_best"), dict) else None
        sticky_far = bool(
            sticky_now
            and _num(sticky_now.get("strike")) > 0
            and abs(_num(sticky_now.get("strike")) - spot_n)
            > min((strike_ranker.STRIKE_SCAN_RADIUS + 1) * max(strike_round, 1), max(3 * strike_round, 200))
        )
        # Zone id change on same bar must not skip retarget / sticky unlock
        cur_zid_early = (az.get("active_zone") or {}).get("id") if isinstance(az.get("active_zone"), dict) else None
        zone_moved = (
            sess.get("azone_active_id") is not None
            and cur_zid_early is not None
            and sess.get("azone_active_id") != cur_zid_early
        )
        if (
            same_bar
            and not force_refresh_strikes
            and not sticky_far
            and not zone_moved
            and cpr_fp == sess.get("last_cpr_fp")
            and pb_fp == sess.get("last_pb_fp")
            and last_timing not in ("IN TRADE", "IN_TRADE")
        ):
            packet = dict(sess["last_packet"])
            if sess.get("sticky_best"):
                _update_sticky_ltp(sess["sticky_best"], oc_data, str(sess["sticky_best"].get("side") or ""))
                packet["best"] = dict(sess["sticky_best"])
            packet["open_position"] = pos_meta
            packet["has_open_position"] = bool(pos_meta)
            packet["mtf"] = mtf
            packet["micro"] = micro
            sticky = sess.get("sticky_best")
            if sticky and az.get("side") in ("CE", "PE"):
                a_zone.bind_selected_strike(
                    az,
                    strike=_num(sticky.get("strike")),
                    premium_ltp=_num(sticky.get("premium") or sticky.get("ltp")),
                    seed_ltp=_num(
                        (seed_ce if str(az.get("side")) == "CE" else seed_pe)
                        or sticky.get("premium")
                        or sticky.get("ltp")
                    ),
                    delta=_num(sticky.get("delta"), 0.5) or 0.5,
                    spot=spot_n,
                )
                packet["best"] = dict(sticky)
            packet["a_zone"] = az
            if isinstance(az.get("ticket"), dict):
                packet["a_zone_ticket"] = az["ticket"]
            _stamp_square_scalp(
                packet,
                sess,
                az=az,
                best=packet.get("best") if isinstance(packet.get("best"), dict) else sess.get("sticky_best"),
                seed_ce=seed_ce,
                seed_pe=seed_pe,
                spot=spot_n,
                symbol=sym,
                candles=candles,
                candles_1m=candles_1m,
                order_blocks=order_blocks,
                cpr_rules=cpr_rules,
                order_flow=order_flow,
            )
            if market_regime:
                packet["market_regime"] = market_regime
            packet = _attach_insight(
                packet,
                spot=spot_n,
                cpr_rules=cpr_rules,
                side=str(packet.get("side") or ""),
                playbook=playbook,
            )
            _tick_buy_event(
                sess,
                bar_time=bar_time,
                bar_changed=False,
                abort=abort_now,
                side_flip=False,
                has_position=bool(pos_meta),
            )
            packet["updated_at"] = time.time()
            live_confidence.attach_live_confidence(
                packet,
                side=str(packet.get("side") or ""),
                market_regime=market_regime or packet.get("market_regime"),
            )
            if isinstance(order_flow, dict) and order_flow:
                packet["order_flow"] = order_flow
            if isinstance(cpr_rules, dict) and cpr_rules:
                packet["cpr_rules"] = cpr_rules
            packet = _attach_cockpit(packet, sess, spot=spot_n, open_position=pos_meta)
            sess["last_packet"] = packet
            return packet

        # Drop stale IN_TRADE session state left by older position-hijack logic
        if when_state_machine.normalize_state(sess.get("when_state")) == "IN_TRADE":
            sess["when_state"] = "WAIT"
            sess["signal_lock"] = False

        # A-Zone side replaces CPR/playbook/MTF side for BUY
        side = str(az.get("side") or "").upper()
        if side not in ("CE", "PE"):
            side = _side_from_cpr(cpr_rules, decision)
        mtf_perm = {
            "allowed_side": side if az.get("setup_valid") else "",
            "setup_valid": bool(az.get("setup_valid")),
            "regime": f"A_ZONE_{az.get('phase') or 'NONE'}",
            "reason": az.get("reason") or "",
            "setup_score": int(round(100 * _num((az.get("probs") or {}).get("p_touch_upper" if side == "CE" else "p_touch_lower"), 0.5))),
        }
        mtf_available = bool(az.get("available"))
        mtf_setup_valid = bool(az.get("setup_valid"))
        mtf_allowed = side if mtf_setup_valid else ""
        # Force enter path when A-Zone says buy
        if az.get("buy_ok"):
            playbook = dict(playbook or {})
            playbook["enter_ok"] = True
            playbook["arm"] = True
            playbook["side"] = side
            playbook["playbook"] = "A_ZONE"
            playbook["playbook_label"] = f"A-Zone {az.get('phase')}"

        side_flip = bool(sticky_side and side and sticky_side.upper() != side)
        _tick_buy_event(
            sess,
            bar_time=bar_time,
            bar_changed=bar_changed,
            abort=abort_now,
            side_flip=side_flip,
            has_position=bool(pos_meta),
        )

        stage = str(cpr_rules.get("stage") or "")
        context_line = stage.replace("_", " ").title() if stage else ""
        if playbook.get("playbook_label"):
            context_line = f"{playbook['playbook_label']} · {context_line}".strip(" ·")
        loc = str(cpr_rules.get("location") or "")
        if loc and loc not in context_line:
            context_line = f"{context_line} · {loc}".strip(" ·")
        ev = cpr_rules.get("event_level")
        if ev:
            context_line = f"{context_line} · {ev}".strip(" ·")

        snapshot_base = {
            "symbol": sym,
            "bar_closed": bool(bar_closed),
            "cpr_rules": cpr_rules,
            "bias": side,
            "stage": cpr_rules.get("stage"),
            "confirm": cpr_rules.get("confirm"),
            "playbook": playbook,
            "conflict_veto": False,
            "mtf_available": mtf_available,
            "mtf_setup_valid": mtf_setup_valid,
            "mtf_allowed_side": mtf_allowed,
            "a_zone_buy_ok": bool(az.get("buy_ok")),
            "a_zone_phase": az.get("phase"),
        }
        conf_scores = ((cpr_rules.get("confirm") or {}).get("scores") or {})
        if str(cpr_rules.get("stage") or "").upper() == "CONTINUE_TREND" and _num(conf_scores.get("continue")) >= 3:
            snapshot_base["allow_hard_fit"] = True

        def _finalize(packet: Dict[str, Any]) -> Dict[str, Any]:
            packet["mtf"] = mtf
            packet["micro"] = micro
            packet["a_zone"] = az
            if market_regime:
                packet["market_regime"] = market_regime
            if mtf_perm:
                packet["mtf_permission"] = mtf_perm
                packet["setup_score"] = mtf_perm.get("setup_score")
            if isinstance(order_flow, dict) and order_flow:
                packet["order_flow"] = order_flow
            if isinstance(cpr_rules, dict) and cpr_rules:
                packet["cpr_rules"] = cpr_rules
            # Stamp Gann ticket onto best/rank for cockpit
            az_ticket = az.get("ticket") if isinstance(az.get("ticket"), dict) else None
            if az_ticket and packet.get("best"):
                best = dict(packet["best"])
                if az_ticket.get("strike"):
                    best["strike"] = az_ticket.get("strike")
                if az_ticket.get("side"):
                    best["side"] = az_ticket.get("side")
                if az_ticket.get("entry"):
                    best["gann_center"] = az_ticket.get("center")
                    best["premium"] = az_ticket.get("ltp") or best.get("premium")
                if az_ticket.get("target"):
                    best["gann_t1"] = az_ticket.get("t1")
                if az_ticket.get("sl_pts"):
                    best["sl_premium_loss"] = az_ticket.get("sl_pts")
                    packet["sl_premium_loss"] = az_ticket.get("sl_pts")
                if az_ticket.get("target_pts"):
                    packet["target_mid"] = az_ticket.get("target_pts")
                packet["best"] = best
                packet["a_zone_ticket"] = az_ticket
            elif az_ticket:
                packet["a_zone_ticket"] = az_ticket
            live_confidence.attach_live_confidence(
                packet,
                side=str(packet.get("side") or ""),
                market_regime=market_regime or packet.get("market_regime"),
            )
            return _attach_cockpit(packet, sess, spot=spot_n, open_position=pos_meta)

        if not side:
            sess["sticky_best"] = None
            sess["alts"] = []
            sess["rank_meta"] = {}
            when_out = when_state_machine.step(
                sess.get("when_state") or "WAIT",
                snapshot=snapshot_base,
                best=None,
                has_open_position=False,
                cooldown_bars_left=int(sess.get("cooldown_bars_left") or 0),
                signal_lock=False,
            )
            sess["when_state"] = when_out["state"]
            sess["signal_lock"] = when_out["signal_lock"]
            sess["cooldown_bars_left"] = when_out["cooldown_bars_left"]
            sess["last_bar_time"] = bar_time
            sess["last_cpr_fp"] = cpr_fp
            sess["last_pb_fp"] = pb_fp
            sess["updated_at"] = time.time()
            packet = _build_packet(
                sess,
                when_out=when_out,
                context_line=context_line or "No side",
                spot=spot_n,
                cpr_rules=cpr_rules,
                side="",
                playbook=playbook,
                open_position=pos_meta,
            )
            packet["available"] = True
            packet["reason"] = (mtf_perm.get("reason") if mtf_perm else None) or "no_side"
            packet = _finalize(packet)
            sess["last_packet"] = packet
            return packet

        ranked = strike_ranker.rank_strikes(
            symbol=sym,
            spot=spot_n,
            side=side,
            oc_data=oc_data,
            strike_round=strike_round,
        )
        sess["rank_meta"] = {
            "expected_move": ranked.get("expected_move"),
            "target_lo": ranked.get("target_lo"),
            "target_hi": ranked.get("target_hi"),
            "target_mid": ranked.get("target_mid"),
            "sl_premium_loss": ranked.get("sl_premium_loss"),
            "reason": ranked.get("reason"),
        }
        top = list(ranked.get("top") or [])

        freeze = bool(sess.get("signal_lock")) and when_state_machine.normalize_state(
            sess.get("when_state")
        ) == "TRIGGERED"
        sticky = sess.get("sticky_best")
        side_flip = bool(sticky and str(sticky.get("side") or "").upper() != side)
        if side_flip:
            freeze = False
            _clear_signal_event(sess)
        # A-Zone band shifted (e.g. active moved to lower zone) → note + unlock sticky/bubble
        az_shift = None
        cur_zone = az.get("active_zone") if isinstance(az.get("active_zone"), dict) else {}
        cur_zid = cur_zone.get("id")
        prev_zid = sess.get("azone_active_id")
        if prev_zid is not None and cur_zid is not None and prev_zid != cur_zid:
            az_shift = {
                "from_id": prev_zid,
                "to_id": cur_zid,
                "direction": "DOWN" if _num(cur_zid) < _num(prev_zid) else "UP",
                "active": {
                    "low": cur_zone.get("low"),
                    "high": cur_zone.get("high"),
                    "eq_50": cur_zone.get("eq_50"),
                },
                "support": (az.get("support_zone") or {}).get("low"),
                "resistance": (az.get("resistance_zone") or {}).get("high"),
            }
            sess["azone_shift"] = az_shift
            sess["move_bubble"] = None
            sess["bubble_filled"] = False
            freeze = False
            _clear_signal_event(sess)
        if cur_zid is not None:
            sess["azone_active_id"] = cur_zid
        sess["last_spot"] = spot_n

        force_sticky = bool(az_shift) or force_refresh_strikes
        if freeze and sticky and not force_sticky:
            _update_sticky_ltp(sticky, oc_data, side)
        elif force_sticky or side_flip or _should_refresh_sticky(
            sticky, top, side, sess, spot=spot_n, strike_round=strike_round,
        ):
            if top:
                sess["sticky_best"] = _candidate_from_row(top[0], sess["rank_meta"])
                sess["alts"] = [_candidate_from_row(r, sess["rank_meta"]) for r in top[1:3]]
            else:
                sess["sticky_best"] = None
                sess["alts"] = []
        else:
            if sticky:
                _update_sticky_ltp(sticky, oc_data, side)
                if sticky.get("sl_premium_loss") is None:
                    sticky["sl_premium_loss"] = sess["rank_meta"].get("sl_premium_loss")
                sess["alts"] = [
                    _candidate_from_row(r, sess["rank_meta"])
                    for r in top
                    if abs(_num(r.get("strike")) - _num(sticky.get("strike"))) > 0.1
                ][:2]

        best = sess.get("sticky_best")
        # Never keep a far OTM/ITM sticky on the packet — fall back to ATM window
        far_lim = min((strike_ranker.STRIKE_SCAN_RADIUS + 1) * max(strike_round, 1), max(3 * strike_round, 200))
        if best and abs(_num(best.get("strike")) - spot_n) > far_lim:
            best = None
            sess["sticky_best"] = None
        if (not best or _num(best.get("strike")) <= 0) and top:
            best = _candidate_from_row(top[0], sess["rank_meta"])
            sess["sticky_best"] = best
        if (not best or _num(best.get("strike")) <= 0) and spot_n > 0:
            atm = round(spot_n / max(strike_round, 1)) * strike_round
            best = {
                "strike": atm,
                "side": side,
                "premium": seed_ce if side == "CE" else seed_pe,
                "ltp": seed_ce if side == "CE" else seed_pe,
                "delta": 0.5,
                "fit": "ATM",
                "score": 0,
            }
            sess["sticky_best"] = best
        # Canonical strike: rebuild Gann ticket + buy_ok on sticky_best (not ATM seed)
        if best and side in ("CE", "PE"):
            seed_for_side = seed_ce if side == "CE" else seed_pe
            a_zone.bind_selected_strike(
                az,
                strike=_num(best.get("strike")),
                premium_ltp=_num(best.get("premium") or best.get("ltp")),
                seed_ltp=_num(seed_for_side or best.get("premium") or best.get("ltp")),
                delta=_num(best.get("delta"), 0.5) or 0.5,
                spot=spot_n,
            )
            # Refresh gates that depend on post-bind buy_ok
            mtf_perm["setup_valid"] = bool(az.get("setup_valid"))
            mtf_perm["reason"] = az.get("reason") or mtf_perm.get("reason") or ""
            mtf_setup_valid = bool(az.get("setup_valid"))
            snapshot_base["a_zone_buy_ok"] = bool(az.get("buy_ok"))
            if az.get("buy_ok"):
                playbook = dict(playbook or {})
                playbook["enter_ok"] = True
                playbook["arm"] = True
                playbook["side"] = side
                playbook["playbook"] = "A_ZONE"
                playbook["playbook_label"] = f"A-Zone {az.get('phase')}"
            elif not az.get("buy_ok") and playbook.get("playbook") == "A_ZONE":
                # ATM may have been buy_ok; ranked LTP may not — clear enter
                playbook = dict(playbook or {})
                playbook["enter_ok"] = False

        # MoveBubble + square-scalp plan (gated; premium engine dark without bubble)
        _move_bubble: Optional[Dict[str, Any]] = None
        _square_scalp: Optional[Dict[str, Any]] = None
        _bubble_15m: Optional[Dict[str, Any]] = None
        _sq_probe: Dict[str, Any] = {}
        _stamp_square_scalp(
            _sq_probe,
            sess,
            az=az,
            best=best if isinstance(best, dict) else None,
            seed_ce=seed_ce,
            seed_pe=seed_pe,
            spot=spot_n,
            symbol=sym,
            candles=candles,
            candles_1m=candles_1m,
            order_blocks=order_blocks,
            cpr_rules=cpr_rules,
            order_flow=order_flow,
        )
        _move_bubble = _sq_probe.get("move_bubble") if isinstance(_sq_probe.get("move_bubble"), dict) else None
        _square_scalp = _sq_probe.get("square_scalp") if isinstance(_sq_probe.get("square_scalp"), dict) else None
        _bubble_15m = _sq_probe.get("bubble_15m") if isinstance(_sq_probe.get("bubble_15m"), dict) else None
        _m1_setup = _sq_probe.get("m1_setup") if isinstance(_sq_probe.get("m1_setup"), dict) else None
        if (
            _m1_setup
            and not _m1_setup.get("place_ok")
            and str(_m1_setup.get("bubble_state") or "").upper() in ("ACTIVE", "ARMED")
            and az.get("buy_ok")
        ):
            az["buy_ok"] = False
            az["reason"] = "frozen_rules_wait"

        snapshot = dict(snapshot_base)
        snapshot["bias"] = side
        # A-Zone buy_ok drives TRIGGER; approaching with setup_valid arms
        if az.get("buy_ok"):
            snapshot["trigger_ok"] = True
            playbook["enter_ok"] = True
        elif az.get("setup_valid") and az.get("phase") in (
            "APPROACHING", "EDGE_TOUCH", "PULLBACK_OK", "EDGE_REJECT", "BREAK_OUT", "IN_RANGE"
        ):
            playbook["arm"] = True
            snapshot["playbook"] = playbook

        when_out = when_state_machine.step(
            sess.get("when_state") or "WAIT",
            snapshot=snapshot,
            best=best,
            has_open_position=False,
            cooldown_bars_left=int(sess.get("cooldown_bars_left") or 0),
            signal_lock=bool(sess.get("signal_lock")),
        )
        # Fast-path: A-Zone buy_ok → force TRIGGERED/ENTER timing for cockpit
        if az.get("buy_ok") and best and not pos_meta:
            when_out = dict(when_out)
            when_out["state"] = "TRIGGERED"
            when_out["ui_timing"] = "ENTER"
            when_out["signal_lock"] = True
            sess["when_state"] = "TRIGGERED"
            sess["signal_lock"] = True
        else:
            sess["when_state"] = when_out["state"]
            sess["signal_lock"] = when_out["signal_lock"]
        sess["cooldown_bars_left"] = when_out["cooldown_bars_left"]
        if when_out.get("signal"):
            sess["last_signal"] = when_out["signal"]
        sess["last_bar_time"] = bar_time
        sess["last_cpr_fp"] = cpr_fp
        sess["last_pb_fp"] = pb_fp
        sess["updated_at"] = time.time()
        packet = _build_packet(
            sess,
            when_out=when_out,
            context_line=context_line,
            spot=spot_n,
            cpr_rules=cpr_rules,
            side=side,
            playbook=playbook,
            open_position=pos_meta,
        )
        # Stamp A-Zone before freeze so ticket/side are available
        packet["a_zone"] = az
        if az_shift:
            packet["azone_shift"] = az_shift
        elif sess.get("azone_shift"):
            # Keep last shift note briefly for UI (cleared on next unrelated tick after 2 min)
            packet["azone_shift"] = sess.get("azone_shift")
        if isinstance(az.get("ticket"), dict):
            packet["a_zone_ticket"] = az["ticket"]
        if _move_bubble is not None:
            packet["move_bubble"] = _move_bubble
        if _square_scalp is not None:
            packet["square_scalp"] = _square_scalp
        if _bubble_15m is not None:
            packet["bubble_15m"] = _bubble_15m
        if _m1_setup is not None:
            packet["m1_setup"] = _m1_setup
        # Engine stamp fields (active_engine, pricing ticket, chain, regime)
        for _k in (
            "active_engine",
            "pricing_ticket",
            "pricing_alerts",
            "bubble_chain",
            "day_regime",
            "reclaim_abort",
        ):
            if _k in _sq_probe:
                packet[_k] = _sq_probe[_k]
        if isinstance(cpr_rules, dict) and cpr_rules:
            packet["cpr_rules"] = cpr_rules
        if isinstance(order_flow, dict) and order_flow:
            packet["order_flow"] = order_flow
        if market_regime:
            packet["market_regime"] = market_regime
        if mtf_perm:
            packet["mtf_permission"] = mtf_perm
            packet["setup_score"] = mtf_perm.get("setup_score")
        live_confidence.attach_live_confidence(
            packet,
            side=side,
            market_regime=market_regime or packet.get("market_regime"),
        )
        live_ok = int(_num(packet.get("live_confidence_pct"))) >= live_conf_min()
        ui_timing = str(when_out.get("ui_timing") or when_out.get("state") or "").upper()
        if (
            (ui_timing in ("ENTER", "TRIGGERED") or az.get("buy_ok"))
            and not pos_meta
            and not abort_now
            and bool(az.get("buy_ok"))
            and live_ok
        ):
            if not (sess.get("signal_event") or {}).get("active"):
                _freeze_buy_event(sess, packet=packet, bar_time=bar_time)
        elif abort_now or pos_meta or not az.get("buy_ok"):
            if abort_now or pos_meta:
                _clear_signal_event(sess)

        packet = _finalize(packet)
        sess["last_packet"] = packet
        return packet


def _should_refresh_sticky(
    sticky: Optional[Dict[str, Any]],
    top: List[Dict[str, Any]],
    side: str,
    sess: Dict[str, Any],
    *,
    spot: float = 0.0,
    strike_round: float = 50.0,
) -> bool:
    if not sticky or not sticky.get("strike"):
        return True
    if str(sticky.get("side") or "").upper() != side:
        sess["beat_count"] = 0
        sess["beat_strike"] = None
        return True
    # Hard unlock: sticky far from live spot (e.g. 22100 vs 22600)
    sticky_k = _num(sticky.get("strike"))
    spot_n = _num(spot) or _num(sess.get("last_spot"))
    step = max(_num(strike_round, 50.0), 1.0)
    # Cap unlock distance at ~3 steps or 200pts — never allow ATM-5 deep ITM sticky
    max_dist = min((float(strike_ranker.STRIKE_SCAN_RADIUS) + 1.0) * step, max(3.0 * step, 200.0))
    if sticky_k > 0 and spot_n > 0 and abs(sticky_k - spot_n) > max_dist:
        sess["beat_count"] = 0
        sess["beat_strike"] = None
        return True
    if not top:
        return False
    best = top[0]
    # sticky not in current ATM window / top3 → unlock immediately
    still = next((r for r in top if abs(_num(r.get("strike")) - sticky_k) < 0.1), None)
    if still is None:
        sess["beat_count"] = 0
        sess["beat_strike"] = None
        return True
    if str(best.get("fit")) == "Hard" and str(sticky.get("fit")) == "Hard":
        return True
    # Clear margin for consecutive bars
    if abs(_num(best.get("strike")) - sticky_k) > 0.1:
        if _num(best.get("score")) >= _num(sticky.get("score")) + _STICKY_SCORE_MARGIN:
            if sess.get("beat_strike") == best.get("strike"):
                sess["beat_count"] = int(sess.get("beat_count") or 0) + 1
            else:
                sess["beat_strike"] = best.get("strike")
                sess["beat_count"] = 1
            if int(sess["beat_count"]) >= _STICKY_BEAT_BARS:
                sess["beat_count"] = 0
                sess["beat_strike"] = None
                return True
            return False
        sess["beat_count"] = 0
        sess["beat_strike"] = None
        return False
    sess["beat_count"] = 0
    sess["beat_strike"] = None
    return False


def _update_sticky_ltp(sticky: Dict[str, Any], oc_data: Dict[str, Any], side: str) -> None:
    strike = _num(sticky.get("strike"))
    if strike <= 0:
        return
    row = None
    for key, raw in (oc_data or {}).items():
        try:
            if abs(float(key) - strike) < 0.1:
                row = raw
                break
        except (TypeError, ValueError):
            continue
    if not row:
        return
    leg = (row.get("ce") or row.get("CE") or {}) if side == "CE" else (row.get("pe") or row.get("PE") or {})
    for k in ("last_price", "LTP", "ltp"):
        px = _num(leg.get(k))
        if px > 0:
            sticky["premium"] = round(px, 2)
            break


def _attach_insight(
    packet: Dict[str, Any],
    *,
    spot: float,
    cpr_rules: Dict[str, Any],
    side: str = "",
    playbook: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    pb = playbook if playbook is not None else packet.get("playbook_detail")
    insight = market_insight.build_insight(
        spot=spot,
        cpr_rules=cpr_rules,
        side=side or str(packet.get("side") or ""),
        timing=str(packet.get("timing") or ""),
        playbook=pb if isinstance(pb, dict) else None,
    )
    packet["insight"] = insight
    if insight.get("headline"):
        packet["context"] = insight["headline"]
    packet["structure"] = insight.get("structure") or cpr_rules.get("structure")
    if isinstance(pb, dict):
        packet["playbook"] = pb.get("playbook")
        packet["playbook_detail"] = pb
        packet["break_quality"] = (pb.get("break_quality") or {}).get("quality")
        packet["playbook_mode"] = pb.get("mode")
    return packet


def _build_packet(
    sess: Dict[str, Any],
    *,
    when_out: Dict[str, Any],
    context_line: str,
    spot: float = 0.0,
    cpr_rules: Optional[Dict[str, Any]] = None,
    side: str = "",
    playbook: Optional[Dict[str, Any]] = None,
    open_position: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    best = sess.get("sticky_best")
    timing = when_out.get("ui_timing") or when_out.get("state") or "WAIT"
    action = when_out.get("ui_action") or ""
    em = (sess.get("rank_meta") or {}).get("expected_move") or {}
    target_lo = (sess.get("rank_meta") or {}).get("target_lo")
    target_hi = (sess.get("rank_meta") or {}).get("target_hi")
    pb = playbook or {}

    packet = {
        "available": True,
        "symbol": sess.get("symbol"),
        "timing": timing,
        "when_state": when_out.get("state"),
        "action": action,
        "context": context_line,
        "side": (best or {}).get("side") or side or pb.get("side") or "",
        "best": best,
        "alts": sess.get("alts") or [],
        "signal": when_out.get("signal") or sess.get("last_signal"),
        "signal_lock": bool(when_out.get("signal_lock")),
        "cooldown_bars_left": when_out.get("cooldown_bars_left"),
        "expected_move": em,
        "target_lo": target_lo,
        "target_hi": target_hi,
        "target_mid": (sess.get("rank_meta") or {}).get("target_mid"),
        "sl_premium_loss": (sess.get("rank_meta") or {}).get("sl_premium_loss"),
        "bar_time": sess.get("last_bar_time"),
        "updated_at": sess.get("updated_at"),
        "cpr_stage": (cpr_rules or {}).get("stage"),
        "cpr_bias": (cpr_rules or {}).get("bias"),
        "event_level": (cpr_rules or {}).get("event_level"),
        "event_price": (cpr_rules or {}).get("event_price") or pb.get("event_price"),
        "path": (cpr_rules or {}).get("path"),
        "playbook": pb.get("playbook") or when_out.get("playbook"),
        "playbook_mode": pb.get("mode"),
        "break_quality": (pb.get("break_quality") or {}).get("quality"),
        "playbook_detail": pb,
        "open_position": open_position,
        "has_open_position": bool(open_position),
        "signal_event": sess.get("signal_event"),
    }
    return _attach_insight(packet, spot=spot, cpr_rules=cpr_rules or {}, side=side, playbook=pb)



def get_last_packet(symbol: str) -> Optional[Dict[str, Any]]:
    sess = _session(symbol)
    with _LOCK:
        return dict(sess["last_packet"]) if sess.get("last_packet") else None


