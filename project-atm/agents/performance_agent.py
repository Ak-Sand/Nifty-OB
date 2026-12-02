"""Post-close lesson writer and CFO strategy/growth analytics."""

from __future__ import annotations

from typing import Any, Dict, List

from schemas.contracts import TradeRecord


def distill_lesson(trade: TradeRecord) -> tuple[str, str]:
    if trade.pnl > 0:
        repeat = f"Keep {trade.strategy.value} exits like {trade.exit_reason}; hold~{trade.hold_hours:.1f}h worked."
        avoid = "Do not widen stops after MFE; harvest when credit target hits."
    else:
        repeat = "Cut losers at stop; defined-risk wing protected capital."
        avoid = f"Avoid re-entering same side immediately after {trade.exit_reason} loss."
    return repeat, avoid


def compute_cfo_summary(
    closed_trades: List[dict],
    starting_capital: float,
    current_equity: float,
    monthly_benchmark_pct: float = 0.045,
) -> Dict[str, Any]:
    """Compute full trade analytics: 10 KPIs, cumulative P&L curve, and strategy attribution."""
    # Sort chronologically oldest -> newest for cumulative P&L and max drawdown
    ordered = sorted(closed_trades, key=lambda t: str(t.get("closed_at") or ""))

    total = len(ordered)
    wins = 0
    losses = 0
    gross_profit = 0.0
    gross_loss = 0.0
    total_fees = 0.0
    by_strategy: Dict[str, Dict[str, Any]] = {}
    cumulative_pnl: List[Dict[str, Any]] = []

    running_pnl = 0.0
    peak_eq = max(starting_capital, 1e-9)
    running_eq = starting_capital
    max_dd_pct = 0.0

    for idx, t in enumerate(ordered, start=1):
        pnl = float(t.get("pnl") or 0.0)
        fees = float(t.get("fees") or 0.0)
        strat = str(t.get("strategy") or "UNKNOWN")
        closed_at = str(t.get("closed_at") or "")
        total_fees += fees

        running_pnl += pnl
        running_eq += pnl
        peak_eq = max(peak_eq, running_eq)
        dd_pct = (peak_eq - running_eq) / peak_eq if peak_eq > 0 else 0.0
        max_dd_pct = max(max_dd_pct, dd_pct)

        cumulative_pnl.append(
            {
                "idx": idx,
                "date": closed_at[:10] if closed_at else f"T{idx}",
                "trade_id": str(t.get("id") or ""),
                "strategy": strat,
                "pnl": round(pnl, 4),
                "cum_pnl": round(running_pnl, 4),
            }
        )

        bucket = by_strategy.setdefault(
            strat,
            {"trades": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "gross_profit": 0.0, "gross_loss": 0.0},
        )
        bucket["trades"] += 1
        bucket["net_pnl"] += pnl
        if pnl > 0:
            wins += 1
            gross_profit += pnl
            bucket["wins"] += 1
            bucket["gross_profit"] += pnl
        elif pnl < 0:
            losses += 1
            gross_loss += abs(pnl)
            bucket["losses"] += 1
            bucket["gross_loss"] += abs(pnl)

    net_pnl = gross_profit - gross_loss
    win_rate = (wins / total) if total > 0 else 0.0
    loss_rate = (losses / total) if total > 0 else 0.0
    avg_win = (gross_profit / wins) if wins > 0 else 0.0
    avg_loss = (gross_loss / losses) if losses > 0 else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)
    actual_growth_pct = ((current_equity - starting_capital) / starting_capital) if starting_capital > 0 else 0.0

    for strat, b in by_strategy.items():
        b["win_rate"] = round((b["wins"] / b["trades"]) if b["trades"] else 0.0, 4)
        b["net_pnl"] = round(b["net_pnl"], 4)

    return {
        "total_trades": total,
        "wins": wins,
        "losses": losses,
        "win_rate": round(win_rate, 4),
        "loss_rate": round(loss_rate, 4),
        "gross_profit": round(gross_profit, 4),
        "gross_loss": round(gross_loss, 4),
        "avg_win": round(avg_win, 4),
        "avg_loss": round(avg_loss, 4),
        "net_pnl": round(net_pnl, 4),
        "total_fees": round(total_fees, 4),
        "profit_factor": round(profit_factor, 2),
        "max_drawdown_pct": round(max_dd_pct, 4),
        "starting_capital": round(starting_capital, 4),
        "current_equity": round(current_equity, 4),
        "actual_growth_pct": round(actual_growth_pct, 4),
        "monthly_benchmark_pct": monthly_benchmark_pct,
        "by_strategy": by_strategy,
        "cumulative_pnl": cumulative_pnl,
    }
