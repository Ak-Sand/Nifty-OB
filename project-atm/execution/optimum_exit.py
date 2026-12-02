"""Hard exit engine — no LLM in the path."""

from __future__ import annotations

from datetime import datetime, timezone

from config.settings import Settings
from schemas.contracts import ActiveSpread, ExitDecision


def mark_spread_pnl(
    spread: ActiveSpread,
    short_mark: float | None = None,
    wing_mark: float | None = None,
    contract_value: float = 0.001,
) -> ActiveSpread:
    """Credit spread mark in USD: (entry_credit_usd - current_debit_usd).

    Delta India quotes option premium in points; cash PnL scales by contract_value.
    `spread.entry_credit` / `max_loss` are already stored in USD.
    Supports both 2-leg verticals and 4-leg Iron Condors across all legs.
    """
    if len(spread.legs) > 2 or (short_mark is None and wing_mark is None):
        current_debit_pts = sum(
            (leg.mark_price or 0.0) * leg.size
            if leg.side == "sell"
            else -(leg.mark_price or 0.0) * leg.size
            for leg in spread.legs
        )
        current_debit_usd = current_debit_pts * contract_value
    else:
        s_m = float(short_mark or 0.0)
        w_m = float(wing_mark or 0.0)
        current_debit_usd = (s_m - w_m) * spread.size * contract_value
    pnl = spread.entry_credit - current_debit_usd
    captured = 0.0 if spread.entry_credit <= 0 else pnl / spread.entry_credit
    # Clamp absurd values if marks are missing/stale
    if abs(captured) > 5:
        captured = max(min(captured, 5.0), -5.0)
    spread.mark = current_debit_usd
    spread.pnl = pnl
    spread.credit_captured_pct = captured
    spread.mfe = max(spread.mfe, captured)
    spread.mae = min(spread.mae, captured)
    return spread


def evaluate_exit(spread: ActiveSpread, settings: Settings, dte_now: int) -> ExitDecision:
    cap = spread.credit_captured_pct
    pnl = spread.pnl

    if cap >= settings.tp_capture:
        return ExitDecision(should_exit=True, reason="tp_55", credit_captured_pct=cap, pnl=pnl)

    if cap >= settings.tp_early_capture and dte_now <= 5:
        return ExitDecision(should_exit=True, reason="time_harvest", credit_captured_pct=cap, pnl=pnl)

    if spread.mfe >= 0.50 and (spread.mfe - cap) > settings.mfe_protect_giveback:
        return ExitDecision(should_exit=True, reason="mfe_protect", credit_captured_pct=cap, pnl=pnl)

    stop_loss = -settings.stop_fraction_of_max_loss * spread.max_loss
    if pnl <= stop_loss:
        return ExitDecision(should_exit=True, reason="stop", credit_captured_pct=cap, pnl=pnl)

    if dte_now <= settings.forced_close_dte:
        return ExitDecision(should_exit=True, reason="expiry", credit_captured_pct=cap, pnl=pnl)

    return ExitDecision(should_exit=False, credit_captured_pct=cap, pnl=pnl)


def hours_open(spread: ActiveSpread) -> float:
    now = datetime.now(timezone.utc)
    opened = spread.opened_at
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=timezone.utc)
    return max(0.0, (now - opened).total_seconds() / 3600.0)
