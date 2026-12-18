"""Fixed 90-day deterministic regime backtester for 14-16 DTE defined-risk crypto options."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from schemas.contracts import StrategyName


def _daily_bars_from_candles(candles_1h: List[dict], *, end_date: datetime, window_days: int = 90) -> List[dict]:
    """Aggregate 1h candles into UTC daily bars strictly bounded to [end_date - 90d, end_date]."""
    start_ts = (end_date - timedelta(days=window_days)).timestamp()
    end_ts = end_date.timestamp()
    buckets: Dict[str, dict] = {}
    for c in candles_1h or []:
        try:
            t_raw = float(c.get("time") or 0)
            if t_raw > 1e12:
                t_raw /= 1e3
            if t_raw < start_ts or t_raw > end_ts:
                continue
            day_key = datetime.fromtimestamp(t_raw, tz=timezone.utc).date().isoformat()
            hi = float(c["high"])
            lo = float(c["low"])
            op = float(c["open"])
            cl = float(c["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if day_key not in buckets:
            buckets[day_key] = {"day": day_key, "time": t_raw, "open": op, "high": hi, "low": lo, "close": cl}
        else:
            b = buckets[day_key]
            b["high"] = max(b["high"], hi)
            b["low"] = min(b["low"], lo)
            b["close"] = cl
    return [buckets[k] for k in sorted(buckets)]


def run_90d_regime_backtest(
    candles_1h: List[dict],
    *,
    strategy: StrategyName | str = StrategyName.IRON_CONDOR,
    htf_bias: str = "conflict",
    end_date: Optional[datetime] = None,
    hold_days: int = 12,  # 15 DTE entry closed no later than 3 DTE time-stop
    wing_width_usd: float = 2000.0,
    contract_value: float = 0.001,
    fee_usd_per_trade: float = 0.02,
    closed_trades: Optional[List[dict]] = None,
) -> Dict[str, Any]:
    """Simulate regime-matched 14-16 DTE trades over a locked rolling 90-day historical window."""
    end_dt = end_date or datetime.now(timezone.utc)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=timezone.utc)
    start_dt = end_dt - timedelta(days=90)
    strat_str = strategy.value if isinstance(strategy, StrategyName) else str(strategy)

    bars = _daily_bars_from_candles(candles_1h, end_date=end_dt, window_days=90)
    pnls: List[float] = []

    if len(bars) >= hold_days + 5:
        idx = 5
        while idx + hold_days < len(bars):
            entry_spot = float(bars[idx]["close"])
            prev_spot = float(bars[idx - 5]["close"])
            trend_up = entry_spot >= prev_spot
            # Regime filter matching strategy direction
            if strat_str == StrategyName.BULL_PUT_SPREAD.value and not trend_up and htf_bias == "bear":
                idx += 3
                continue
            if strat_str == StrategyName.BEAR_CALL_SPREAD.value and trend_up and htf_bias == "bull":
                idx += 3
                continue

            # Approximate 25-delta 15-DTE expected band from rolling 5-day realized volatility
            rets = []
            for j in range(max(1, idx - 5), idx + 1):
                c0, c1 = float(bars[j - 1]["close"]), float(bars[j]["close"])
                if c0 > 0 and c1 > 0:
                    rets.append(math.log(c1 / c0))
            if len(rets) >= 2:
                mean_r = sum(rets) / len(rets)
                var_r = sum((r - mean_r) ** 2 for r in rets) / max(1, len(rets) - 1)
                daily_vol = max(math.sqrt(var_r), 0.015)
            else:
                daily_vol = 0.025

            em_1sd = entry_spot * daily_vol * math.sqrt(15.0)
            short_put = entry_spot - 0.7 * em_1sd
            short_call = entry_spot + 0.7 * em_1sd

            # Conservative credit assumption scaled by volatility & wing width (~18% of width for IC, ~12% vertical)
            width_usd = wing_width_usd * contract_value
            credit_ratio = 0.18 if strat_str == StrategyName.IRON_CONDOR.value else 0.13
            credit = round(width_usd * credit_ratio, 4)
            tp_target = 0.55 * credit
            sl_limit = -min(1.30 * credit, 0.60 * max(width_usd - credit, 0.05))

            trade_pnl = credit * 0.45  # default mild time decay at 3-DTE time stop
            for step_d in range(1, hold_days + 1):
                bar = bars[idx + step_d]
                d_close = float(bar["close"])
                if strat_str in (StrategyName.BULL_PUT_SPREAD.value, StrategyName.IRON_CONDOR.value) and d_close < short_put:
                    trade_pnl = sl_limit
                    break
                if strat_str in (StrategyName.BEAR_CALL_SPREAD.value, StrategyName.IRON_CONDOR.value) and d_close > short_call:
                    trade_pnl = sl_limit
                    break
                if step_d >= max(4, hold_days // 2):
                    trade_pnl = tp_target
                    break

            pnls.append(round(trade_pnl - fee_usd_per_trade, 4))
            idx += hold_days

    # Include matching closed trades inside the same 90-day window if historical candles were thin
    if not pnls and closed_trades:
        for tr in closed_trades:
            try:
                closed_at = datetime.fromisoformat(str(tr.get("closed_at")).replace("Z", "+00:00"))
                if closed_at.tzinfo is None:
                    closed_at = closed_at.replace(tzinfo=timezone.utc)
                if start_dt <= closed_at <= end_dt and str(tr.get("strategy") or "") == strat_str:
                    pnls.append(float(tr.get("pnl") or 0.0) - float(tr.get("fees") or 0.0))
            except Exception:
                continue

    sample_size = len(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [abs(p) for p in pnls if p <= 0]
    gross_win = sum(wins)
    gross_loss = sum(losses)
    win_rate = round(len(wins) / sample_size, 4) if sample_size else 0.0
    profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    expectancy = round(sum(pnls) / sample_size, 4) if sample_size else 0.0

    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for p in pnls:
        cum += p
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)

    return {
        "window_days": 90,
        "start_date": start_dt.date().isoformat(),
        "end_date": end_dt.date().isoformat(),
        "strategy": strat_str,
        "sample_size": sample_size,
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "expectancy_net_fees": expectancy,
        "max_drawdown": round(max_dd, 4),
    }
