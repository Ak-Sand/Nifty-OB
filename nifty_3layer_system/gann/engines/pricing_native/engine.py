"""Pricing-native setup engine — m1 permission + Δ/γ tickets (no Gann E→T)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from gann import bubble_chain, pricing_oracle
from gann.engines.common import _num, prepare_m1_context
from gann.engines.protocol import EngineContext


class PricingNativeEngine:
    name = "pricing_native"

    def stamp(self, ctx: EngineContext) -> None:
        packet = ctx["packet"]
        sess = ctx["sess"]
        az = ctx.get("az") or {}
        best = ctx.get("best")
        seed_ce = float(ctx.get("seed_ce") or 0)
        seed_pe = float(ctx.get("seed_pe") or 0)
        spot = float(ctx.get("spot") or 0)
        symbol = str(ctx.get("symbol") or "")

        packet["active_engine"] = self.name

        work = prepare_m1_context(
            packet=packet,
            sess=sess,
            az=az if isinstance(az, dict) else {},
            best=best,
            seed_ce=seed_ce,
            seed_pe=seed_pe,
            spot=spot,
            symbol=symbol,
            candles=ctx.get("candles"),
            candles_1m=ctx.get("candles_1m"),
            order_blocks=ctx.get("order_blocks"),
            cpr_rules=ctx.get("cpr_rules"),
            order_flow=ctx.get("order_flow"),
            use_gann_need_pts=False,
        )
        if work is None:
            return

        side = str(work["side"])
        ltp_ce = float(work["ltp_ce"])
        ltp_pe = float(work["ltp_pe"])
        strike = float(work["strike"])
        room_pts = float(work["room_pts"])
        m1_bars = work["m1_bars"]
        regime = work["regime"]
        m1 = work["m1"]
        prep = work["prep"]

        if m1.get("side") in ("CE", "PE"):
            side = str(m1.get("side")).upper()

        locked = m1.get("locked_magnet") if isinstance(m1.get("locked_magnet"), dict) else {}
        need_for_px = pricing_oracle.resolve_need_pts(
            spot=spot,
            locked_magnet=locked,
            room_pts=room_pts,
            m1_required_pts=_num(m1.get("required_pts")),
            bub_need_pts=_num(work.get("need_pts")),
            side=side,
        )

        mark_ltp = ltp_ce if side == "CE" else ltp_pe
        if mark_ltp <= 0 and isinstance(best, dict):
            mark_ltp = _num(best.get("premium") or best.get("ltp"))

        atr_m1 = 0.0
        if isinstance(m1.get("forecast"), dict):
            atr_m1 = _num(m1["forecast"].get("atr"))
        if atr_m1 <= 0:
            atr_m1 = _num(m1.get("atr"))

        strike_n = _num((best or {}).get("strike") or strike)
        px_ticket = pricing_oracle.build_ticket(
            ltp=mark_ltp,
            need_pts=need_for_px,
            delta=_num((best or {}).get("delta"), 0.5) or 0.5,
            gamma=_num((best or {}).get("gamma")),
            side=side,
            strike=strike_n,
            spot=spot,
            bid=_num((best or {}).get("bid")),
            ask=_num((best or {}).get("ask")),
            iv=_num((best or {}).get("iv")),
            atr_1m=atr_m1,
            magnet_buffer=_num(locked.get("buffer") or locked.get("tol")),
            room_pts=room_pts,
            symbol=symbol,
        )
        packet["pricing_ticket"] = px_ticket
        packet["pricing_alerts"] = list(px_ticket.get("alerts") or [])

        allow = bool(m1.get("allow_1m_entry"))
        near_l = bool(m1.get("spot_near_L") if m1.get("spot_near_L") is not None else True)
        px_ok = bool(px_ticket.get("available"))
        ok = bool(allow and near_l and px_ok and _num(px_ticket.get("entry")) > 0)

        plan = pricing_oracle.attach_to_plan(px_ticket)
        plan["ok"] = ok
        plan["allow_1m_entry"] = allow
        plan["spot_near_L"] = near_l
        plan["blocks_entry"] = bool(px_ticket.get("blocks_entry"))

        bub_state = str(m1.get("bubble_state") or m1.get("status") or "IDLE").upper()
        if bub_state in ("ACTIVE", "ARMED", "VALID"):
            bub_status = "ACTIVE" if allow else "PREPARE"
        elif bub_state in ("FORMING", "PREPARE"):
            bub_status = "PREPARE"
        else:
            bub_status = "IDLE"

        # Only publish tradeable E/T on the bubble when economics clear
        entry_plan = px_ticket.get("entry") if px_ok else None
        target_plan = px_ticket.get("target") if px_ok else None

        bub = {
            "active": bub_status in ("ACTIVE", "PREPARE"),
            "status": bub_status,
            "side": side,
            "phase": str(m1.get("mode") or ""),
            "room_pts": round(room_pts, 1),
            "need_pts": round(need_for_px, 1),
            "space_ok": need_for_px <= 0 or room_pts >= need_for_px * 0.75,
            "quality": str(m1.get("quality") or "NONE"),
            "mins_left": _num(m1.get("mins_left")),
            "reason": m1.get("reason") or ("pricing_ok" if ok else "wait"),
            "engine": self.name,
            "location": str((m1.get("level") or {}).get("label") or ""),
            "entry_plan": entry_plan,
            "target_plan": target_plan,
        }
        if bub_status in ("ACTIVE", "PREPARE", "FILLED", "EXPIRED", "KILLED"):
            sess["move_bubble"] = {
                "id": m1.get("id"),
                "side": side,
                "status": bub_status,
                "phase": bub.get("phase"),
                "opened_at": m1.get("opened_at"),
                "entry_plan": bub.get("entry_plan"),
                "target_plan": bub.get("target_plan"),
                "need_pts": bub.get("need_pts"),
            }
        else:
            sess["move_bubble"] = None
        packet["move_bubble"] = bub

        soft = px_ticket.get("soft") if isinstance(px_ticket.get("soft"), dict) else {}
        if ok:
            reason = "pricing_ok"
        elif not px_ok and soft.get("thin_runway"):
            reason = "pricing_thin_runway"
        elif not px_ok and soft.get("low_rr"):
            reason = "pricing_low_rr"
        elif not px_ok:
            reason = "pricing_unavailable"
        elif not allow:
            reason = "wait_reject_delta"
        elif not near_l:
            reason = "wait_spot_near_L"
        else:
            reason = "pricing_unavailable"

        out: Dict[str, Any] = {
            "ok": ok,
            "reason": reason,
            "side": side,
            "strike": strike_n or None,
            # Top-level entry/target only when tradeable — avoids ARMED on thin junk
            "entry": entry_plan,
            "target": target_plan,
            "sl": px_ticket.get("sl") if px_ok else None,
            "ltp": px_ticket.get("mark") or mark_ltp,
            "premium_plan": plan,
            "ticket_engine": self.name,
            "engine": self.name,
            "bubble_active": bool(bub.get("active")),
            "move_bubble": bub,
            "gann_step": 0,
            "step_tag": "pricing",
            "blocks_entry": bool(px_ticket.get("blocks_entry")),
        }
        packet["square_scalp"] = out

        # Chain from pricing T1 / T only — never gann ladder
        chain_state = sess.get("bubble_chain") if isinstance(sess.get("bubble_chain"), dict) else None
        max_sq = int(regime.get("max_squares") or m1.get("max_squares") or 1)
        mark = _num(px_ticket.get("mark") or mark_ltp)

        if ok and _num(px_ticket.get("entry")) > 0 and _num(px_ticket.get("target")) > _num(px_ticket.get("entry")):
            squares: List[float] = []
            if _num(px_ticket.get("t1")) > _num(px_ticket.get("entry")):
                squares.append(_num(px_ticket.get("t1")))
            tgt = _num(px_ticket.get("target"))
            if tgt and tgt not in squares:
                squares.append(tgt)
            hit = int((chain_state or {}).get("square_hit") or 0)
            if (not chain_state or not chain_state.get("active")) and hit <= 0 and squares:
                chain_state = bubble_chain.init_chain(
                    entry=_num(px_ticket.get("entry")),
                    squares=squares,
                    max_squares=min(max_sq, len(squares)),
                    side=side,
                )
            elif chain_state and chain_state.get("active"):
                chain_state = bubble_chain.evaluate_chain(chain_state, premium_ltp=mark)
            if chain_state and int(chain_state.get("square_hit") or 0) >= 1:
                sab = bubble_chain.structure_abort(
                    side=str(chain_state.get("side") or side),
                    candles_1m=m1_bars,
                    square_hit=int(chain_state.get("square_hit") or 0),
                )
                chain_state["structure"] = sab
                if sab.get("abort"):
                    chain_state["action"] = "STRUCTURE_ABORT"
                    chain_state["active"] = False
                    chain_state["status"] = "STRUCTURE_ABORT"
                    chain_state["reason"] = sab.get("reason")
            if chain_state:
                sess["bubble_chain"] = chain_state
                packet["bubble_chain"] = chain_state
                if chain_state.get("trail_sl"):
                    plan = dict(out.get("premium_plan") or {})
                    plan["trail_sl"] = chain_state.get("trail_sl")
                    plan["max_squares"] = max_sq
                    plan["square_hit"] = chain_state.get("square_hit")
                    plan["chain_action"] = chain_state.get("action")
                    out = dict(out)
                    out["premium_plan"] = plan
                    packet["square_scalp"] = out
            else:
                packet["bubble_chain"] = None
        elif chain_state and chain_state.get("active"):
            chain_state = bubble_chain.evaluate_chain(chain_state, premium_ltp=mark)
            if int(chain_state.get("square_hit") or 0) >= 1:
                sab = bubble_chain.structure_abort(
                    side=str(chain_state.get("side") or side),
                    candles_1m=m1_bars,
                    square_hit=int(chain_state.get("square_hit") or 0),
                )
                chain_state["structure"] = sab
                if sab.get("abort"):
                    chain_state["action"] = "STRUCTURE_ABORT"
                    chain_state["active"] = False
                    chain_state["status"] = "STRUCTURE_ABORT"
            sess["bubble_chain"] = chain_state
            packet["bubble_chain"] = chain_state
        else:
            packet["bubble_chain"] = chain_state

        if side in ("CE", "PE"):
            packet["side"] = side


ENGINE = PricingNativeEngine()
