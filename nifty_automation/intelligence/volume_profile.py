"""
VOLUME PROFILE ENGINE
Calculates real volume-at-price distribution → POC, VAH, VAL, HVN/LVN.

These are REAL support/resistance levels based on where actual volume transacted,
not arbitrary high/low points.

POC  = Point of Control (price with highest volume) — strongest magnet
VAH  = Value Area High (top of 70% volume zone) — resistance
VAL  = Value Area Low  (bottom of 70% volume zone) — support
HVN  = High Volume Nodes — strong S/R zones
LVN  = Low Volume Nodes — price accelerates through these
"""

import numpy as np
import pandas as pd
from typing import Dict, List, Tuple
from loguru import logger


class VolumeProfile:
    """
    Build volume-at-price profile from OHLCV data.
    Uses typical price distribution within each candle.
    """
    
    def __init__(self, num_bins: int = 50, value_area_pct: float = 0.70):
        """
        Args:
            num_bins: Number of price bins for the profile
            value_area_pct: Fraction of total volume defining the value area (0.70 = 70%)
        """
        self.num_bins = num_bins
        self.value_area_pct = value_area_pct
    
    def build_profile(self, df: pd.DataFrame, lookback: int = None) -> Dict:
        """
        Build volume profile from OHLCV data.
        
        Each candle's volume is distributed across its high-low range,
        weighted toward the close (typical price).
        
        Args:
            df: OHLCV DataFrame
            lookback: Number of candles to analyze (None = all)
            
        Returns:
            {
                'poc': float,           # Point of Control
                'vah': float,           # Value Area High
                'val': float,           # Value Area Low
                'hvn': List[float],     # High Volume Nodes
                'lvn': List[float],     # Low Volume Nodes
                'profile': Dict,        # Full price→volume mapping
                'price_bins': array,
                'volume_at_price': array,
            }
        """
        if lookback:
            data = df.iloc[-lookback:]
        else:
            data = df
        
        if len(data) < 10:
            return self._empty_profile(df['close'].iloc[-1])
        
        # Price range for binning
        price_low = data['low'].min()
        price_high = data['high'].max()
        
        if price_high - price_low < 1:  # Flat market edge case
            return self._empty_profile(df['close'].iloc[-1])
        
        # Create price bins
        bin_edges = np.linspace(price_low, price_high, self.num_bins + 1)
        bin_centers = (bin_edges[:-1] + bin_edges[1:]) / 2
        volume_at_price = np.zeros(self.num_bins)
        
        # Distribute each candle's volume across its range
        for _, row in data.iterrows():
            candle_low = row['low']
            candle_high = row['high']
            candle_close = row['close']
            candle_vol = row['volume']
            
            if candle_vol <= 0 or candle_high <= candle_low:
                continue
            
            # Find which bins this candle spans
            low_bin = np.searchsorted(bin_edges, candle_low, side='right') - 1
            high_bin = np.searchsorted(bin_edges, candle_high, side='right') - 1
            
            low_bin = max(0, min(low_bin, self.num_bins - 1))
            high_bin = max(0, min(high_bin, self.num_bins - 1))
            
            if low_bin == high_bin:
                volume_at_price[low_bin] += candle_vol
            else:
                # Weight more volume toward typical price (close)
                for b in range(low_bin, high_bin + 1):
                    center = bin_centers[b]
                    # Gaussian weight centered on close price
                    dist = abs(center - candle_close) / (candle_high - candle_low + 1e-10)
                    weight = np.exp(-2 * dist ** 2)  # Higher near close
                    volume_at_price[b] += candle_vol * weight
        
        # Normalize
        total_vol = volume_at_price.sum()
        if total_vol <= 0:
            return self._empty_profile(df['close'].iloc[-1])
        
        # POC — price level with maximum volume
        poc_idx = np.argmax(volume_at_price)
        poc = float(bin_centers[poc_idx])
        
        # Value Area — 70% of volume centered on POC
        vah, val = self._calc_value_area(bin_centers, volume_at_price, poc_idx, total_vol)
        
        # HVN / LVN detection
        hvn, lvn = self._detect_nodes(bin_centers, volume_at_price, total_vol)
        
        return {
            'poc': round(poc, 2),
            'vah': round(vah, 2),
            'val': round(val, 2),
            'hvn': [round(x, 2) for x in hvn],
            'lvn': [round(x, 2) for x in lvn],
            'price_bins': bin_centers,
            'volume_at_price': volume_at_price,
            'total_volume': float(total_vol),
        }
    
    def _calc_value_area(self, bins: np.ndarray, volumes: np.ndarray,
                         poc_idx: int, total_vol: float) -> Tuple[float, float]:
        """
        Expand outward from POC until 70% of volume is included.
        """
        target_vol = total_vol * self.value_area_pct
        included_vol = volumes[poc_idx]
        low_idx = poc_idx
        high_idx = poc_idx
        
        while included_vol < target_vol:
            # Compare volume one step above vs one step below
            vol_above = volumes[high_idx + 1] if high_idx + 1 < len(volumes) else 0
            vol_below = volumes[low_idx - 1] if low_idx - 1 >= 0 else 0
            
            if vol_above == 0 and vol_below == 0:
                break
            
            if vol_above >= vol_below:
                high_idx = min(high_idx + 1, len(volumes) - 1)
                included_vol += vol_above
            else:
                low_idx = max(low_idx - 1, 0)
                included_vol += vol_below
            
            if low_idx == 0 and high_idx == len(volumes) - 1:
                break
        
        return float(bins[high_idx]), float(bins[low_idx])
    
    def _detect_nodes(self, bins: np.ndarray, volumes: np.ndarray,
                      total_vol: float) -> Tuple[List[float], List[float]]:
        """
        High Volume Nodes (HVN) = strong S/R.
        Low Volume Nodes (LVN) = price moves fast through these.
        """
        avg_vol = total_vol / len(volumes)
        
        hvn = []
        lvn = []
        
        for i in range(1, len(volumes) - 1):
            vol = volumes[i]
            # HVN: significantly above average and local peak
            if vol > avg_vol * 1.5 and vol >= volumes[i - 1] and vol >= volumes[i + 1]:
                hvn.append(float(bins[i]))
            # LVN: significantly below average and local trough
            elif vol < avg_vol * 0.5 and vol <= volumes[i - 1] and vol <= volumes[i + 1]:
                lvn.append(float(bins[i]))
        
        return hvn[:5], lvn[:5]  # Top 5 each
    
    def _empty_profile(self, current_price: float) -> Dict:
        """Return empty profile when data is insufficient."""
        return {
            'poc': round(current_price, 2),
            'vah': round(current_price + 10, 2),
            'val': round(current_price - 10, 2),
            'hvn': [],
            'lvn': [],
            'price_bins': np.array([]),
            'volume_at_price': np.array([]),
            'total_volume': 0,
        }
    
    def get_nearest_levels(self, current_price: float, profile: Dict,
                           direction: str = 'BUY') -> Dict:
        """
        Get the nearest structure levels from the volume profile.
        
        For BUY:
          - Support = nearest HVN/VAL below price
          - Target = nearest HVN/VAH above price (or next LVN for acceleration)
          
        For SELL:
          - Resistance = nearest HVN/VAH above price
          - Target = nearest HVN/VAL below price
        
        Returns:
            {
                'support': float,
                'resistance': float,
                'target_level': float,
                'sl_level': float,
                'poc': float,
            }
        """
        poc = profile['poc']
        vah = profile['vah']
        val = profile['val']
        hvn = profile.get('hvn', [])
        
        # All significant levels sorted
        all_levels = sorted(set([poc, vah, val] + hvn))
        
        # Levels above and below current price
        above = [l for l in all_levels if l > current_price + 2]  # 2pt buffer
        below = [l for l in all_levels if l < current_price - 2]
        
        nearest_support = below[-1] if below else val
        nearest_resistance = above[0] if above else vah
        
        # Track whether levels are real VP nodes or synthetic placeholders
        is_synthetic = False
        
        # Edge case: price outside profile range — ensure support < resistance
        if nearest_support >= nearest_resistance:
            spread = vah - val if vah > val else 20  # fallback 20pts
            nearest_support = current_price - spread * 0.4
            nearest_resistance = current_price + spread * 0.4
            is_synthetic = True
        
        if direction == 'BUY':
            target_level = nearest_resistance
            sl_level = nearest_support
        else:  # SELL
            target_level = nearest_support  
            sl_level = nearest_resistance
        
        return {
            'support': round(nearest_support, 2),
            'resistance': round(nearest_resistance, 2),
            'target_level': round(target_level, 2),
            'sl_level': round(sl_level, 2),
            'poc': round(poc, 2),
            'is_synthetic': is_synthetic,
        }
