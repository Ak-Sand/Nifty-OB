"""
ATR-BASED VOLATILITY ANALYZER
Replaces broken India VIX API fetch with reliable ATR-based volatility measurement.

Uses the ATR (Average True Range) we already compute from 5-min candles to derive:
- Volatility regime (LOW / NORMAL / ELEVATED / EXTREME)
- Dynamic SL/target multipliers
- Position sizing guidance

Why ATR instead of VIX:
  1. Always available (no extra API call that might fail)
  2. Reflects actual intraday volatility, not yesterday's VIX close
  3. More relevant for 5-min scalping timeframe

ATR% Regime Thresholds (NIFTY 5-min, empirically calibrated):
  ATR% < 0.08  → LOW vol — tight SL, extended targets
  ATR% 0.08-0.18 → NORMAL — standard levels
  ATR% 0.18-0.30 → ELEVATED — widen SL, tighten target  
  ATR% > 0.30  → EXTREME — reduce size or skip
"""

import numpy as np
import pandas as pd
from typing import Dict, Optional
from loguru import logger


class VIXAnalyzer:
    """
    ATR-based volatility analyzer for dynamic risk management.
    
    Provides multipliers that scale SL/target/position size
    based on current intraday volatility regime.
    """
    
    def __init__(self, dhan_client=None):
        self.dhan_client = dhan_client  # kept for future real VIX integration
        self._last_atr_pct = None
    
    def analyze(self, atr: float, price: float, df: pd.DataFrame = None) -> Dict:
        """
        Analyze current volatility from ATR.
        
        Args:
            atr: Current ATR value (from 14-period ATR on 5-min candles)
            price: Current price
            df: Optional OHLCV DataFrame for trend detection
            
        Returns:
            {
                'atr_pct': float,           # ATR as % of price
                'vol_regime': str,          # LOW | NORMAL | ELEVATED | EXTREME
                'vol_label': str,           # Human-readable: "Low Vol" etc.
                'sl_multiplier': float,     # Scale SL by this
                'target_multiplier': float, # Scale target by this
                'position_scale': float,    # Scale position size (1.0 = normal)
                'trade_allowed': bool,      # Whether to trade at all
                'vol_trend': str,           # EXPANDING | CONTRACTING | STABLE
            }
        """
        if price <= 0 or atr <= 0:
            return self._fallback()
        
        atr_pct = (atr / price) * 100
        self._last_atr_pct = atr_pct
        
        # Detect vol trend from recent ATR changes
        vol_trend = self._detect_vol_trend(df) if df is not None else 'STABLE'
        
        # Map ATR% to regime + multipliers
        regime_data = self._get_regime(atr_pct, vol_trend)
        
        logger.debug(f"Vol analysis: ATR={atr:.1f}, ATR%={atr_pct:.3f}%, regime={regime_data['vol_regime']}")
        
        return {
            'atr_pct': round(atr_pct, 3),
            'vol_trend': vol_trend,
            **regime_data,
        }
    
    def _detect_vol_trend(self, df: pd.DataFrame) -> str:
        """Detect if volatility is expanding or contracting."""
        try:
            if len(df) < 20:
                return 'STABLE'
            
            # Compare recent ATR vs earlier ATR
            highs = df['high'].values
            lows = df['low'].values
            closes = df['close'].values
            
            # Simple true range for last 10 and prev 10 candles
            tr_recent = np.mean([
                max(highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1]))
                for i in range(-10, 0)
            ])
            tr_earlier = np.mean([
                max(highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1]))
                for i in range(-20, -10)
            ])
            
            if tr_earlier > 0:
                change = (tr_recent - tr_earlier) / tr_earlier
                if change > 0.15:
                    return 'EXPANDING'
                elif change < -0.15:
                    return 'CONTRACTING'
            return 'STABLE'
        except Exception:
            return 'STABLE'
    
    def _get_regime(self, atr_pct: float, vol_trend: str) -> Dict:
        """
        Map ATR% to volatility regime and dynamic multipliers.
        
        Thresholds calibrated for NIFTY 5-min candles:
          NIFTY ~23000, typical ATR 20-40pts → 0.09-0.17%
          Volatile sessions: ATR 50-70pts → 0.22-0.30%
        """
        if atr_pct < 0.08:
            return {
                'vol_regime': 'LOW',
                'vol_label': 'Low Vol',
                'sl_multiplier': 0.8,       # Tighter SL (market moves slowly)
                'target_multiplier': 1.4,    # Extended target (clean trends)
                'position_scale': 1.2,       # Can afford larger position
                'trade_allowed': True,
            }
        elif atr_pct < 0.18:
            return {
                'vol_regime': 'NORMAL',
                'vol_label': 'Normal',
                'sl_multiplier': 1.0,
                'target_multiplier': 1.0,
                'position_scale': 1.0,
                'trade_allowed': True,
            }
        elif atr_pct < 0.30:
            # Elevated — widen BOTH SL and target symmetrically
            # Bigger vol → bigger moves both directions → scale equally
            # Risk management via position_scale, NOT R:R squishing
            adjust = 1.0 + (atr_pct - 0.18) * 3.0  # Linear scale 1.0 → 1.36
            capped = min(adjust, 1.5)
            return {
                'vol_regime': 'ELEVATED',
                'vol_label': 'High Vol',
                'sl_multiplier': capped,
                'target_multiplier': capped,       # Symmetric — don't crush R:R
                'position_scale': max(1.0 / adjust, 0.6),
                'trade_allowed': True,
            }
        else:
            # Extreme — tiny position, symmetric scaling
            return {
                'vol_regime': 'EXTREME',
                'vol_label': 'Extreme',
                'sl_multiplier': 1.8,
                'target_multiplier': 1.8,           # Symmetric — same logic
                'position_scale': 0.3,
                'trade_allowed': vol_trend != 'EXPANDING',
            }
    
    def _fallback(self) -> Dict:
        """When ATR data unavailable, use conservative defaults."""
        return {
            'atr_pct': 0,
            'vol_regime': 'NORMAL',
            'vol_label': 'Normal',
            'vol_trend': 'STABLE',
            'sl_multiplier': 1.0,
            'target_multiplier': 1.0,
            'position_scale': 1.0,
            'trade_allowed': True,
        }
    
    # Legacy compatibility
    def fetch_vix(self) -> Dict:
        """Legacy method — returns fallback. Use analyze() instead."""
        return self._fallback()
