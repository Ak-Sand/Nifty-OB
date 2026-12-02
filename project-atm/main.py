"""ATM factory loop — fixed-time trigger -> Ollama market/strategy -> PoP ranking -> monitor -> rule exit -> repeat."""

from __future__ import annotations

import asyncio
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from loguru import logger

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.entry_agent import entry_decision
from agents.management_agent import review_open
from agents.performance_agent import compute_cfo_summary, distill_lesson
from agents.principal import Principal
from agents.structure_news_agent import structure_signal
from agents.telegram_assistant import answer_user_message
from broker.delta_client import DeltaClient
from config.settings import get_settings
from execution.optimum_exit import evaluate_exit, hours_open, mark_spread_pnl
from execution.spread_executor import SpreadExecutor
from memory.daily_journal import record_daily_entry
from notifications.telegram_bot import (
    TelegramNotifier,
    entry_confirm_buttons,
    flat_menu_buttons,
    flatten_confirm_buttons,
    format_entry_msg,
    format_exit_msg,
    format_market_and_strategies_msg,
    format_monitoring_msg,
    open_position_buttons,
)
from quant.probability_scorer import select_best_strategy
from quant.session_schedule import active_session_slot, in_blackout_window, next_session_trigger_ist
from akash_llm.tools.desk_tools import IST as _IST, build_compact_live_state
from quant.strike_engineer import expiry_code_to_dte
from quant.structure_brief import build_structure_brief
from schemas.contracts import (
    ActiveSpread,
    DeskDecision,
    StrategyName,
    TradePermission,
    TradeRecord,
)
from schemas.rationale import GateResult, StrikePick, TradeRationale
from storage.database import Database


def size_from_equity(equity: float, max_loss_per_lot_est: float, settings) -> int:
    budget = equity * settings.risk_pct_equity
    if max_loss_per_lot_est <= 0:
        return 1
    lots = int(math.floor(budget / max_loss_per_lot_est))
    return max(1, min(settings.max_lots, lots))


async def fetch_market(client: DeltaClient):
    candles = await client.get_candles(symbol="BTCUSD", resolution="1h")
    tickers = await client.get_tickers(contract_types="call_options,put_options", underlying="BTC")
    spot = await _fetch_spot(client, tickers)
    return candles, tickers, spot


async def _fetch_spot(client: DeltaClient, tickers: List[dict]) -> Optional[float]:
    try:
        perp = await client.get_ticker("BTCUSD")
        return float(perp.get("mark_price") or perp.get("close") or perp.get("spot_price"))
    except Exception:
        if tickers:
            try:
                return float(tickers[0].get("spot_price") or 0)
            except (TypeError, ValueError):
                return None
    return None


def _eval_with_plan_summary(ev, contract_value: float) -> dict:
    d = ev.model_dump(exclude={"plan"})
    plan = ev.plan
    denom = max(plan.size * contract_value, 1e-9)
    credit_pts = plan.estimated_credit / denom
    puts = [l for l in plan.legs if l.side == "sell" and l.option_type == "put"]
    calls = [l for l in plan.legs if l.side == "sell" and l.option_type == "call"]
    breakevens = []
    if puts:
        breakevens.append(round(puts[0].strike - credit_pts, 1))
    if calls:
        breakevens.append(round(calls[0].strike + credit_pts, 1))
    d["plan"] = {
        "strategy": plan.strategy.value,
        "expiry": plan.expiry,
        "dte": plan.dte,
        "size": plan.size,
        "estimated_credit": round(plan.estimated_credit, 4),
        "max_loss": round(plan.max_loss, 4),
        "short_strike": plan.short_strike,
        "wing_strike": plan.wing_strike,
        "spot_at_entry": plan.spot_at_entry,
        "breakevens": breakevens,
        "legs": [l.model_dump() for l in plan.legs],
    }
    return d


def _fallback_candidates(brief) -> List[StrategyName]:
    if brief.ema_20 >= brief.ema_50:
        return [StrategyName.BULL_PUT_SPREAD, StrategyName.IRON_CONDOR]
    return [StrategyName.BEAR_CALL_SPREAD, StrategyName.IRON_CONDOR]


