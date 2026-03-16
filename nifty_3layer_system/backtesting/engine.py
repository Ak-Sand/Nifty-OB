"""
BACKTESTING ENGINE
Replays historical candle data through the ML signal → quality filter → entry/exit logic.
Tracks paper trades with the same P&L calculation as the live system.
Outputs: trade log, equity curve, win rate, max drawdown, Sharpe ratio, profit factor.
"""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from typing import Dict, List, Optional
from loguru import logger
import math

from ml_models.live_predictor import LivePredictor
from ml_models.feature_engineer import FeatureEngineer
from integrations.dhan_client import DhanAPIClient, DhanConfig
from config.instrument_config import InstrumentManager


class BacktestEngine:
    """
    Event-driven backtester that replays historical 5-min candles through
    the TradingLevelsGenerator logic (ML prediction + quality filter).
    Simulates option entries/exits with configurable SL, target, trailing SL.
    """

    # ── defaults ──────────────────────────────────────────────────
    DEFAULT_CAPITAL = 100_000.0
    DEFAULT_LOT_SIZE = 75          # NIFTY lot size
    DEFAULT_LOT_COST_APPROX = 150  # avg option premium per lot
    MAX_CONCURRENT = 2             # max simultaneous positions
    SLIPPAGE_PTS = 0.50            # points of slippage per trade
    COMMISSION_PER_LOT = 40.0      # brokerage + taxes per lot round-trip
    HOLD_WINDOW_BARS = 3           # min bars between signals (15 min on 5m)
    MAX_HOLD_BARS = 60             # auto-exit if held > 60 bars (5h on 5m)

    def __init__(self, dhan_client=None):
        self.predictor = LivePredictor()
        self.fe = FeatureEngineer()
        if dhan_client is not None:
            self.dhan = dhan_client
        else:
            self.dhan = DhanAPIClient(DhanConfig())

    # ══════════════════════════════════════════════════════════════
    # PUBLIC API
    # ══════════════════════════════════════════════════════════════

    def run(
        self,
        symbol: str = "NIFTY",
        days: int = 30,
        interval: int = 5,
        initial_capital: float = DEFAULT_CAPITAL,
        lot_size: int = DEFAULT_LOT_SIZE,
        sl_points: float = 20.0,
        target_points: float = 40.0,
        trailing_sl_pct: float = 0.50,
        max_concurrent: int = MAX_CONCURRENT,
    ) -> Dict:
        """
        Run a full backtest.

        Returns dict with:
          trades        – list of trade dicts
          equity_curve  – list of {bar_index, timestamp, equity}
          metrics       – summary stats
          params        – input params used
        """
        logger.info(f"[Backtest] Starting: {symbol} | {days}d | {interval}m | capital=₹{initial_capital}")

        # ── 1. Fetch historical data ─────────────────────────────
        instrument = InstrumentManager.get_instrument(symbol)
        if not instrument:
            return {"error": f"Unknown symbol: {symbol}"}

        df = self.dhan.get_historical_candles(
            security_id=instrument.security_id,
            exchange_segment=instrument.exchange_segment,
            instrument=instrument.instrument_type,
            interval=interval,
            days=days,
        )
        if df is None or len(df) < 60:
            return {"error": f"Not enough data: got {len(df) if df is not None else 0} candles, need 60+"}

        # ── 2. Generate features for full dataset ────────────────
        df = self.fe.generate_all_features(df)
        df = df.dropna(subset=self.fe.get_feature_columns())

        if len(df) < 60:
            return {"error": "Not enough data after feature generation"}

        logger.info(f"[Backtest] Data ready: {len(df)} bars from {df.index[0]} to {df.index[-1]}")

        # ── 3. Walk-forward simulation ───────────────────────────
        trades: List[Dict] = []
        open_positions: List[Dict] = []
        equity = initial_capital
        peak_equity = initial_capital
        max_drawdown = 0.0
        equity_curve = []
        bars_since_last_signal = self.HOLD_WINDOW_BARS  # allow first signal immediately
        feature_cols = self.fe.get_feature_columns()

        for i in range(60, len(df)):
            bar = df.iloc[i]
            bar_time = str(bar.name) if hasattr(bar.name, 'strftime') else str(df.index[i])

            # ── 3a. Check open positions for exit ────────────────
            positions_to_close = []
            for pos in open_positions:
                pos["bars_held"] += 1
                current_price = bar["close"]

                if pos["direction"] == "BUY":
                    pnl_points = current_price - pos["entry_price"]
                else:
                    pnl_points = pos["entry_price"] - current_price

                # Update trail high
                if pnl_points > pos.get("trail_high", 0):
                    pos["trail_high"] = pnl_points
                    # Ratchet trailing SL
                    if trailing_sl_pct > 0 and pnl_points > 0:
                        pos["trailing_sl"] = pnl_points * (1 - trailing_sl_pct)

                exit_reason = None

                # check SL (intrabar: use low for BUY, high for SELL)
                if pos["direction"] == "BUY":
                    worst_price = bar["low"]
                    sl_pnl = worst_price - pos["entry_price"]
                else:
                    worst_price = bar["high"]
                    sl_pnl = pos["entry_price"] - worst_price

                if sl_pnl <= -pos["sl_distance"]:
                    exit_reason = "SL_HIT"
                    pnl_points = -pos["sl_distance"]
                # check trailing SL
                elif pos.get("trailing_sl", 0) > 0 and pnl_points < pos["trailing_sl"]:
                    exit_reason = "TRAILING_SL"
                    pnl_points = pos["trailing_sl"]
                # check target
                elif pnl_points >= pos["target_distance"]:
                    exit_reason = "TARGET_HIT"
                    pnl_points = pos["target_distance"]
                # check max hold
                elif pos["bars_held"] >= self.MAX_HOLD_BARS:
                    exit_reason = "MAX_HOLD"
                    # pnl_points stays as current

                if exit_reason:
                    pnl_rupees = (pnl_points - self.SLIPPAGE_PTS) * lot_size - self.COMMISSION_PER_LOT
                    equity += pnl_rupees
                    pos["exit_price"] = round(pos["entry_price"] + pnl_points * (1 if pos["direction"] == "BUY" else -1), 2)
                    pos["exit_time"] = bar_time
                    pos["exit_reason"] = exit_reason
                    pos["pnl_points"] = round(pnl_points, 2)
                    pos["pnl_rupees"] = round(pnl_rupees, 2)
                    pos["bars_held_final"] = pos["bars_held"]
                    trades.append(pos)
                    positions_to_close.append(pos)

            for p in positions_to_close:
                open_positions.remove(p)

            # ── 3b. Track equity ─────────────────────────────────
            # Mark-to-market open positions
            mtm_pnl = 0.0
            for pos in open_positions:
                if pos["direction"] == "BUY":
                    mtm_pnl += (bar["close"] - pos["entry_price"]) * lot_size
                else:
                    mtm_pnl += (pos["entry_price"] - bar["close"]) * lot_size

            current_equity = equity + mtm_pnl
            if current_equity > peak_equity:
                peak_equity = current_equity
            dd = peak_equity - current_equity
            if dd > max_drawdown:
                max_drawdown = dd

            equity_curve.append({
                "bar_index": i,
                "timestamp": bar_time,
                "equity": round(current_equity, 2),
            })

            # ── 3c. Generate new signal ──────────────────────────
            bars_since_last_signal += 1
            if bars_since_last_signal < self.HOLD_WINDOW_BARS:
                continue
            if len(open_positions) >= max_concurrent:
                continue

            # Skip if outside market hours (9:15 - 15:15 IST approx)
            try:
                bar_dt = pd.Timestamp(bar.name)
                if hasattr(bar_dt, 'hour'):
                    hour = bar_dt.hour
                    if hour < 3 or hour > 10:  # UTC hours for IST 9:15-15:30
                        continue
            except Exception:
                pass

            # Get prediction using lookback window
            lookback = df.iloc[max(0, i - 200):i + 1]
            try:
                X = lookback[feature_cols].iloc[[-1]]
                prediction = self.predictor.model.predict(X, validate_features=False)[0]
                probas = self.predictor.model.predict_proba(X, validate_features=False)[0]

                up_prob = probas[1] * 100
                down_prob = probas[0] * 100
                confidence = max(up_prob, down_prob)
                direction = "BUY" if prediction == 1 else "SELL"

                # ── Quality filter (same as live) ────────────────
                if confidence < 70:
                    continue

                close = bar["close"]
                ema5 = bar.get("ema_5", close)
                ema20 = bar.get("ema_20", close)
                rsi = bar.get("rsi", 50)
                macd_hist = bar.get("macd_histogram", 0)

                quality_score = 0
                # Check 1: Confidence
                if confidence >= 70:
                    quality_score += 1
                # Check 2: Trend alignment
                if direction == "BUY" and close > ema20 and ema5 > ema20:
                    quality_score += 1
                elif direction == "SELL" and close < ema20 and ema5 < ema20:
                    quality_score += 1
                # Check 3: RSI
                if direction == "BUY" and rsi < 70:
                    quality_score += 1
                elif direction == "SELL" and rsi > 30:
                    quality_score += 1
                # Check 4: MACD
                if direction == "BUY" and macd_hist > 0:
                    quality_score += 1
                elif direction == "SELL" and macd_hist < 0:
                    quality_score += 1
                # Check 5: Not choppy
                recent = lookback["close"].iloc[-10:].diff().dropna()
                dir_changes = (recent > 0).astype(int).diff().abs().sum()
                if dir_changes <= 5:
                    quality_score += 1

                quality_pct = (quality_score / 5) * 100
                if quality_pct < 60:
                    continue

                # ── Open position ────────────────────────────────
                entry_price = close + (self.SLIPPAGE_PTS if direction == "BUY" else -self.SLIPPAGE_PTS)

                open_positions.append({
                    "direction": direction,
                    "entry_price": round(entry_price, 2),
                    "entry_time": bar_time,
                    "sl_distance": sl_points,
                    "target_distance": target_points,
                    "confidence": round(confidence, 1),
                    "quality_pct": round(quality_pct, 0),
                    "bars_held": 0,
                    "trail_high": 0.0,
                    "trailing_sl": 0.0,
                })
                bars_since_last_signal = 0

            except Exception as e:
                continue  # skip bars where prediction fails

        # ── 4. Close any remaining open positions at last bar ────
        last_bar = df.iloc[-1]
        for pos in open_positions:
            current_price = last_bar["close"]
            if pos["direction"] == "BUY":
                pnl_points = current_price - pos["entry_price"]
            else:
                pnl_points = pos["entry_price"] - current_price
            pnl_rupees = (pnl_points - self.SLIPPAGE_PTS) * lot_size - self.COMMISSION_PER_LOT
            equity += pnl_rupees
            pos["exit_price"] = round(current_price, 2)
            pos["exit_time"] = str(last_bar.name)
            pos["exit_reason"] = "END_OF_DATA"
            pos["pnl_points"] = round(pnl_points, 2)
            pos["pnl_rupees"] = round(pnl_rupees, 2)
            pos["bars_held_final"] = pos.get("bars_held", 0)
            trades.append(pos)

        # ── 5. Compute metrics ───────────────────────────────────
        metrics = self._compute_metrics(trades, equity_curve, initial_capital, max_drawdown)

        logger.info(f"[Backtest] Complete: {len(trades)} trades | Final equity: ₹{equity:.2f} | "
                    f"Win rate: {metrics.get('win_rate', 0):.1f}%")

        return self._sanitize(
            {
                "trades": trades,
                "equity_curve": equity_curve,
                "metrics": metrics,
                "params": {
                    "symbol": symbol,
                    "days": days,
                    "interval": interval,
                    "initial_capital": initial_capital,
                    "lot_size": lot_size,
                    "sl_points": sl_points,
                    "target_points": target_points,
                    "trailing_sl_pct": trailing_sl_pct,
                    "max_concurrent": max_concurrent,
                    "total_bars": len(df),
                    "date_range": f"{df.index[0]} → {df.index[-1]}",
                },
            }
        )

    # ══════════════════════════════════════════════════════════════
    # METRICS
    # ══════════════════════════════════════════════════════════════

    def _compute_metrics(
        self, trades: List[Dict], equity_curve: List[Dict],
        initial_capital: float, max_drawdown: float
    ) -> Dict:
        if not trades:
            return {
                "total_trades": 0, "win_rate": 0, "total_pnl": 0,
                "max_drawdown": 0, "sharpe_ratio": 0, "profit_factor": 0,
                "avg_win": 0, "avg_loss": 0, "expectancy": 0,
                "max_win_streak": 0, "max_lose_streak": 0,
                "avg_bars_held": 0,
            }

        pnls = [t["pnl_rupees"] for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]

        total_pnl = sum(pnls)
        win_rate = len(wins) / len(pnls) * 100 if pnls else 0
        avg_win = np.mean(wins) if wins else 0
        avg_loss = np.mean(losses) if losses else 0
        total_win_pnl = sum(wins)
        total_loss_pnl = abs(sum(losses))
        profit_factor = total_win_pnl / total_loss_pnl if total_loss_pnl > 0 else 0

        # Streaks
        max_win_streak = max_lose_streak = 0
        current_w = current_l = 0
        for p in pnls:
            if p > 0:
                current_w += 1
                current_l = 0
                max_win_streak = max(max_win_streak, current_w)
            else:
                current_l += 1
                current_w = 0
                max_lose_streak = max(max_lose_streak, current_l)

        # Sharpe ratio (annualized, assume 252 trading days, ~75 trades/day on 5m)
        if len(pnls) > 1:
            daily_returns = []
            # Group trades by day
            day_pnl: Dict[str, float] = {}
            for t in trades:
                day = t.get("exit_time", "")[:10]
                day_pnl[day] = day_pnl.get(day, 0) + t["pnl_rupees"]
            daily_returns = list(day_pnl.values())
            if daily_returns and np.std(daily_returns) > 0:
                sharpe = (np.mean(daily_returns) / np.std(daily_returns)) * math.sqrt(252)
            else:
                sharpe = 0
        else:
            sharpe = 0

        # Expectancy
        w_rate = win_rate / 100
        expectancy = w_rate * avg_win - (1 - w_rate) * abs(avg_loss) if pnls else 0

        # Avg bars held
        bars_held_list = [t.get("bars_held_final", 0) for t in trades]
        avg_bars = np.mean(bars_held_list) if bars_held_list else 0

        # Exit reason breakdown
        exit_reasons: Dict[str, int] = {}
        for t in trades:
            r = t.get("exit_reason", "UNKNOWN")
            exit_reasons[r] = exit_reasons.get(r, 0) + 1

        # Direction breakdown
        buy_trades = [t for t in trades if t["direction"] == "BUY"]
        sell_trades = [t for t in trades if t["direction"] == "SELL"]
        buy_win = len([t for t in buy_trades if t["pnl_rupees"] > 0])
        sell_win = len([t for t in sell_trades if t["pnl_rupees"] > 0])

        return {
            "total_trades": len(trades),
            "win_rate": round(win_rate, 1),
            "total_pnl": round(total_pnl, 2),
            "max_drawdown": round(max_drawdown, 2),
            "sharpe_ratio": round(sharpe, 2),
            "profit_factor": round(profit_factor, 2),
            "avg_win": round(avg_win, 2),
            "avg_loss": round(avg_loss, 2),
            "expectancy": round(expectancy, 2),
            "max_win_streak": max_win_streak,
            "max_lose_streak": max_lose_streak,
            "avg_bars_held": round(avg_bars, 1),
            "exit_reasons": exit_reasons,
            "buy_trades": len(buy_trades),
            "sell_trades": len(sell_trades),
            "buy_win_rate": round(buy_win / len(buy_trades) * 100, 1) if buy_trades else 0,
            "sell_win_rate": round(sell_win / len(sell_trades) * 100, 1) if sell_trades else 0,
            "final_equity": round(initial_capital + total_pnl, 2),
            "return_pct": round(total_pnl / initial_capital * 100, 2),
        }

    # ══════════════════════════════════════════════════════════════
    # JSON-SAFE SERIALIZATION
    # ══════════════════════════════════════════════════════════════

    @staticmethod
    def _sanitize(obj):
        """Recursively convert numpy/pandas types to native Python for JSON serialization."""
        if isinstance(obj, dict):
            return {k: BacktestEngine._sanitize(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [BacktestEngine._sanitize(v) for v in obj]
        elif isinstance(obj, (np.integer,)):
            return int(obj)
        elif isinstance(obj, (np.floating,)):
            return float(obj)
        elif isinstance(obj, np.ndarray):
            return obj.tolist()
        elif isinstance(obj, pd.Timestamp):
            return str(obj)
        elif isinstance(obj, (np.bool_,)):
            return bool(obj)
        return obj