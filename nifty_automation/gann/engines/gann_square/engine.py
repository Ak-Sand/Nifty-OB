"""Gann square setup engine — m1 permission + square_scalp E→T (no pricing)."""

from __future__ import annotations

from typing import Any, Dict

from gann import bubble_chain, square_scalp
from gann.engines.common import _num, prepare_m1_context
from gann.engines.protocol import EngineContext


class GannSquareEngine:
    name = "gann_square"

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
        packet["pricing_ticket"] = None
        packet["pricing_alerts"] = []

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
            use_gann_need_pts=True,
        )
        if work is None:
            return

        side = str(work["side"])
        ltp_ce = float(work["ltp_ce"])
        ltp_pe = float(work["ltp_pe"])
        strike = float(work["strike"])
        m1_bars = work["m1_bars"]
        regime = work["regime"]
        m1 = work["m1"]
        prep = work["prep"]

        az_gated = dict(az or {})
        az_gated["bubble_prep"] = prep

        filled = bool(sess.get("bubble_filled"))
        out = square_scalp.evaluate_best_side(
            az=az_gated,
            preferred_side=side,
            seed_ce=seed_ce if seed_ce > 0 else ltp_ce,
            seed_pe=seed_pe if seed_pe > 0 else ltp_pe,
            ltp_ce=ltp_ce if ltp_ce > 0 else seed_ce,
            ltp_pe=ltp_pe if ltp_pe > 0 else seed_pe,
            strike=strike,
            delta_ce=_num((best or {}).get("delta"), 0.5) or 0.5,
            delta_pe=_num((best or {}).get("delta"), 0.5) or 0.5,
            spot=spot,
            sess_bubble=sess.get("move_bubble") if isinstance(sess.get("move_bubble"), dict) else None,
            symbol=symbol,
            filled=filled,
            bubble_prep=prep,
        )
        bub = out.get("move_bubble") if isinstance(out.get("move_bubble"), dict) else {}
        if bub.get("active") or bub.get("status") in ("ACTIVE", "PREPARE", "FILLED", "EXPIRED", "KILLED"):
            sess["move_bubble"] = {
                "id": bub.get("id"),
                "side": bub.get("side") or out.get("side"),
                "status": bub.get("status"),
                "phase": bub.get("phase"),
                "opened_at": bub.get("opened_at"),
                "validate_until": bub.get("validate_until"),
                "entry_plan": bub.get("entry_plan") or out.get("entry"),
                "target_plan": bub.get("target_plan") or out.get("target"),
                "need_pts": bub.get("need_pts"),
            }
            if bub.get("status") == "FILLED":
                sess["bubble_filled"] = True
        elif bub.get("status") == "IDLE":
            sess["move_bubble"] = None
        packet["move_bubble"] = bub
        packet["square_scalp"] = out

        chain_state = sess.get("bubble_chain") if isinstance(sess.get("bubble_chain"), dict) else None
        max_sq = int(regime.get("max_squares") or m1.get("max_squares") or 1)
        if out.get("ok") and _num(out.get("entry")) > 0:
            e0 = _num(out.get("entry"))
            lad = out.get("ladder") if isinstance(out.get("ladder"), dict) else {}
            targets = []
            tcur = e0
            for _ in range(max(1, max_sq)):
                nxt = square_scalp.next_square(tcur, lad)
                if nxt <= tcur:
                    break
                targets.append(nxt)
                tcur = nxt
            if not chain_state or not chain_state.get("active"):
                chain_state = bubble_chain.init_chain(
                    entry=e0,
                    squares=targets,
                    max_squares=max_sq,
                    side=str(out.get("side") or side),
                )
            else:
                chain_state = bubble_chain.evaluate_chain(
                    chain_state,
                    premium_ltp=_num(out.get("ltp") or (ltp_ce if side == "CE" else ltp_pe)),
                )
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
                    chain_state["reason"] = sab.get("reason")
            sess["bubble_chain"] = chain_state
            packet["bubble_chain"] = chain_state
            if chain_state.get("trail_sl"):
                out = dict(out)
                plan = dict(out.get("premium_plan") or {})
                plan["trail_sl"] = chain_state.get("trail_sl")
                plan["max_squares"] = max_sq
                plan["square_hit"] = chain_state.get("square_hit")
                plan["chain_action"] = chain_state.get("action")
                out["premium_plan"] = plan
                packet["square_scalp"] = out
        elif chain_state and chain_state.get("active"):
            mark = ltp_ce if str(chain_state.get("side")) == "CE" else ltp_pe
            chain_state = bubble_chain.evaluate_chain(chain_state, premium_ltp=mark)
            if int(chain_state.get("square_hit") or 0) >= 1:
                sab = bubble_chain.structure_abort(
                    side=str(chain_state.get("side") or ""),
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

        if out.get("side") in ("CE", "PE"):
            packet["side"] = out["side"]


ENGINE = GannSquareEngine()