async def try_deploy(
    db: Database,
    client: DeltaClient,
    principal: Principal,
    settings,
    force: bool = False,
    now_utc: Optional[datetime] = None,
    notifier: Optional[TelegramNotifier] = None,
    bypass_schedule: bool = False,
    pending_proposals: Optional[dict] = None,
) -> bool:
    ok, reason = principal.can_enter()
    if not ok and not force:
        logger.debug("Entry clock closed: {}", reason)
        return False

    open_spread = await db.get_open_spread()
    if open_spread:
        logger.debug("Already in trade {}; skip deploy", open_spread.get("id"))
        return False

    now = now_utc or datetime.now(timezone.utc)
    last_slot = await db.get_kv("last_trigger_slot")
    should_trigger, slot_key, session_label = active_session_slot(
        now,
        settings.trigger_times_ist,
        window_minutes=settings.trigger_window_minutes,
        last_slot_key=last_slot,
    )
    if not should_trigger and not force and not bypass_schedule:
        logger.debug("Waiting for fixed IST trigger ({}); next={}", session_label, next_session_trigger_ist(now, settings.trigger_times_ist))
        return False

    trigger_lbl = session_label if should_trigger else ("on_demand_scan" if bypass_schedule else "manual_force")
    if slot_key:
        await db.set_kv("last_trigger_slot", slot_key)
    await db.emit(
        "session_trigger",
        {
            "slot_key": slot_key or trigger_lbl,
            "session_label": trigger_lbl,
            "forced": force,
            "next_trigger_ist": next_session_trigger_ist(now, settings.trigger_times_ist),
        },
    )

    candles, tickers, spot = await fetch_market(client)
    await db.save_chain_snapshot("all", float(spot or 0), {"n_tickers": len(tickers)})

    brief = build_structure_brief(candles, tickers, settings, spot_override=spot)
    recent_lessons = await db.recent_lessons(3)
    signal, strat_prov = await structure_signal(
        brief,
        settings,
        session_label=session_label if should_trigger else "manual_force",
        lessons=recent_lessons,
    )
    cycle_id = f"cyc-{int(time.time())}"
    await db.save_decision(cycle_id, "structure", brief.model_dump())
    await db.save_decision(cycle_id, "strategist", {**signal.model_dump(), "_provenance": strat_prov})
    await db.emit("structure_brief", brief.model_dump())

    logger.info(
        "Trigger [{}] Brief: spot={:.0f} cond={} bias={} loc={} candidates={} | strategist_llm={}",
        slot_key or "force",
        brief.spot,
        signal.market_condition,
        brief.htf_bias,
        brief.location,
        [c.value for c in signal.candidate_strategies],
        strat_prov.get("llm_used"),
    )

    candidates = list(signal.candidate_strategies)
    force_reasons: list[str] = []
    if not candidates and force:
        candidates = _fallback_candidates(brief)
        force_reasons.append(f"forced_candidates:{[c.value for c in candidates]}")

    if not candidates:
        logger.info("Strategist proposed no candidate strategies ({}); standing aside", signal.market_condition)
        await db.save_decision(
            cycle_id,
            "desk_outcome",
            {
                "placed": False,
                "status": "NOT_PLACED",
                "session_slot": slot_key or trigger_lbl,
                "spot": brief.spot,
                "market_condition": signal.market_condition,
                "selected_strategy": None,
                "reason": f"LLM/Rules stood aside ({signal.market_condition}): {signal.narrative}",
            },
        )
        await record_daily_entry(
            db,
            "user",
            f"Session {slot_key or trigger_lbl} | BTC Spot ${brief.spot:,.1f} | HTF {brief.htf_bias} | Loc {brief.location} | IV {brief.atm_iv} | RVol {brief.realized_vol_14}",
            title="Market Trigger",
            model_name=settings.ollama_model,
            now_utc=now,
        )
        await record_daily_entry(
            db,
            "assistant",
            f"Condition: {signal.market_condition} | Suggested: None (STAND_ASIDE)\nNarrative: {signal.narrative}",
            title="Strategist Analysis",
            model_name=settings.ollama_model,
            now_utc=now,
        )
        if notifier:
            await notifier.send(
                format_market_and_strategies_msg(
                    slot_label=slot_key or trigger_lbl,
                    brief=brief,
                    signal=signal,
                    strat_prov=strat_prov,
                    evaluations=[],
                    best_eval=None,
                    decision_label="STAND_ASIDE",
                    thesis=signal.narrative,
                ),
                buttons=flat_menu_buttons(),
            )
        return False

    best_eval, all_evals = select_best_strategy(
        tickers,
        brief,
        candidates,
        settings,
        size_fn=lambda per_lot: size_from_equity(principal.state.equity, per_lot, settings),
        equity=principal.state.equity,
        day_pnl=principal.state.day_pnl,
        peak_equity=principal.state.peak_equity,
        kill_switch=principal.state.kill_switch,
        thesis=signal.narrative,
        force=force,
    )

    eval_summaries = [_eval_with_plan_summary(e, float(settings.contract_value)) for e in all_evals]
    await db.save_decision(cycle_id, "probability_scorer", {"evaluations": eval_summaries})
    await db.emit("strategy_evaluations", {"cycle_id": cycle_id, "evaluations": eval_summaries})

    if not best_eval:
        logger.info("No candidate passed PoP (>= {:.0%}) and CRO guardrails: {}", settings.min_win_probability, eval_summaries)
        reasons = "; ".join(
            f"{e['strategy']}: {', '.join(e.get('reject_reasons') or ['rejected'])}" for e in eval_summaries
        ) or "No liquid option chain spreads matched expected move / DTE window"
        await db.save_decision(
            cycle_id,
            "desk_outcome",
            {
                "placed": False,
                "status": "NOT_PLACED",
                "session_slot": slot_key or trigger_lbl,
                "spot": brief.spot,
                "market_condition": signal.market_condition,
                "selected_strategy": None,
                "reason": reasons,
            },
        )
        await record_daily_entry(
            db,
            "user",
            f"Session {slot_key or trigger_lbl} | BTC Spot ${brief.spot:,.1f} | HTF {brief.htf_bias} | Candidates: {[c.value for c in candidates]}",
            title="Market Trigger",
            model_name=settings.ollama_model,
            now_utc=now,
        )
        await record_daily_entry(
            db,
            "assistant",
            f"Condition: {signal.market_condition} | No candidate passed PoP >= {settings.min_win_probability:.0%} & CRO rules.\nEvaluations: {eval_summaries}",
            title="PoP Evaluation (Stand Aside)",
            model_name=settings.ollama_model,
            now_utc=now,
        )
        if notifier:
            await notifier.send(
                format_market_and_strategies_msg(
                    slot_label=slot_key or trigger_lbl,
                    brief=brief,
                    signal=signal,
                    strat_prov=strat_prov,
                    evaluations=all_evals,
                    best_eval=None,
                    decision_label="STAND_ASIDE",
                    thesis="No candidate met PoP and risk thresholds",
                ),
                buttons=flat_menu_buttons(),
            )
        return False

    logger.info(
        "Finalized best strategy: {} | PoP={:.1%} (delta={:.1%}, lognorm={:.1%}) EV={:.3f} score={:.1f}",
        best_eval.strategy.value,
        best_eval.win_probability,
        best_eval.delta_pop,
        best_eval.lognormal_pop,
        best_eval.expected_value,
        best_eval.score,
    )

    enter, thesis, entry_prov = await entry_decision(brief, signal, settings, selected=best_eval)
    decision = principal.decide_entry(enter, thesis)
    await db.save_decision(
        cycle_id,
        "principal",
        {"decision": decision.value, "thesis": thesis, "_provenance": entry_prov},
    )
    logger.info(
        "Principal decision: {} | {} | entry_llm={}",
        decision.value,
        thesis,
        entry_prov.get("llm_used"),
    )

    await_confirm = bool(
        settings.confirm_before_entry
        and notifier is not None
        and pending_proposals is not None
        and not force
        and decision == DeskDecision.ENTER
    )

    if notifier:
        msg_buttons = (
            entry_confirm_buttons(cycle_id)
            if await_confirm
            else (open_position_buttons() if (decision == DeskDecision.ENTER or force) else flat_menu_buttons())
        )
        await notifier.send(
            format_market_and_strategies_msg(
                slot_label=slot_key or trigger_lbl,
                brief=brief,
                signal=signal,
                strat_prov=strat_prov,
                evaluations=all_evals,
                best_eval=best_eval,
                decision_label="AWAITING_CONFIRM" if await_confirm else ("FORCE_ENTER" if (decision != DeskDecision.ENTER and force) else decision.value),
                thesis=thesis,
            ),
            buttons=msg_buttons if (await_confirm or decision != DeskDecision.ENTER) else None,
        )

    if decision != DeskDecision.ENTER and not force:
        await db.save_decision(
            cycle_id,
            "desk_outcome",
            {
                "placed": False,
                "status": "NOT_PLACED",
                "session_slot": slot_key or trigger_lbl,
                "spot": brief.spot,
                "market_condition": signal.market_condition,
                "selected_strategy": best_eval.strategy.value,
                "reason": f"Principal/Entry veto ({decision.value}): {thesis}",
            },
        )
        return False

    plan = best_eval.plan
    plan.thesis = thesis
    if not best_eval.guardrail_passed and force:
        force_reasons.append(f"forced_guardrail_override:{best_eval.reject_reasons}")

    await db.save_decision(
        cycle_id,
        "cro",
        {"accepted": best_eval.guardrail_passed, "reasons": best_eval.reject_reasons},
    )

    perm_map = {
        StrategyName.BULL_PUT_SPREAD: TradePermission.SELL_PUT_SPREAD,
        StrategyName.BEAR_CALL_SPREAD: TradePermission.SELL_CALL_SPREAD,
        StrategyName.IRON_CONDOR: TradePermission.IRON_CONDOR,
    }
    perm_used = perm_map.get(plan.strategy, brief.trade_permission)

    gates = [
        GateResult(name="htf_bias", passed=brief.htf_bias != "conflict", detail=brief.htf_bias),
        GateResult(name="location", passed="location_mismatch" not in brief.gate_failures, detail=brief.location),
        GateResult(
            name="vol_rich",
            passed="vol_not_rich" not in brief.gate_failures,
            detail=f"rvol={brief.realized_vol_14} atm_iv={brief.atm_iv}",
        ),
        GateResult(
            name="win_probability",
            passed=best_eval.win_probability >= settings.min_win_probability,
            detail=f"pop={best_eval.win_probability:.1%} min={settings.min_win_probability:.1%}",
        ),
        GateResult(
            name="dte_window",
            passed=settings.dte_window[0] <= plan.dte <= settings.dte_window[1],
            detail=f"dte={plan.dte} window={settings.dte_window}",
        ),
        GateResult(name="cro", passed=best_eval.guardrail_passed, detail=",".join(best_eval.reject_reasons) or "ok"),
    ]
    for gfail in brief.gate_failures:
        gates.append(GateResult(name=f"brief:{gfail}", passed=False, detail=gfail))

    strike_picks = []
    for leg in plan.legs:
        role = "wing" if leg.side == "buy" else "short"
        reason_txt = (
            f"Nearest {leg.option_type} to {settings.short_delta_target}δ (actual={leg.delta})"
            if role == "short"
            else f"Protection {leg.option_type} wing ≥ ${settings.wing_width_usd:.0f} OTM"
        )
        strike_picks.append(
            StrikePick(
                role=role,
                symbol=leg.symbol,
                strike=leg.strike,
                delta=leg.delta,
                mark=leg.mark_price or leg.limit_price,
                reason=reason_txt,
            )
        )

    llm_used = bool(strat_prov.get("llm_used") or entry_prov.get("llm_used"))
    llm_roles = []
    if strat_prov.get("llm_used"):
        llm_roles.append("strategist")
    if entry_prov.get("llm_used"):
        llm_roles.append("entry")

    steps = [
        f"1. Session trigger fired ({slot_key or 'manual_force'}): Python built StructureBrief.",
        f"2. HTF bias={brief.htf_bias}, location={brief.location}, vol_iv={brief.atm_iv}, rvol={brief.realized_vol_14}.",
        f"3. Strategist ({strat_prov.get('source')}, llm={strat_prov.get('llm_used')}) classified {signal.market_condition} -> {[c.value for c in candidates]}.",
        f"4. Probability Scorer analyzed {len(all_evals)} candidate(s) and picked {plan.strategy.value} (PoP={best_eval.win_probability:.1%}, EV={best_eval.expected_value:.3f}).",
        f"5. Entry ({entry_prov.get('source')}) & Principal decision={decision.value}" + (" [FORCE]" if force_reasons else "") + ".",
        f"6. CRO {'passed' if best_eval.guardrail_passed else 'overridden'} defined-risk checks; wing bought first, then short sold.",
    ]

    rationale = TradeRationale(
        cycle_id=cycle_id,
        session_slot=slot_key or "manual_force",
        llm_used=llm_used,
        llm_model=settings.ollama_model if llm_used else None,
        llm_role="+".join(llm_roles) if llm_roles else "none",
        decision_engine="hybrid_llm_python" if llm_used else "python_rules",
        strategy=plan.strategy.value,
        permission_from_brief=brief.trade_permission.value,
        permission_used=perm_used.value,
        forced=bool(force or force_reasons),
        force_reasons=force_reasons,
        structure={
            "spot": brief.spot,
            "market_condition": signal.market_condition,
            "htf_bias": brief.htf_bias,
            "location": brief.location,
            "dealing_high": brief.dealing_high,
            "dealing_low": brief.dealing_low,
            "equilibrium": brief.equilibrium,
            "ema_20": brief.ema_20,
            "ema_50": brief.ema_50,
            "expected_move": brief.expected_move,
            "atm_iv": brief.atm_iv,
            "realized_vol_14": brief.realized_vol_14,
            "gate_failures": brief.gate_failures,
            "notes": brief.notes,
        },
        gates=gates,
        strategist=signal.model_dump(),
        candidate_evaluations=eval_summaries,
        principal={"decision": decision.value, "thesis": thesis, "forced": bool(force or force_reasons)},
        cro={"accepted": best_eval.guardrail_passed, "reasons": best_eval.reject_reasons},
        strike_rules={
            "target_dte": settings.target_dte,
            "dte_window": list(settings.dte_window),
            "short_delta_target": settings.short_delta_target,
            "wing_width_usd": settings.wing_width_usd,
            "contract_value": settings.contract_value,
            "expiry": plan.expiry,
            "dte": plan.dte,
            "min_win_probability": settings.min_win_probability,
        },
        strikes=strike_picks,
        narrative=thesis,
        summary_steps=steps,
    )
    await db.save_decision(cycle_id, "rationale", rationale.model_dump())
    await db.emit("rationale", rationale.model_dump())

    if await_confirm and pending_proposals is not None:
        pending_proposals[cycle_id] = {"plan": plan, "best_eval": best_eval, "rationale": rationale.model_dump()}
        logger.info("Awaiting 1-tap Telegram confirmation for cycle {}", cycle_id)
        return False

    executor = SpreadExecutor(client, settings)
    spread = await executor.deploy(plan)
    spread.rationale = rationale.model_dump()
    await db.upsert_active_spread(spread.id, spread.model_dump(), "open")
    await db.emit("deploy", spread.model_dump())
    await db.save_decision(
        cycle_id,
        "desk_outcome",
        {
            "placed": True,
            "status": "PLACED",
            "spread_id": spread.id,
            "session_slot": slot_key or trigger_lbl,
            "spot": brief.spot,
            "market_condition": signal.market_condition,
            "selected_strategy": spread.strategy.value,
            "win_probability": best_eval.win_probability,
            "reason": thesis,
        },
    )
    await record_daily_entry(
        db,
        "user",
        f"Session {slot_key or trigger_lbl} | BTC Spot ${brief.spot:,.1f} | HTF {brief.htf_bias} | Candidates: {[c.value for c in candidates]}",
        title="Market Trigger",
        model_name=settings.ollama_model,
        now_utc=now,
    )
    await record_daily_entry(
        db,
        "assistant",
        f"Condition: {signal.market_condition}\nWinner: {spread.strategy.value} (PoP {best_eval.win_probability:.1%})\n"
        f"Entered {spread.id} | Expiry {spread.expiry} | Credit ${spread.entry_credit:.4f} | MaxLoss ${spread.max_loss:.4f}\n"
        f"Narrative: {signal.narrative}",
        title="Trade Entry",
        model_name=settings.ollama_model,
        now_utc=now,
    )
    if notifier:
        await notifier.send(format_entry_msg(spread, best_eval, dry_run=settings.dry_run), buttons=open_position_buttons())
    logger.success(
        "DEPLOYED {} {} short={} wing={} credit={:.2f} max_loss={:.2f} pop={:.1%} size={} llm={}",
        spread.id,
        spread.strategy.value,
        spread.short_strike,
        spread.wing_strike,
        spread.entry_credit,
        spread.max_loss,
        best_eval.win_probability,
        spread.size,
        rationale.llm_used,
    )
    return True


