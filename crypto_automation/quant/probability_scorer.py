"""Quantitative probability-of-winning analyzer and best-strategy selector."""

from __future__ import annotations

import math
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from config.settings import Settings
from quant.strike_engineer import build_credit_spread
from risk.guardrails import evaluate_plan
from schemas.contracts import (
    StrategyEvaluation,
    StrategyName,
    StructureBrief,
    TradePermission,
    TradePlan,
)

STRATEGY_TO_PERMISSION: Dict[StrategyName, TradePermission] = {
    StrategyName.BULL_PUT_SPREAD: TradePermission.SELL_PUT_SPREAD,
    StrategyName.BEAR_CALL_SPREAD: TradePermission.SELL_CALL_SPREAD,
    StrategyName.IRON_CONDOR: TradePermission.IRON_CONDOR,
}


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _annualized_vol(brief: StructureBrief) -> float:
    if brief.atm_iv and brief.atm_iv > 0:
        return brief.atm_iv / 100.0 if brief.atm_iv > 3.0 else brief.atm_iv
    if brief.realized_vol_14 and brief.realized_vol_14 > 0:
        return brief.realized_vol_14 / 100.0 if brief.realized_vol_14 > 3.0 else brief.realized_vol_14
    return 0.55


def _prob_above(spot: float, level: float, sigma: float, t_years: float) -> float:
    if spot <= 0 or level <= 0 or sigma <= 0 or t_years <= 0:
        return 0.5
    denom = sigma * math.sqrt(t_years)
    d2 = (math.log(spot / level) - 0.5 * (sigma ** 2) * t_years) / denom
    return max(0.01, min(0.99, _norm_cdf(d2)))


def _breakeven_levels(plan: TradePlan, contract_value: float) -> Tuple[Optional[float], Optional[float]]:
    denom = max(plan.size * contract_value, 1e-9)
    credit_pts = plan.estimated_credit / denom
    puts = [l for l in plan.legs if l.side == "sell" and l.option_type == "put"]
    calls = [l for l in plan.legs if l.side == "sell" and l.option_type == "call"]
    low_be = (puts[0].strike - credit_pts) if puts else None
    high_be = (calls[0].strike + credit_pts) if calls else None
    return low_be, high_be


def _delta_pop(plan: TradePlan) -> Optional[float]:
    sells = [l for l in plan.legs if l.side == "sell"]
    if not sells or any(l.delta is None for l in sells):
        return None
    total_abs_delta = sum(abs(float(l.delta or 0.0)) for l in sells)
    return max(0.01, min(0.99, 1.0 - total_abs_delta))


def _lognormal_pop(plan: TradePlan, brief: StructureBrief, contract_value: float) -> float:
    sigma = _annualized_vol(brief)
    t_years = max(plan.dte, 1) / 365.0
    low_be, high_be = _breakeven_levels(plan, contract_value)
    spot = plan.spot_at_entry or brief.spot
    if plan.strategy == StrategyName.BULL_PUT_SPREAD and low_be is not None:
        return _prob_above(spot, low_be, sigma, t_years)
    if plan.strategy == StrategyName.BEAR_CALL_SPREAD and high_be is not None:
        return 1.0 - _prob_above(spot, high_be, sigma, t_years)
    if plan.strategy == StrategyName.IRON_CONDOR and low_be is not None and high_be is not None:
        p_above_low = _prob_above(spot, low_be, sigma, t_years)
        p_above_high = _prob_above(spot, high_be, sigma, t_years)
        return max(0.01, min(0.99, p_above_low - p_above_high))
    return 0.5


def _avg_slippage_pct(plan: TradePlan, tickers: List[dict]) -> float:
    by_sym = {t.get("symbol"): t for t in tickers}
    ratios: List[float] = []
    for leg in plan.legs:
        t = by_sym.get(leg.symbol) or {}
        q = t.get("quotes") or {}
        try:
            bid = float(q.get("best_bid") or 0)
            ask = float(q.get("best_ask") or 0)
            if bid > 0 and ask >= bid:
                mid = (bid + ask) / 2.0
                if mid > 0:
                    ratios.append((ask - bid) / mid)
        except (TypeError, ValueError):
            continue
    return sum(ratios) / len(ratios) if ratios else 0.0


