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


def evaluate_exit(
    spread: ActiveSpread,
    settings: Settings,
    dte_now: int,
    *,
    daily_close_spot: float | None = None,
) -> ExitDecision:
    """Enforce mandatory 2-week exits: 55% TP, 1.3x Credit Stop-Loss, 3-DTE time stop, Daily-close invalidation."""
    cap = spread.credit_captured_pct
    pnl = spread.pnl

    if cap >= settings.tp_capture:
        return ExitDecision(should_exit=True, reason="tp_55", credit_captured_pct=cap, pnl=pnl)

    if cap >= settings.tp_early_capture and dte_now <= 5:
        return ExitDecision(should_exit=True, reason="time_harvest", credit_captured_pct=cap, pnl=pnl)

    if spread.mfe >= 0.50 and (spread.mfe - cap) > settings.mfe_protect_giveback:
        return ExitDecision(should_exit=True, reason="mfe_protect", credit_captured_pct=cap, pnl=pnl)

    # 1.3x credit stop-loss OR configured max-loss fraction stop (whichever triggers first)
    credit_mult = float(getattr(settings, "credit_stop_multiple", 1.30) or 1.30)
    credit_stop = -credit_mult * max(float(spread.entry_credit or 0.0), 0.0)
    max_loss_stop = -settings.stop_fraction_of_max_loss * spread.max_loss
    if (credit_stop < 0 and pnl <= credit_stop) or pnl <= max_loss_stop:
        return ExitDecision(should_exit=True, reason="stop", credit_captured_pct=cap, pnl=pnl)

    if dte_now <= settings.forced_close_dte:
        return ExitDecision(should_exit=True, reason="expiry", credit_captured_pct=cap, pnl=pnl)

    if daily_close_spot is not None and daily_close_spot > 0:
        short_puts = [l.strike for l in spread.legs if l.side == "sell" and l.option_type == "put"]
        short_calls = [l.strike for l in spread.legs if l.side == "sell" and l.option_type == "call"]
        if any(daily_close_spot < k for k in short_puts) or any(daily_close_spot > k for k in short_calls):
            return ExitDecision(
                should_exit=True,
                reason="daily_close_spot_invalidation",
                credit_captured_pct=cap,
                pnl=pnl,
            )

    return ExitDecision(should_exit=False, credit_captured_pct=cap, pnl=pnl)


def hours_open(spread: ActiveSpread) -> float:
    now = datetime.now(timezone.utc)
    opened = spread.opened_at
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=timezone.utc)
    return max(0.0, (now - opened).total_seconds() / 3600.0)