async def manage_open(
    db: Database,
    client: DeltaClient,
    principal: Principal,
    settings,
    candles_cache: Optional[List[dict]] = None,
    notifier: Optional[TelegramNotifier] = None,
    monitor_state: Optional[dict] = None,
) -> None:
    raw = await db.get_open_spread()
    if not raw:
        return
    spread = ActiveSpread.model_validate(raw)

    tickers = await client.get_tickers(contract_types="call_options,put_options", underlying="BTC")
    by_sym = {t.get("symbol"): t for t in tickers}

    def mid(sym: str, fallback: float) -> float:
        t = by_sym.get(sym) or {}
        q = t.get("quotes") or {}
        try:
            if q.get("best_bid") and q.get("best_ask"):
                return (float(q["best_bid"]) + float(q["best_ask"])) / 2.0
            if t.get("mark_price"):
                return float(t["mark_price"])
        except (TypeError, ValueError):
            pass
        return fallback

    shorts = [l for l in spread.legs if l.side == "sell"]
    wings = [l for l in spread.legs if l.side == "buy"]
    if not shorts or not wings:
        return

    for leg in spread.legs:
        leg.mark_price = mid(leg.symbol, leg.mark_price or 0)

    short_m = float(shorts[0].mark_price or 0)
    wing_m = float(wings[0].mark_price or 0)
    spread = mark_spread_pnl(spread, contract_value=settings.contract_value)

    dte = expiry_code_to_dte(spread.expiry) or 0
    exit_dec = evaluate_exit(spread, settings, dte)

    candles = candles_cache if candles_cache is not None else await client.get_candles(symbol="BTCUSD", resolution="1h")
    spot = await _fetch_spot(client, tickers)
    brief = build_structure_brief(candles, tickers, settings, spot_override=spot)
    action, why = review_open(spread, brief)

    for cmd in await db.pending_commands():
        result = principal.apply_command(cmd["command"], cmd.get("payload") or "")
        await db.resolve_command(cmd["id"], "done", result)
        if result == "flatten_requested":
            exit_dec = type(exit_dec)(
                should_exit=True,
                reason="manual",
                credit_captured_pct=spread.credit_captured_pct,
                pnl=spread.pnl,
            )

    if action == "exit_early" and not exit_dec.should_exit:
        exit_dec = type(exit_dec)(
            should_exit=True,
            reason=why,
            credit_captured_pct=spread.credit_captured_pct,
            pnl=spread.pnl,
        )

    await db.upsert_active_spread(spread.id, spread.model_dump(), "open")
    await db.emit(
        "mtm",
        {
            "spread_id": spread.id,
            "strategy": spread.strategy.value,
            "pnl": spread.pnl,
            "credit_captured_pct": spread.credit_captured_pct,
            "entry_credit": spread.entry_credit,
            "max_loss": spread.max_loss,
            "mark": spread.mark,
            "mfe": spread.mfe,
            "mae": spread.mae,
            "dte": dte,
            "action": action,
            "action_why": why,
            "exit": exit_dec.should_exit,
            "exit_reason": exit_dec.reason,
            "short_mark": short_m,
            "wing_mark": wing_m,
            "short_strike": spread.short_strike,
            "wing_strike": spread.wing_strike,
            "tp_capture": settings.tp_capture,
            "stop_fraction": settings.stop_fraction_of_max_loss,
            "spot": brief.spot,
        },
    )
    logger.info(
        "MTM {} pnl={:.2f} captured={:.1%} dte={} action={} exit={}",
        spread.id,
        spread.pnl,
        spread.credit_captured_pct,
        dte,
        action,
        exit_dec.should_exit,
    )

    if notifier and not exit_dec.should_exit:
        st = monitor_state if monitor_state is not None else {}
        now_ts = time.time()
        last_sent = float(st.get("last_tg_at") or 0.0)
        last_act = st.get("last_tg_action")
        if action != last_act or (now_ts - last_sent) >= settings.telegram_monitor_interval_seconds:
            await notifier.send(
                format_monitoring_msg(spread, brief, action, why, dte, settings),
                buttons=open_position_buttons(),
            )
            st["last_tg_at"] = now_ts
            st["last_tg_action"] = action

    if not exit_dec.should_exit:
        return

    executor = SpreadExecutor(client, settings)
    await executor.close(spread)
    record = TradeRecord(
        id=spread.id,
        strategy=spread.strategy,
        expiry=spread.expiry,
        entry_credit=spread.entry_credit,
        exit_debit=spread.mark,
        pnl=spread.pnl,
        hold_hours=hours_open(spread),
        mfe=spread.mfe,
        mae=spread.mae,
        exit_reason=exit_dec.reason,
        thesis=spread.thesis,
        opened_at=spread.opened_at,
        closed_at=datetime.now(timezone.utc),
    )
    repeat, avoid = distill_lesson(record)
    record.lesson_repeat = repeat
    record.lesson_avoid = avoid
    await db.close_spread(record.model_dump())
    await db.save_lesson(record.id, repeat, avoid)
    principal.on_pnl(record.pnl)
    dd = (
        0.0
        if principal.state.peak_equity <= 0
        else (principal.state.peak_equity - principal.state.equity) / principal.state.peak_equity
    )
    if dd >= settings.kill_switch_drawdown_pct:
        principal.state.kill_switch = True
    await db.record_equity(principal.state.equity, dd, note=exit_dec.reason)
    await db.emit("close", record.model_dump())
    await record_daily_entry(
        db,
        "assistant",
        f"Closed {record.id} ({record.strategy.value}) | Reason: {record.exit_reason} | PnL: ${record.pnl:+.4f} | Equity: ${principal.state.equity:.4f}\nLesson: {record.lesson_repeat}",
        title="Trade Exit",
        model_name=settings.ollama_model,
    )
    if notifier:
        await notifier.send(
            format_exit_msg(record, principal.state.equity, dry_run=settings.dry_run),
            buttons=flat_menu_buttons(),
        )
    logger.success(
        "CLOSED {} reason={} pnl={:.2f} equity={:.2f}",
        record.id,
        exit_dec.reason,
        record.pnl,
        principal.state.equity,
    )


