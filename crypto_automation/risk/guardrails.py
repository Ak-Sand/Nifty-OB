"""Deterministic CRO — final veto before any order."""

from __future__ import annotations

from typing import Any, Dict, Optional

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


def clamp_tactical_overrides(
    *,
    risk_scale: Optional[float] = None,
    target_delta: Optional[float] = None,
    wing_width_usd: Optional[float] = None,
) -> Dict[str, Any]:
    """Clamp strategist-proposed tactical overrides to safe CRO intervals."""
    r_scale = 0.5 if (risk_scale is not None and float(risk_scale) < 0.75) else 1.0
    t_delta = round(max(0.16, min(0.25, float(target_delta))), 3) if target_delta is not None else None
    w_usd = (3000.0 if float(wing_width_usd) >= 2500.0 else 2000.0) if wing_width_usd is not None else None
    return {"risk_scale": r_scale, "target_delta": t_delta, "wing_width_usd": w_usd}


def validate_portfolio_correlation(
    new_plan: TradePlan,
    open_spreads: list[dict],
    *,
    equity: float,
    settings: Settings,
) -> GuardrailVerdict:
    """Block simultaneous same-direction crypto spreads beyond global portfolio risk cap."""
    reasons: list[str] = []
    if not open_spreads:
        return GuardrailVerdict(accepted=True, reasons=[])

    new_sym = str(getattr(new_plan, "symbol", "BTC") or "BTC").upper()
    new_dir = new_plan.strategy.value
    total_max_loss = float(new_plan.max_loss or 0.0)
    max_port_risk = equity * float(getattr(settings, "max_portfolio_risk_pct", 0.25) or 0.25)

    for sp in open_spreads:
        sp_sym = str(sp.get("symbol") or "BTC").upper()
        raw_strat = sp.get("strategy")
        sp_strat = raw_strat.value if hasattr(raw_strat, "value") else str(raw_strat or "")
        total_max_loss += float(sp.get("max_loss") or 0.0)
        if sp_sym != new_sym and sp_strat == new_dir and new_dir in (
            StrategyName.BULL_PUT_SPREAD.value,
            StrategyName.BEAR_CALL_SPREAD.value,
        ):
            reasons.append(f"correlated_crypto_same_direction:{sp_sym}+{new_sym}={new_dir}")

    if equity > 0 and total_max_loss > max_port_risk * 1.05:
        reasons.append(f"portfolio_risk_cap_exceeded:{total_max_loss:.2f}>{max_port_risk:.2f}")

    return GuardrailVerdict(accepted=len(reasons) == 0, reasons=reasons)
