"""
MARKET REGIME DETECTOR
Classifies market into: TRENDING | RANGING | ACCUMULATION | DISTRIBUTION

Uses:
- ADX (14) for trend strength
- Hurst exponent for mean-reversion vs trending
- Volume pattern analysis for accumulation/distribution
- Price structure (higher highs/lows vs lower highs/lows)
- Squeeze detection (Bollinger inside Keltner)

Regime → directly controls whether to trade and how to size levels.
"""

import numpy as np
import pandas as pd
from typing import Dict, Optional
from loguru import logger


class RegimeDetector:
    """
    Detect market regime from OHLCV data.
    
    Regimes:
      TRENDING_UP   — Strong uptrend, trade with trend
      TRENDING_DOWN — Strong downtrend, trade with trend  
      RANGING       — Sideways chop, avoid trend-following
      ACCUMULATION  — Smart money buying at lows, prepare for breakout up
      DISTRIBUTION  — Smart money selling at highs, prepare for breakdown
      SQUEEZE       — Volatility contraction → expect expansion soon
    """
    
    def __init__(self, adx_period: int = 14, hurst_window: int = 100,
                 vol_lookback: int = 50, structure_lookback: int = 30):
        self.adx_period = adx_period
        self.hurst_window = hurst_window
        self.vol_lookback = vol_lookback
        self.structure_lookback = structure_lookback
    
    # ── ADX Calculation ──────────────────────────────────────────────
    
    def _calc_adx(self, df: pd.DataFrame) -> pd.Series:
        """Average Directional Index — trend strength (0-100)."""
        high, low, close = df['high'], df['low'], df['close']
        p = self.adx_period
        
        plus_dm = high.diff().clip(lower=0)
        minus_dm = (-low.diff()).clip(lower=0)
        
        # When both are positive, keep only the larger
        mask = plus_dm > minus_dm
        plus_dm = plus_dm.where(mask, 0)
        minus_dm = minus_dm.where(~mask, 0)
        
        tr = pd.concat([
            high - low,
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs()
        ], axis=1).max(axis=1)
        
        atr = tr.ewm(span=p, min_periods=p).mean()
        plus_di = 100 * plus_dm.ewm(span=p, min_periods=p).mean() / (atr + 1e-10)
        minus_di = 100 * minus_dm.ewm(span=p, min_periods=p).mean() / (atr + 1e-10)
        
        dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di + 1e-10)
        adx = dx.ewm(span=p, min_periods=p).mean()
        
        return adx, plus_di, minus_di
    
    # ── Hurst Exponent ───────────────────────────────────────────────
    
    def _calc_hurst(self, series: pd.Series, max_lag: int = 20) -> float:
        """
        Rescaled range (R/S) Hurst exponent.
        H > 0.5 → trending (persistent), H < 0.5 → mean-reverting, H ≈ 0.5 → random.
        """
        vals = series.dropna().values
        if len(vals) < max_lag * 2:
            return 0.5  # Not enough data → assume random
        
        lags = range(2, max_lag + 1)
        rs_values = []
        
        for lag in lags:
            # Split into non-overlapping chunks
            chunks = [vals[i:i + lag] for i in range(0, len(vals) - lag + 1, lag)]
            rs_list = []
            for chunk in chunks:
                if len(chunk) < lag:
                    continue
                mean_c = np.mean(chunk)
                deviations = np.cumsum(chunk - mean_c)
                r = np.max(deviations) - np.min(deviations)
                s = np.std(chunk, ddof=1)
                if s > 1e-10:
                    rs_list.append(r / s)
            if rs_list:
                rs_values.append(np.mean(rs_list))
            else:
                rs_values.append(1.0)
        
        # Linear regression of log(R/S) vs log(lag)
        log_lags = np.log(list(lags))
        log_rs = np.log(np.array(rs_values) + 1e-10)
        
        if len(log_lags) < 2:
            return 0.5
        
        coeffs = np.polyfit(log_lags, log_rs, 1)
        return float(np.clip(coeffs[0], 0.0, 1.0))
    
    # ── Volume Profile Analysis ──────────────────────────────────────
    
    def _volume_trend(self, df: pd.DataFrame) -> Dict:
        """
        Analyze volume behavior to distinguish accumulation vs distribution.
        
        Accumulation: price flat/declining + volume increasing on up candles
        Distribution: price flat/rising + volume increasing on down candles
        """
        n = min(self.vol_lookback, len(df) - 1)
        recent = df.iloc[-n:]
        
        up_candles = recent[recent['close'] > recent['open']]
        down_candles = recent[recent['close'] <= recent['open']]
        
        avg_up_vol = up_candles['volume'].mean() if len(up_candles) > 0 else 0
        avg_down_vol = down_candles['volume'].mean() if len(down_candles) > 0 else 0
        total_vol = recent['volume'].mean()
        
        # Volume trend (increasing or decreasing over period)
        vol_first_half = recent.iloc[:n // 2]['volume'].mean()
        vol_second_half = recent.iloc[n // 2:]['volume'].mean()
        vol_trend = (vol_second_half - vol_first_half) / (vol_first_half + 1e-10)
        
        # Accumulation score: up-volume dominance with stable/falling price
        # Distribution score: down-volume dominance with stable/rising price
        up_vol_ratio = avg_up_vol / (total_vol + 1e-10)
        down_vol_ratio = avg_down_vol / (total_vol + 1e-10)
        
        return {
            'up_vol_ratio': up_vol_ratio,
            'down_vol_ratio': down_vol_ratio,
            'vol_trend': vol_trend,
            'avg_up_vol': avg_up_vol,
            'avg_down_vol': avg_down_vol,
        }
    
    # ── Price Structure ──────────────────────────────────────────────
    
    def _price_structure(self, df: pd.DataFrame) -> Dict:
        """
        Analyze swing highs/lows to detect structure.
        HH + HL = uptrend, LH + LL = downtrend, mixed = ranging.
        """
        n = min(self.structure_lookback, len(df) - 5)
        recent = df.iloc[-n:]
        
        # Find swing highs and lows (simple: local max/min over 5 bars)
        highs = recent['high'].values
        lows = recent['low'].values
        
        swing_highs = []
        swing_lows = []
        
        for i in range(2, len(highs) - 2):
            if highs[i] > highs[i - 1] and highs[i] > highs[i - 2] and \
               highs[i] > highs[i + 1] and highs[i] > highs[i + 2]:
                swing_highs.append(highs[i])
            if lows[i] < lows[i - 1] and lows[i] < lows[i - 2] and \
               lows[i] < lows[i + 1] and lows[i] < lows[i + 2]:
                swing_lows.append(lows[i])
        
        # Count higher highs / lower highs
        hh_count = 0
        lh_count = 0
        for i in range(1, len(swing_highs)):
            if swing_highs[i] > swing_highs[i - 1]:
                hh_count += 1
            else:
                lh_count += 1
        
        hl_count = 0
        ll_count = 0
        for i in range(1, len(swing_lows)):
            if swing_lows[i] > swing_lows[i - 1]:
                hl_count += 1
            else:
                ll_count += 1
        
        # Price range contraction (ratio of recent range to older range)
        if n >= 20:
            first_range = recent.iloc[:n // 2]['high'].max() - recent.iloc[:n // 2]['low'].min()
            second_range = recent.iloc[n // 2:]['high'].max() - recent.iloc[n // 2:]['low'].min()
            range_contraction = second_range / (first_range + 1e-10)
        else:
            range_contraction = 1.0
        
        return {
            'hh': hh_count, 'lh': lh_count,
            'hl': hl_count, 'll': ll_count,
            'swing_highs': swing_highs,
            'swing_lows': swing_lows,
            'range_contraction': range_contraction,
        }
    
    # ── Squeeze Detection ────────────────────────────────────────────
    
    def _detect_squeeze(self, df: pd.DataFrame, bb_period: int = 20, 
                         kc_period: int = 20, kc_mult: float = 1.5) -> bool:
        """
        Bollinger Bands inside Keltner Channel = squeeze (vol contraction).
        """
        close = df['close']
        high, low = df['high'], df['low']
        
        # Bollinger Bands
        bb_mid = close.rolling(bb_period).mean()
        bb_std = close.rolling(bb_period).std()
        bb_upper = bb_mid + 2 * bb_std
        bb_lower = bb_mid - 2 * bb_std
        
        # Keltner Channel
        tr = pd.concat([
            high - low,
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs()
        ], axis=1).max(axis=1)
        kc_atr = tr.rolling(kc_period).mean()
        kc_mid = close.rolling(kc_period).mean()
        kc_upper = kc_mid + kc_mult * kc_atr
        kc_lower = kc_mid - kc_mult * kc_atr
        
        # Squeeze = BB inside KC
        is_squeeze = (bb_upper.iloc[-1] < kc_upper.iloc[-1]) and \
                     (bb_lower.iloc[-1] > kc_lower.iloc[-1])
        
        return is_squeeze
    
    # ── Main Classification ──────────────────────────────────────────
    
    def classify(self, df: pd.DataFrame) -> Dict:
        """
        Classify the current market regime.
        
        Returns:
            {
                'regime': str,          # TRENDING_UP | TRENDING_DOWN | RANGING | ACCUMULATION | DISTRIBUTION | SQUEEZE
                'regime_strength': float, # 0-100 confidence in classification
                'adx': float,
                'hurst': float,
                'should_trade': bool,    # Whether to take trend-following trades
                'regime_note': str,
                'vol_profile': dict,
                'structure': dict,
            }
        """
        if len(df) < 60:
            return {
                'regime': 'UNKNOWN',
                'regime_strength': 0,
                'adx': 0, 'hurst': 0.5,
                'should_trade': False,
                'regime_note': 'Insufficient data',
                'vol_profile': {}, 'structure': {},
            }
        
        # 1. ADX — trend strength
        adx_series, plus_di, minus_di = self._calc_adx(df)
        adx = float(adx_series.iloc[-1]) if not adx_series.empty else 0
        di_plus = float(plus_di.iloc[-1]) if not plus_di.empty else 0
        di_minus = float(minus_di.iloc[-1]) if not minus_di.empty else 0
        
        # 2. Hurst exponent — trending vs mean-reverting
        returns = df['close'].pct_change().dropna()
        hurst = self._calc_hurst(returns.iloc[-self.hurst_window:])
        
        # 3. Volume analysis
        vol = self._volume_trend(df)
        
        # 4. Price structure
        structure = self._price_structure(df)
        
        # 5. Squeeze check
        is_squeeze = self._detect_squeeze(df)
        
        # ── Decision Logic ───────────────────────────────────────────
        
        # Price direction over lookback
        price_change_pct = (df['close'].iloc[-1] - df['close'].iloc[-self.structure_lookback]) / \
                           df['close'].iloc[-self.structure_lookback] * 100
        
        regime = 'RANGING'
        regime_strength = 50
        should_trade = False
        note = ''
        
        # SQUEEZE — volatility contraction, expect expansion
        if is_squeeze:
            regime = 'SQUEEZE'
            regime_strength = 70
            should_trade = False  # Wait for breakout
            note = 'Volatility squeeze — wait for expansion breakout'
        
        # TRENDING — ADX > 25 AND Hurst > 0.55
        elif adx > 25 and hurst > 0.52:
            if di_plus > di_minus:
                regime = 'TRENDING_UP'
                note = f'Strong uptrend (ADX={adx:.0f}, H={hurst:.2f})'
            else:
                regime = 'TRENDING_DOWN'
                note = f'Strong downtrend (ADX={adx:.0f}, H={hurst:.2f})'
            regime_strength = min(adx * 1.5 + (hurst - 0.5) * 100, 100)
            should_trade = True
        
        # ACCUMULATION — low ADX + price flat/down + up-volume dominance
        elif adx < 25 and vol['up_vol_ratio'] > 1.15 and price_change_pct < 0.3:
            regime = 'ACCUMULATION'
            regime_strength = min(vol['up_vol_ratio'] * 50, 90)
            should_trade = False  # Don't trade yet — wait for markup
            note = f'Accumulation phase — smart money buying (up_vol={vol["up_vol_ratio"]:.2f})'
        
        # DISTRIBUTION — low ADX + price flat/up + down-volume dominance
        elif adx < 25 and vol['down_vol_ratio'] > 1.15 and price_change_pct > -0.3:
            regime = 'DISTRIBUTION'
            regime_strength = min(vol['down_vol_ratio'] * 50, 90)
            should_trade = False  # Don't trade yet — wait for markdown
            note = f'Distribution phase — smart money selling (down_vol={vol["down_vol_ratio"]:.2f})'
        
        # RANGING — low ADX + Hurst < 0.5 (mean-reverting)
        elif adx < 20 and hurst < 0.48:
            regime = 'RANGING'
            regime_strength = min((0.5 - hurst) * 200 + (25 - adx) * 2, 90)
            should_trade = False  # Trend-following will fail
            note = f'Choppy range (ADX={adx:.0f}, H={hurst:.2f}) — avoid trend trades'
        
        # WEAK TREND — moderate ADX, might work with caution
        elif adx >= 20:
            if di_plus > di_minus:
                regime = 'TRENDING_UP'
                note = f'Weak uptrend (ADX={adx:.0f})'
            else:
                regime = 'TRENDING_DOWN'
                note = f'Weak downtrend (ADX={adx:.0f})'
            regime_strength = min(adx * 1.2, 60)
            should_trade = True
        
        else:
            regime = 'RANGING'
            regime_strength = 40
            should_trade = False
            note = f'No clear regime (ADX={adx:.0f}, H={hurst:.2f})'
        
        return {
            'regime': regime,
            'regime_strength': round(regime_strength, 1),
            'adx': round(adx, 1),
            'hurst': round(hurst, 3),
            'should_trade': should_trade,
            'regime_note': note,
            'is_squeeze': is_squeeze,
            'di_plus': round(di_plus, 1),
            'di_minus': round(di_minus, 1),
            'price_change_pct': round(price_change_pct, 2),
            'vol_profile': {k: round(v, 3) if isinstance(v, float) else v 
                           for k, v in vol.items()},
            'structure': {k: v for k, v in structure.items() 
                         if k not in ('swing_highs', 'swing_lows')},
        }