async def _build_desk_context(db: Database, principal: Principal, settings) -> dict:
    """Build compact, non-bloated live desk context with exact clock, spread summary, and blackout status."""
    import json as _json

    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(_IST)
    blocked, block_reason = in_blackout_window(
        now_utc,
        settings.us_cash_open_block_utc,
        settings.funding_block_minutes,
    )

    open_raw = await db.get_open_spread()
    open_compact = (
        {k: v for k, v in open_raw.items() if k != "rationale"}
        if isinstance(open_raw, dict)
        else None
    )

    cur = await db.db.execute("SELECT agent, payload, created_at FROM agent_decisions ORDER BY id DESC LIMIT 12")
    decs = await cur.fetchall()
    last_structure = None
    last_strategist = None
    last_evaluations = None
    for agent, payload_raw, _ in decs:
        try:
            obj = _json.loads(payload_raw)
        except Exception:
            continue
        if agent == "structure" and last_structure is None:
            last_structure = {
                k: obj.get(k)
                for k in ("as_of", "spot", "htf_bias", "location", "atm_iv", "realized_vol_14", "adx_14", "rsi_14", "gate_failures")
                if k in obj
            }
        elif agent == "strategist" and last_strategist is None:
            last_strategist = {
                k: obj.get(k)
                for k in ("market_condition", "bias_accepted", "event_risk", "candidate_strategies", "confidence", "narrative")
                if k in obj
            }
        elif agent == "probability_scorer" and last_evaluations is None:
            evals = obj.get("evaluations") or []
            last_evaluations = [
                {k: ev.get(k) for k in ("strategy", "win_probability", "expected_value", "score", "guardrail_passed", "reject_reasons")}
                for ev in evals
                if isinstance(ev, dict)
            ]

    cur = await db.db.execute("SELECT payload FROM closed_trades ORDER BY closed_at DESC")
    rows = await cur.fetchall()
    cfo_full = compute_cfo_summary(
        [_json.loads(r[0]) for r in rows],
        starting_capital=settings.starting_capital,
        current_equity=principal.state.equity,
        monthly_benchmark_pct=settings.monthly_growth_benchmark_pct,
    )
    cfo_compact = {k: v for k, v in cfo_full.items() if k != "cumulative_pnl"}

    base = {
        "now_utc": now_utc.isoformat(),
        "now_ist": now_ist.isoformat(),
        "in_blackout": blocked,
        "blackout_reason": block_reason,
        "mode": "PAPER" if settings.dry_run else "LIVE",
        "equity": principal.state.equity,
        "paused": principal.state.paused,
        "kill_switch": principal.state.kill_switch,
        "next_trigger_ist": next_session_trigger_ist(now_utc, settings.trigger_times_ist),
        "open_spread": open_compact,
        "last_structure": last_structure,
        "last_strategist": last_strategist,
        "last_evaluations": last_evaluations,
        "cfo": cfo_compact,
    }
    compact_state = build_compact_live_state(base, include_raw=False, now_utc=now_utc)
    base["position_status"] = compact_state["position_status"]
    base["open_spread_summary"] = compact_state["open_spread_summary"]
    base["active_guardrails"] = compact_state["active_guardrails"]
    return base