def evaluate_strategy_candidate(
    plan: TradePlan,
    brief: StructureBrief,
    tickers: List[dict],
    settings: Settings,
    *,
    equity: float,
    day_pnl: float = 0.0,
    peak_equity: Optional[float] = None,
    kill_switch: bool = False,
    force: bool = False,
) -> StrategyEvaluation:
    """Compute win probability, EV, liquidity, and guardrail verdict for one candidate TradePlan."""
    ln_pop = _lognormal_pop(plan, brief, float(settings.contract_value))
    d_pop = _delta_pop(plan)
    win_prob = max(0.01, min(0.99, (0.5 * d_pop + 0.5 * ln_pop) if d_pop is not None else ln_pop))
    d_pop_val = d_pop if d_pop is not None else ln_pop

    credit_to_risk = plan.estimated_credit / max(plan.max_loss, 1e-6)
    ev = win_prob * plan.estimated_credit - (1.0 - win_prob) * plan.max_loss

    low_be, high_be = _breakeven_levels(plan, float(settings.contract_value))
    spot = max(plan.spot_at_entry or brief.spot, 1.0)
    cushions = []
    if low_be is not None:
        cushions.append(abs(spot - low_be) / spot)
    if high_be is not None:
        cushions.append(abs(high_be - spot) / spot)
    cushion_pct = min(cushions) if cushions else 0.0

    slippage = _avg_slippage_pct(plan, tickers)

    verdict = evaluate_plan(
        plan,
        settings,
        equity=equity,
        day_pnl=day_pnl,
        peak_equity=peak_equity,
        kill_switch=kill_switch,
    )
    reasons = list(verdict.reasons)

    if win_prob < settings.min_win_probability and not force:
        reasons.append(f"win_prob_below_min:{win_prob:.2f}<{settings.min_win_probability:.2f}")
    max_slip = (
        float(getattr(settings, "eth_max_bid_ask", 0.10) or 0.10)
        if str(getattr(plan, "symbol", "BTC")).upper() == "ETH"
        else float(settings.max_bid_ask)
    )
    if slippage > max_slip and not force:
        reasons.append(f"bid_ask_too_wide:{slippage:.2f}>{max_slip:.2f}")

    # Composite ranking score: heavily favors win probability + positive EV + tight spreads
    score = (
        win_prob * 100.0
        + min(max(credit_to_risk, 0.0), 1.0) * 15.0
        + min(cushion_pct * 100.0, 15.0)
        - slippage * 25.0
    )
    if ev > 0:
        score += 5.0

    return StrategyEvaluation(
        strategy=plan.strategy,
        win_probability=round(win_prob, 4),
        delta_pop=round(d_pop_val, 4),
        lognormal_pop=round(ln_pop, 4),
        expected_value=round(ev, 4),
        credit_to_max_loss=round(credit_to_risk, 4),
        breakeven_cushion_pct=round(cushion_pct, 4),
        spread_slippage_pct=round(slippage, 4),
        score=round(score, 2),
        guardrail_passed=len(reasons) == 0,
        reject_reasons=reasons,
        plan=plan,
    )


def select_best_strategy(
    tickers: List[dict],
    brief: StructureBrief,
    candidate_strategies: Iterable[StrategyName],
    settings: Settings,
    *,
    size_fn: Callable[[float], int],
    equity: float,
    day_pnl: float = 0.0,
    peak_equity: Optional[float] = None,
    kill_switch: bool = False,
    thesis: str = "",
    em_override: Optional[float] = None,
    force: bool = False,
    symbol: Optional[str] = None,
    target_delta: Optional[float] = None,
    wing_width_usd: Optional[float] = None,
    risk_scale: float = 1.0,
) -> Tuple[Optional[StrategyEvaluation], List[StrategyEvaluation]]:
    """Build, score, and select the highest-probability candidate strategy passing guardrails."""
    seen: set[StrategyName] = set()
    ordered: List[StrategyName] = []
    for s in candidate_strategies:
        if s not in seen:
            seen.add(s)
            ordered.append(s)

    sym = (symbol or getattr(brief, "symbol", "BTC") or "BTC").upper()
    em_used = em_override if em_override is not None else brief.expected_move
    wing_eff = float(wing_width_usd if wing_width_usd is not None else settings.wing_width_usd)
    evaluations: List[StrategyEvaluation] = []

    for strat in ordered:
        perm = STRATEGY_TO_PERMISSION.get(strat)
        if not perm:
            continue
        provisional_per_lot = max(wing_eff * settings.contract_value, 0.5)
        init_size = max(1, int(round(size_fn(provisional_per_lot) * (0.5 if risk_scale < 0.75 else 1.0))))
        plan = build_credit_spread(
            tickers,
            perm,
            brief.spot,
            settings,
            size=init_size,
            expected_move=em_used,
            thesis=thesis,
            symbol=sym,
            target_delta_override=target_delta,
            wing_width_override=wing_width_usd,
        )
        if not plan and force:
            plan = build_credit_spread(
                tickers,
                perm,
                brief.spot,
                settings,
                size=init_size,
                expected_move=brief.spot * 0.02,
                thesis=thesis + " | relaxed_em",
                symbol=sym,
                target_delta_override=target_delta,
                wing_width_override=wing_width_usd,
            )
        if not plan:
            continue

        per_lot = plan.max_loss / max(plan.size, 1)
        new_size = max(1, int(round(size_fn(per_lot) * (0.5 if risk_scale < 0.75 else 1.0))))
        if new_size != plan.size:
            resized = build_credit_spread(
                tickers,
                perm,
                brief.spot,
                settings,
                size=new_size,
                expected_move=em_used if em_used is not None else brief.spot * 0.02,
                thesis=plan.thesis,
                symbol=sym,
                target_delta_override=target_delta,
                wing_width_override=wing_width_usd,
            )
            if resized:
                plan = resized

        ev_res = evaluate_strategy_candidate(
            plan,
            brief,
            tickers,
            settings,
            equity=equity,
            day_pnl=day_pnl,
            peak_equity=peak_equity,
            kill_switch=kill_switch,
            force=force,
        )
        evaluations.append(ev_res)

    if not evaluations:
        return None, []

    evaluations.sort(key=lambda e: (e.guardrail_passed, e.score), reverse=True)
    passing = [e for e in evaluations if e.guardrail_passed]
    if passing:
        return passing[0], evaluations
    if force:
        return evaluations[0], evaluations
    return None, evaluations
