"""
INDIA VIX INTEGRATION
Fetches real India VIX data from Dhan API and provides:
- Current VIX level
- VIX percentile (where are we relative to history)
- VIX trend (expanding or contracting)
- Dynamic multipliers for SL/target sizing

VIX Rules for Scalping:
  VIX < 13  → Low vol, tight SL, extended targets (trending cleanly)
  VIX 13-18 → Normal, standard levels
  VIX 18-25 → Elevated, widen SL, tighten target
  VIX > 25  → Extreme, reduce position size or skip trades
"""

import numpy as np
import pandas as pd
from typing import Dict, Optional
from loguru import logger


# India VIX on Dhan
VIX_SECURITY_ID = "26017"
VIX_EXCHANGE = "NSE_EQ"
VIX_INSTRUMENT = "EQUITY"

# Historical percentile reference (approximate VIX distribution)
VIX_PERCENTILE_TABLE = {
    10: 10.5, 20: 11.5, 30: 12.5, 40: 13.5, 50: 14.5,
    60: 16.0, 70: 18.0, 80: 21.0, 90: 25.0, 95: 30.0
}


class VIXAnalyzer:
    """
    Analyze India VIX for dynamic risk management.
    
    Provides multipliers that scale SL/target/position size
    based on current volatility regime.
    """
    
    def __init__(self, dhan_client=None):
        self.dhan_client = dhan_client
        self._last_vix = None
        self._vix_history = None
    
    def fetch_vix(self) -> Optional[Dict]:
        """
        Fetch current India VIX value from Dhan API.
        
        Returns:
            {
                'vix': float,
                'vix_change': float,      # % change from prev candle
                'vix_trend': str,          # EXPANDING | CONTRACTING | STABLE
                'vix_percentile': int,     # Where in historical range (0-100)
                'vol_regime': str,         # LOW | NORMAL | ELEVATED | EXTREME
                'sl_multiplier': float,    # Scale SL by this
                'target_multiplier': float, # Scale target by this
                'position_scale': float,   # Scale position size by this (1.0 = normal)
                'trade_allowed': bool,     # Whether to trade at all
            }
        """
        if self.dhan_client is None:
            return self._fallback_vix()
        
        try:
            # Fetch VIX candles (5-min, 5 days for history)
            vix_df = self.dhan_client.get_historical_candles(
                security_id=VIX_SECURITY_ID,
                exchange_segment=VIX_EXCHANGE,
                instrument=VIX_INSTRUMENT,
                interval=5,
                days=5,
            )
            
            if vix_df is None or vix_df.empty or len(vix_df) < 5:
                logger.warning("VIX data insufficient, using fallback")
                return self._fallback_vix()
            
            self._vix_history = vix_df
            return self._analyze_vix(vix_df)
            
        except Exception as e:
            logger.warning(f"VIX fetch failed: {e}, using fallback")
            return self._fallback_vix()
    
    def _analyze_vix(self, vix_df: pd.DataFrame) -> Dict:
        """Analyze VIX data and generate multipliers."""
        current_vix = float(vix_df['close'].iloc[-1])
        prev_vix = float(vix_df['close'].iloc[-2]) if len(vix_df) > 1 else current_vix
        
        self._last_vix = current_vix
        
        # VIX change
        vix_change = ((current_vix - prev_vix) / (prev_vix + 1e-10)) * 100
        
        # VIX trend — look at last 10 candles 
        recent = vix_df['close'].iloc[-10:]
        vix_ma5 = recent.rolling(5).mean().iloc[-1] if len(recent) >= 5 else current_vix
        
        if current_vix > vix_ma5 * 1.02:
            vix_trend = 'EXPANDING'
        elif current_vix < vix_ma5 * 0.98:
            vix_trend = 'CONTRACTING'
        else:
            vix_trend = 'STABLE'
        
        # Percentile
        vix_percentile = self._calc_percentile(current_vix)
        
        # Vol regime + multipliers
        regime_data = self._get_regime(current_vix, vix_trend)
        
        return {
            'vix': round(current_vix, 2),
            'vix_change': round(vix_change, 2),
            'vix_trend': vix_trend,
            'vix_percentile': vix_percentile,
            **regime_data,
        }
    
    def _calc_percentile(self, vix: float) -> int:
        """Approximate percentile from historical distribution."""
        for pct in sorted(VIX_PERCENTILE_TABLE.keys()):
            if vix <= VIX_PERCENTILE_TABLE[pct]:
                return pct
        return 99
    
    def _get_regime(self, vix: float, trend: str) -> Dict:
        """
        Map VIX to vol regime and dynamic multipliers.
        
        These multipliers directly scale SL/target distances.
        """
        if vix < 13:
            return {
                'vol_regime': 'LOW',
                'sl_multiplier': 0.8,       # Tighter SL (market moves slowly)
                'target_multiplier': 1.4,    # Extended target (clean trends)
                'position_scale': 1.2,       # Can afford larger position
                'trade_allowed': True,
            }
        elif vix < 18:
            return {
                'vol_regime': 'NORMAL',
                'sl_multiplier': 1.0,       # Standard SL
                'target_multiplier': 1.0,   # Standard target
                'position_scale': 1.0,
                'trade_allowed': True,
            }
        elif vix < 25:
            # Elevated — wider SL needed, shorter target
            adjust = 1.0 + (vix - 18) * 0.04  # Linear scale 1.0 → 1.28
            return {
                'vol_regime': 'ELEVATED',
                'sl_multiplier': min(adjust, 1.5),     # Wider SL
                'target_multiplier': max(1.0 / adjust, 0.7),  # Shorter target
                'position_scale': max(1.0 / adjust, 0.6),     # Smaller position
                'trade_allowed': True,
            }
        else:
            # Extreme — skip or tiny position
            return {
                'vol_regime': 'EXTREME',
                'sl_multiplier': 1.8,       # Very wide SL
                'target_multiplier': 0.6,   # Quick scalps only
                'position_scale': 0.3,      # 30% of normal size
                'trade_allowed': trend != 'EXPANDING',  # Don't trade if VIX still rising
            }
    
    def _fallback_vix(self) -> Dict:
        """When VIX data unavailable, use conservative defaults."""
        return {
            'vix': 0,
            'vix_change': 0,
            'vix_trend': 'UNKNOWN',
            'vix_percentile': 50,
            'vol_regime': 'NORMAL',
            'sl_multiplier': 1.0,
            'target_multiplier': 1.0,
            'position_scale': 1.0,
            'trade_allowed': True,
        }