async def _send_status_msg(notifier: TelegramNotifier, db: Database, principal: Principal, settings) -> None:
    open_raw = await db.get_open_spread()
    pos_txt = (
        f"OPEN {open_raw['strategy']} pnl=${float(open_raw.get('pnl') or 0):+.4f} ({float(open_raw.get('credit_captured_pct') or 0):.1%})"
        if open_raw
        else "FLAT"
    )
    nxt = next_session_trigger_ist(datetime.now(timezone.utc), settings.trigger_times_ist)
    btns = open_position_buttons() if open_raw else flat_menu_buttons()
    await notifier.send(
        f"<b>📊 Desk Status</b>\n• {principal.apply_command('status')}\n• Position: {pos_txt}\n• Next trigger: <code>{nxt}</code>",
        buttons=btns,
    )


async def _send_cfo_msg(notifier: TelegramNotifier, db: Database, principal: Principal, settings) -> None:
    import json as _json

    cur = await db.db.execute("SELECT payload FROM closed_trades ORDER BY closed_at DESC")
    rows = await cur.fetchall()
    cfo = compute_cfo_summary(
        [_json.loads(r[0]) for r in rows],
        starting_capital=settings.starting_capital,
        current_equity=principal.state.equity,
        monthly_benchmark_pct=settings.monthly_growth_benchmark_pct,
    )
    open_raw = await db.get_open_spread()
    btns = open_position_buttons() if open_raw else flat_menu_buttons()
    await notifier.send(
        f"<b>📈 CFO Summary</b>\n• Trades: {cfo['total_trades']} (Win: {cfo['win_rate']:.1%})\n"
        f"• Net PnL: <code>${cfo['net_pnl']:+.4f}</code> | Profit Factor: <code>{cfo['profit_factor']}</code>\n"
        f"• Equity: <code>${cfo['current_equity']:.4f}</code> | Growth: <b>{cfo['actual_growth_pct']:.2%}</b> vs {cfo['monthly_benchmark_pct']:.1%}/mo",
        buttons=btns,
    )


