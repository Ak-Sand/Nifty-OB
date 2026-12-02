"""Deterministic CRO — final veto before any order."""

from __future__ import annotations

from typing import Optional

from config.settings import Settings
from schemas.contracts import GuardrailVerdict, StrategyName, TradePlan


ALLOWED = {
    StrategyName.BULL_PUT_SPREAD,
    StrategyName.BEAR_CALL_SPREAD,
    StrategyName.IRON_CONDOR,
}


def evaluate_plan(
    plan: TradePlan,
    settings: Settings,
    *,
    equity: float,
    day_pnl: float = 0.0,
    peak_equity: Optional[float] = None,
    kill_switch: bool = False,
) -> GuardrailVerdict:
    reasons = []
    if kill_switch:
        reasons.append("kill_switch_active")
    if plan.strategy not in ALLOWED:
        reasons.append(f"strategy_not_allowed:{plan.strategy}")

    # Defined-risk: every sell must have a further-OTM buy of same type and size
    sells = [l for l in plan.legs if l.side == "sell"]
    buys = [l for l in plan.legs if l.side == "buy"]
    if not sells or not buys:
        reasons.append("missing_wing_or_short")
    for s in sells:
        wings = [
            b
            for b in buys
            if b.option_type == s.option_type
            and b.size >= s.size
            and (
                (s.option_type == "put" and b.strike < s.strike)
                or (s.option_type == "call" and b.strike > s.strike)
            )
        ]
        if not wings:
            reasons.append(f"naked_or_inverted:{s.symbol}")

    if plan.size > settings.max_lots:
        reasons.append("size_above_max_lots")
    if plan.size < 1:
        reasons.append("size_invalid")
    if plan.estimated_credit < settings.min_credit:
        reasons.append("credit_too_small")
    if plan.max_loss <= 0 or plan.max_loss == float("inf"):
        reasons.append("max_loss_not_finite")
    if plan.dte < settings.min_dte_new_credit:
        reasons.append("dte_too_low")
    lo, hi = settings.dte_window
    if not (lo <= plan.dte <= hi):
        reasons.append("dte_outside_window")

    peak = peak_equity if peak_equity is not None else equity
    dd = 0.0 if peak <= 0 else (peak - equity) / peak
    if dd >= settings.kill_switch_drawdown_pct:
        reasons.append("drawdown_kill_switch")

    budget = equity * settings.daily_loss_budget_pct
    if day_pnl <= -budget:
        reasons.append("daily_loss_budget")

    risk_cap = equity * settings.risk_pct_equity
    if plan.max_loss > risk_cap * 1.25:
        reasons.append("max_loss_above_risk_budget")

    for leg in plan.legs:
        if not leg.symbol or leg.product_id < 0:
            reasons.append(f"bad_leg:{leg.symbol}")

    return GuardrailVerdict(accepted=len(reasons) == 0, reasons=reasons)
