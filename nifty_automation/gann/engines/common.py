"""Shared prep for setup engines: side, room, regime, m1 permission brain."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from gann import bubble_prep_15m, day_regime, m1_setup_engine, mtf_bias, square_scalp


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return float(default)


def resolve_side_and_ltps(
    *,
    packet: Dict[str, Any],
    az: Dict[str, Any],
    best: Optional[Dict[str, Any]],
    seed_ce: float,
    seed_pe: float,
) -> Tuple[str, float, float, float]:
    """Return (side, ltp_ce, ltp_pe, strike)."""
    side = str(
        (best or {}).get("side")
        or az.get("side")
        or packet.get("side")
        or ""
    ).upper()
    strike = _num((best or {}).get("strike"))
    ltp_best = _num((best or {}).get("premium") or (best or {}).get("ltp"))
    decision = packet.get("decision") if isinstance(packet.get("decision"), dict) else {}
    ltp_ce = _num(decision.get("ce_ltp") or seed_ce)
    ltp_pe = _num(decision.get("pe_ltp") or seed_pe)
    if side == "CE" and ltp_best > 0:
        ltp_ce = ltp_best
    elif side == "PE" and ltp_best > 0:
        ltp_pe = ltp_best
    if side not in ("CE", "PE"):
        side = "CE" if _num(seed_ce) >= _num(seed_pe) else "PE"
    if az.get("continuation") and str(az.get("side") or "").upper() in ("CE", "PE"):
        side = str(az.get("side")).upper()
    return side, ltp_ce, ltp_pe, strike


def idle_no_side(packet: Dict[str, Any], sess: Dict[str, Any]) -> None:
    packet["move_bubble"] = {
        "active": False,
        "status": "IDLE",
        "reason": "no_side",
        "room_pts": 0,
        "need_pts": 0,
        "space_ok": False,
        "quality": "NONE",
        "mins_left": 0,
    }
    packet["square_scalp"] = {"ok": False, "reason": "no_side", "bubble_active": False}
    packet["bubble_15m"] = sess.get("bubble_15m") or {"status": "IDLE", "reason": "no_side"}
    packet["m1_setup"] = sess.get("m1_setup") or {
        "status": "IDLE",
        "reason": "no_side",
        "commentary": "Waiting for side / premiums",
    }
    packet["bubble_chain"] = sess.get("bubble_chain")
    packet["pricing_ticket"] = None
    packet["pricing_alerts"] = []


def prepare_m1_context(
    *,
    packet: Dict[str, Any],
    sess: Dict[str, Any],
    az: Dict[str, Any],
    best: Optional[Dict[str, Any]],
    seed_ce: float,
    seed_pe: float,
    spot: float,
    symbol: str,
    candles: Optional[List[Dict[str, Any]]],
    candles_1m: Optional[List[Dict[str, Any]]],
    order_blocks: Optional[List[Any]],
    cpr_rules: Optional[Dict[str, Any]],
    order_flow: Optional[Dict[str, Any]],
    use_gann_need_pts: bool = False,
) -> Optional[Dict[str, Any]]:
    """Build shared m1 / regime / room state.

    Returns None when no side/premiums (idle stamped).
    Otherwise returns a dict of working vars for the engine stamp body.
    """
    side, ltp_ce, ltp_pe, strike = resolve_side_and_ltps(
        packet=packet, az=az, best=best, seed_ce=seed_ce, seed_pe=seed_pe
    )
    if side not in ("CE", "PE") and max(ltp_ce, ltp_pe, seed_ce, seed_pe) <= 0:
        idle_no_side(packet, sess)
        return None

    room_pts = square_scalp.compute_room_pts(az=az if isinstance(az, dict) else {}, spot=spot)
    need_pts = 0.0
    bub_prev = sess.get("move_bubble") if isinstance(sess.get("move_bubble"), dict) else {}
    if _num(bub_prev.get("need_pts")) > 0:
        need_pts = _num(bub_prev.get("need_pts"))

    cpr = cpr_rules if isinstance(cpr_rules, dict) else (
        packet.get("cpr_rules") if isinstance(packet.get("cpr_rules"), dict) else {}
    )
    oflow = order_flow if isinstance(order_flow, dict) else (
        packet.get("order_flow") if isinstance(packet.get("order_flow"), dict) else {}
    )
    oi = mtf_bias.classify_oi_structure(
        spot=spot,
        oi_liquidity=oflow.get("oi_liquidity") if isinstance(oflow, dict) else None,
        cpr_rules=cpr,
    )

    m1_bars = list(candles_1m or [])
    if len(m1_bars) < 8 and candles:
        m1_bars = list(candles or [])[-40:]

    oi_hist = sess.get("oi_samples") if isinstance(sess.get("oi_samples"), list) else []
    try:
        sample = {
            "ts": time.time(),
            "ce_oi": _num((cpr.get("oi_resist") or {}).get("qty") if isinstance(cpr.get("oi_resist"), dict) else 0),
            "pe_oi": _num((cpr.get("oi_support") or {}).get("qty") if isinstance(cpr.get("oi_support"), dict) else 0),
        }
        if sample["ce_oi"] > 0 or sample["pe_oi"] > 0:
            oi_hist = list(oi_hist[-40:]) + [sample]
            sess["oi_samples"] = oi_hist
    except Exception:
        pass

    regime = day_regime.classify_day_regime(
        spot=spot,
        candles_1m=m1_bars,
        candles_5m=list(candles or []),
        order_blocks=order_blocks,
        oi_samples=oi_hist,
        side_hint=side,
    )
    packet["day_regime"] = regime
    sess["day_regime"] = {
        "regime": regime.get("regime"),
        "max_squares": regime.get("max_squares"),
        "evidence": regime.get("evidence"),
    }

    gann_e, gann_t = 0.0, 0.0
    if use_gann_need_pts:
        seed_for_side = seed_ce if side == "CE" else seed_pe
        if side == "CE" and ltp_ce > 0:
            seed_for_side = seed_for_side or ltp_ce
        if side == "PE" and ltp_pe > 0:
            seed_for_side = seed_for_side or ltp_pe
        if _num(seed_for_side) > 0:
            lad = square_scalp.build_ladder(_num(seed_for_side))
            mark = ltp_ce if side == "CE" else ltp_pe
            gann_e = square_scalp.locate_square(_num(mark) or _num(seed_for_side), lad)
            gann_t = square_scalp.next_square(gann_e, lad)
            if need_pts <= 0 and gann_e > 0 and gann_t > gann_e:
                need_pts = square_scalp.need_index_pts(
                    gann_e, gann_t, _num((best or {}).get("delta"), 0.5) or 0.5
                )

    book_imb = _num(
        (oflow.get("futures") or {}).get("imbalance")
        if isinstance(oflow.get("futures"), dict)
        else oflow.get("imbalance")
    )

    m1 = m1_setup_engine.build_m1_setup(
        spot=spot,
        candles_1m=m1_bars,
        az=az if isinstance(az, dict) else {},
        cpr_rules=cpr,
        order_blocks=order_blocks,
        oi=oi,
        room_pts=room_pts,
        need_pts=need_pts,
        sess_prev=sess.get("m1_setup") if isinstance(sess.get("m1_setup"), dict) else None,
        gann_entry=gann_e if use_gann_need_pts else 0.0,
        gann_target=gann_t if use_gann_need_pts else 0.0,
        delta=_num((best or {}).get("delta"), 0.5) or 0.5,
        symbol=symbol,
        book_imbalance=book_imb,
        regime=regime,
    )
    sess["m1_setup"] = {
        "id": m1.get("id"),
        "bar_time_1m": m1.get("bar_time_1m"),
        "status": m1.get("status"),
        "mode": m1.get("mode"),
        "side": m1.get("side"),
        "bubble_state": m1.get("bubble_state"),
        "opened_at": m1.get("opened_at"),
        "allow_5m_arm": m1.get("allow_5m_arm"),
        "allow_1m_entry": m1.get("allow_1m_entry"),
        "reason": m1.get("reason"),
        "commentary": m1.get("commentary"),
        "score": m1.get("score"),
        "locked_magnet": m1.get("locked_magnet"),
        "frozen_locked_magnet": m1.get("frozen_locked_magnet"),
        "frozen_reactions": m1.get("frozen_reactions"),
        "place_ok": m1.get("place_ok"),
        "reclaim": m1.get("reclaim"),
        "max_squares": m1.get("max_squares"),
        "regime": m1.get("regime"),
    }
    packet["m1_setup"] = m1
    packet["reclaim_abort"] = bool(m1.get("reclaim") and m1.get("locked_magnet"))

    legacy_prep = bubble_prep_15m.build_bubble_prep_15m(
        az=az if isinstance(az, dict) else {},
        spot=spot,
        candles_5m=list(candles or []),
        order_blocks=order_blocks,
        sess_prep=sess.get("bubble_15m_legacy") if isinstance(sess.get("bubble_15m_legacy"), dict) else None,
        room_pts=room_pts,
        need_pts=need_pts,
    )
    sess["bubble_15m_legacy"] = {
        "id": legacy_prep.get("id"),
        "bar_time_15m": legacy_prep.get("bar_time_15m"),
        "status": legacy_prep.get("status"),
        "mode": legacy_prep.get("mode"),
        "side": legacy_prep.get("side"),
    }

    prep = m1
    sess["bubble_15m"] = {
        "id": prep.get("id"),
        "bar_time_15m": prep.get("bar_time_15m"),
        "bar_time_1m": prep.get("bar_time_1m"),
        "status": prep.get("status"),
        "mode": prep.get("mode"),
        "side": prep.get("side"),
        "opened_at": prep.get("opened_at"),
        "allow_5m_arm": prep.get("allow_5m_arm"),
        "allow_1m_entry": prep.get("allow_1m_entry"),
        "reason": prep.get("reason"),
        "commentary": prep.get("commentary"),
        "engine": "m1_setup",
        "locked_magnet": prep.get("locked_magnet"),
        "regime": prep.get("regime"),
        "max_squares": prep.get("max_squares"),
    }
    packet["bubble_15m"] = prep
    if prep.get("side") in ("CE", "PE") and prep.get("status") in ("VALID", "PREPARE"):
        side = str(prep.get("side")).upper()

    return {
        "side": side,
        "ltp_ce": ltp_ce,
        "ltp_pe": ltp_pe,
        "strike": strike,
        "room_pts": room_pts,
        "need_pts": need_pts,
        "m1_bars": m1_bars,
        "regime": regime,
        "m1": m1,
        "prep": prep,
        "gann_e": gann_e,
        "gann_t": gann_t,
    }