async def _handle_telegram_events(
    notifier: TelegramNotifier,
    db: Database,
    client: DeltaClient,
    principal: Principal,
    settings,
    monitor_state: dict,
    pending_proposals: dict,
) -> None:
    for ev in await notifier.poll_events():
        if ev.kind == "callback":
            await notifier.answer_callback(ev.callback_id)

        action = ev.value
        if ev.kind == "text":
            ctx = await _build_desk_context(db, principal, settings)
            reply, llm_used = await answer_user_message(ev.value, ctx, settings)
            await record_daily_entry(db, "user", ev.value, title="Telegram Chat", model_name=settings.ollama_model)
            await record_daily_entry(db, "assistant", reply.reply, title="Telegram Reply", model_name=settings.ollama_model)
            open_raw = await db.get_open_spread()
            btns = open_position_buttons() if open_raw else flat_menu_buttons()
            tag = "🤖" if llm_used else "⚙️"
            await notifier.send(f"{tag} {reply.reply}", buttons=btns if reply.action == "none" else None)
            if reply.action == "none":
                continue
            action = "flatten_ask" if reply.action == "flatten" else reply.action

        if action in ("start", "help"):
            open_raw = await db.get_open_spread()
            await notifier.send(
                "<b>🤖 Project ATM AI Desk</b>\n"
                "Ask me anything in plain text (market condition, why a strategy was picked, live PnL) or use the buttons/commands:\n"
                "• /scan — Analyze market &amp; score strategies now\n"
                "• /status — Live position &amp; next IST trigger\n"
                "• /cfo — Win rate, profit factor &amp; growth\n"
                "• /pause / /resume / /flatten",
                buttons=open_position_buttons() if open_raw else flat_menu_buttons(),
            )
        elif action in ("pause", "resume"):
            await db.enqueue_command(action)
            await notifier.send(f"Queued: <code>/{action}</code>", buttons=flat_menu_buttons())
        elif action == "flatten":
            await db.enqueue_command("flatten")
            await notifier.send("Closing open spread now...", buttons=open_position_buttons())
        elif action == "flatten_ask":
            await notifier.send("Are you sure you want to close the active spread now?", buttons=flatten_confirm_buttons())
        elif action == "flatten_do":
            await db.enqueue_command("flatten")
            await notifier.send("Closing open spread now...")
        elif action == "cancel":
            open_raw = await db.get_open_spread()
            await notifier.send("Cancelled.", buttons=open_position_buttons() if open_raw else flat_menu_buttons())
        elif action == "status":
            await _send_status_msg(notifier, db, principal, settings)
        elif action == "cfo":
            await _send_cfo_msg(notifier, db, principal, settings)
        elif action in ("scan", "scan_now"):
            await notifier.send("🔍 Checking live BTC market &amp; querying Ollama...")
            await try_deploy(
                db,
                client,
                principal,
                settings,
                force=False,
                notifier=notifier,
                bypass_schedule=True,
                pending_proposals=pending_proposals,
            )
        elif action == "refresh_mtm":
            open_raw = await db.get_open_spread()
            if open_raw:
                monitor_state["last_tg_at"] = 0.0
                await manage_open(db, client, principal, settings, notifier=notifier, monitor_state=monitor_state)
            else:
                await notifier.send("Currently FLAT (no open spread).", buttons=flat_menu_buttons())
        elif action == "ai_review":
            ctx = await _build_desk_context(db, principal, settings)
            reply, _ = await answer_user_message(
                "Review the active open position against the latest market structure and PnL. Give a concise hold/tighten/exit read.",
                ctx,
                settings,
            )
            await notifier.send(f"🧠 {reply.reply}", buttons=open_position_buttons())
        elif action.startswith("approve:"):
            cid = action.split(":", 1)[1]
            prop = pending_proposals.pop(cid, None)
            if not prop:
                await notifier.send("Proposal expired or already handled.", buttons=flat_menu_buttons())
            else:
                executor = SpreadExecutor(client, settings)
                spread = await executor.deploy(prop["plan"])
                spread.rationale = prop["rationale"]
                await db.upsert_active_spread(spread.id, spread.model_dump(), "open")
                await db.emit("deploy", spread.model_dump())
                await notifier.send(
                    format_entry_msg(spread, prop["best_eval"], dry_run=settings.dry_run),
                    buttons=open_position_buttons(),
                )
        elif action.startswith("skip:"):
            cid = action.split(":", 1)[1]
            pending_proposals.pop(cid, None)
            await notifier.send("⏭ Skipped trade proposal.", buttons=flat_menu_buttons())


async def factory_loop(once: bool = False, force_deploy: bool = False) -> None:
    settings = get_settings()
    notifier = TelegramNotifier(settings)
    logger.info(
        "ATM starting dry_run={} env={} rest={} capital={} triggers_ist={}",
        settings.dry_run,
        settings.delta_env,
        settings.rest_base,
        settings.starting_capital,
        settings.trigger_times_ist,
    )
    db = Database(settings.db_path)
    await db.connect()

    principal = Principal(settings.starting_capital, settings.rearm_cooldown_minutes)
    snap = await db.load_principal_snapshot(settings.starting_capital)
    if snap["has_history"]:
        principal.hydrate(snap, settings.kill_switch_drawdown_pct)
        logger.info(
            "Hydrated Principal: equity={:.2f} peak={:.2f} day_pnl={:.2f} kill={}",
            principal.state.equity,
            principal.state.peak_equity,
            principal.state.day_pnl,
            principal.state.kill_switch,
        )
    else:
        await db.record_equity(settings.starting_capital, 0.0, note="start")

    if not once:
        mode = "PAPER (DRY_RUN)" if settings.dry_run else "LIVE DELTA EXCHANGE"
        open_now = await db.get_open_spread()
        await notifier.send(
            f"<b>🚀 Project ATM AI Bot Started [{mode}]</b>\n"
            f"• Capital: <code>${principal.state.equity:.2f}</code> | Model: <code>{settings.ollama_model}</code>\n"
            f"• IST Triggers: <code>{', '.join(settings.trigger_times_ist)}</code>\n"
            f"• Ask me anything directly in chat or tap a button below:",
            buttons=open_position_buttons() if open_now else flat_menu_buttons(),
        )

    pending_proposals: dict = {}

    async with DeltaClient(settings) as client:
        if once or force_deploy:
            try:
                await try_deploy(
                    db,
                    client,
                    principal,
                    settings,
                    force=force_deploy or once,
                    notifier=notifier,
                    pending_proposals=pending_proposals,
                )
            except Exception as exc:
                logger.exception("Deploy failed: {}", exc)

        if once:
            await manage_open(db, client, principal, settings, notifier=notifier)
            await db.close()
            return

        last_manage = 0.0
        last_scan = 0.0
        last_candles_at = 0.0
        candles_cache: Optional[List[dict]] = None
        monitor_state: dict = {}
        err_streak = 0

        while True:
            try:
                await db.set_kv("factory_heartbeat", datetime.now(timezone.utc).isoformat())
                await _handle_telegram_events(
                    notifier,
                    db,
                    client,
                    principal,
                    settings,
                    monitor_state,
                    pending_proposals,
                )
                for cmd in await db.pending_commands():
                    result = principal.apply_command(cmd["command"], cmd.get("payload") or "")
                    await db.resolve_command(cmd["id"], "done", result)

                open_raw = await db.get_open_spread()
                now = time.time()
                if open_raw:
                    if now - last_candles_at >= settings.scan_interval_seconds or candles_cache is None:
                        candles_cache = await client.get_candles(symbol="BTCUSD", resolution="1h")
                        last_candles_at = now
                    if now - last_manage >= settings.mtm_interval_seconds:
                        await manage_open(
                            db,
                            client,
                            principal,
                            settings,
                            candles_cache=candles_cache,
                            notifier=notifier,
                            monitor_state=monitor_state,
                        )
                        last_manage = now
                else:
                    monitor_state.clear()
                    if now - last_scan >= settings.scan_interval_seconds:
                        await try_deploy(
                            db,
                            client,
                            principal,
                            settings,
                            force=False,
                            notifier=notifier,
                            pending_proposals=pending_proposals,
                        )
                        last_scan = now

                err_streak = 0
                await asyncio.sleep(settings.mtm_interval_seconds)
            except KeyboardInterrupt:
                break
            except Exception as exc:
                err_streak += 1
                backoff = min(60, 5 * (2 ** min(err_streak - 1, 4)))
                logger.warning("Loop error (streak={}, retry in {}s): {}", err_streak, backoff, exc)
                if err_streak == 3:
                    await notifier.send(f"⚠️ <b>Project ATM Loop Warning</b>\nRepeated errors ({err_streak}x): <code>{str(exc)[:200]}</code>")
                await asyncio.sleep(backoff)

    await db.close()


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Project ATM factory")
    parser.add_argument("--once", action="store_true", help="Single deploy attempt then exit")
    parser.add_argument("--force", action="store_true", help="Force deploy even if outside IST trigger window")
    args = parser.parse_args()
    asyncio.run(factory_loop(once=args.once, force_deploy=args.force))


if __name__ == "__main__":
    main()
