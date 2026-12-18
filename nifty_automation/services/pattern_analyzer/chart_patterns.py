"""
CHART PATTERN DETECTOR — Multi-candle geometric patterns
Uses scipy for peak/trough detection + linear regression for trendlines.

Detects: Double Top/Bottom, Head & Shoulders, Triangles, Flags/Pennants,
Channel breakouts, Support/Resistance breakouts with volume confirmation.

Designed for NIFTY 5-min scalping — tuned for intraday patterns (20-100 candles).
"""

import numpy as np
import pandas as pd
from scipy.signal import argrelextrema
from scipy.stats import linregress
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass
from loguru import logger


@dataclass
class ChartPattern:
    """Single detected chart pattern"""
    name: str                     # Pattern name (e.g., 'Double Top')
    direction: str                # 'BULLISH', 'BEARISH', or 'NEUTRAL'
    pattern_type: str             # 'reversal', 'continuation', 'breakout'
    reliability: str              # 'HIGH', 'MEDIUM', 'LOW'
    reliability_score: float      # 0.0 to 1.0
    start_index: int              # Where pattern starts in DataFrame
    end_index: int                # Where pattern ends
    key_levels: Dict              # Pattern-specific levels (neckline, targets, etc.)
    description: str = ""         # Human-readable explanation
    volume_confirmed: bool = False # Whether volume supports the pattern


class ChartPatternDetector:
    """
    Detects multi-candle chart patterns from OHLCV data using geometric algorithms.
    
    Patterns detected:
    - Double Top / Double Bottom
    - Head and Shoulders / Inverse H&S
    - Ascending / Descending / Symmetric Triangle
    - Bull / Bear Flag and Pennant
    - Channel breakout (up/down)
    - Support / Resistance breakout with volume
    - VWAP bounce / rejection
    """

    def __init__(self, 
                 peak_order: int = 5,
                 tolerance_pct: float = 0.15,
                 min_pattern_candles: int = 10,
                 max_pattern_candles: int = 100):
        """
        Args:
            peak_order: scipy argrelextrema order for peak detection (how many 
                       candles on each side to compare). 5 = local extrema 
                       over 11-candle window.
            tolerance_pct: Price tolerance for "same level" matching (% of price).
                          0.15% of 23000 ≈ 34 points.
            min_pattern_candles: Minimum pattern width in candles
            max_pattern_candles: Maximum lookback for pattern search
        """
        self.peak_order = peak_order
        self.tolerance_pct = tolerance_pct
        self.min_pattern = min_pattern_candles
        self.max_pattern = max_pattern_candles
        logger.info(f"ChartPatternDetector initialized | peak_order={peak_order} | "
                    f"tolerance={tolerance_pct}% | range={min_pattern_candles}-{max_pattern_candles} candles")

    def detect(self, df: pd.DataFrame) -> List[ChartPattern]:
        """
        Run all pattern detectors on the DataFrame.
        
        Args:
            df: OHLCV DataFrame with at least max_pattern_candles rows.
        
        Returns:
            List of ChartPattern objects, sorted by reliability (highest first)
        """
        if len(df) < self.min_pattern + 10:
            logger.warning(f"ChartPatternDetector: Need ≥{self.min_pattern + 10} candles, got {len(df)}")
            return []

        # Work with the recent window
        window = df.iloc[-self.max_pattern:].copy()
        
        # Extract arrays
        highs = window['high'].values if 'high' in window.columns else window['High'].values
        lows = window['low'].values if 'low' in window.columns else window['Low'].values
        closes = window['close'].values if 'close' in window.columns else window['Close'].values
        volumes = window['volume'].values if 'volume' in window.columns else (
            window['Volume'].values if 'Volume' in window.columns else np.ones(len(window))
        )

        # Find peaks and troughs
        peak_indices = self._find_peaks(highs)
        trough_indices = self._find_troughs(lows)

        detected: List[ChartPattern] = []

        # Run all detectors
        detectors = [
            ('Double Top',          self._detect_double_top,        highs, lows, closes, volumes, peak_indices, trough_indices, window),
            ('Double Bottom',       self._detect_double_bottom,     highs, lows, closes, volumes, peak_indices, trough_indices, window),
            ('Head & Shoulders',    self._detect_head_shoulders,    highs, lows, closes, volumes, peak_indices, trough_indices, window),
            ('Inv Head & Shoulders',self._detect_inv_head_shoulders,highs, lows, closes, volumes, peak_indices, trough_indices, window),
            ('Ascending Triangle',  self._detect_asc_triangle,      highs, lows, closes, volumes, peak_indices, trough_indices, window),
            ('Descending Triangle', self._detect_desc_triangle,     highs, lows, closes, volumes, peak_indices, trough_indices, window),
            ('Symmetric Triangle',  self._detect_sym_triangle,      highs, lows, closes, volumes, peak_indices, trough_indices, window),
            ('Bull Flag',           self._detect_bull_flag,          highs, lows, closes, volumes, peak_indices, trough_indices, window),
            ('Bear Flag',           self._detect_bear_flag,          highs, lows, closes, volumes, peak_indices, trough_indices, window),
            ('Channel Breakout',    self._detect_channel_breakout,  highs, lows, closes, volumes, peak_indices, trough_indices, window),
            ('S/R Breakout',        self._detect_sr_breakout,       highs, lows, closes, volumes, peak_indices, trough_indices, window),
            ('VWAP Reaction',       self._detect_vwap_reaction,     highs, lows, closes, volumes, peak_indices, trough_indices, window),
        ]

        for name, detector, *args in detectors:
            try:
                result = detector(*args)
                if result:
                    if isinstance(result, list):
                        detected.extend(result)
                    else:
                        detected.append(result)
            except Exception as e:
                logger.debug(f"Chart pattern detector '{name}' failed: {e}")

        # Sort by reliability
        reliability_order = {'HIGH': 0, 'MEDIUM': 1, 'LOW': 2}
        detected.sort(key=lambda p: (reliability_order.get(p.reliability, 3), -p.end_index))

        if detected:
            logger.info(f"ChartPatternDetector: {len(detected)} patterns | " +
                       " | ".join(f"{p.name}({p.direction[0]})" for p in detected[:5]))

        return detected

    def detect_summary(self, df: pd.DataFrame) -> Dict:
        """Summary dict for API consumption"""
        patterns = self.detect(df)
        
        bullish = [p for p in patterns if p.direction == 'BULLISH']
        bearish = [p for p in patterns if p.direction == 'BEARISH']

        # Weighted directional score
        score = 0.0
        for p in patterns:
            sign = 1.0 if p.direction == 'BULLISH' else (-1.0 if p.direction == 'BEARISH' else 0.0)
            vol_mult = 1.3 if p.volume_confirmed else 1.0
            score += sign * p.reliability_score * vol_mult

        # Normalize
        if patterns:
            max_possible = sum(p.reliability_score * (1.3 if p.volume_confirmed else 1.0) for p in patterns)
            if max_possible > 0:
                score = score / max_possible

        dominant = 'NEUTRAL'
        if len(bullish) > len(bearish) and score > 0.1:
            dominant = 'BULLISH'
        elif len(bearish) > len(bullish) and score < -0.1:
            dominant = 'BEARISH'

        return {
            'patterns': [self._pattern_to_dict(p) for p in patterns],
            'bullish_count': len(bullish),
            'bearish_count': len(bearish),
            'total_count': len(patterns),
            'dominant_direction': dominant,
            'weighted_score': round(score, 4),
        }

    # ═══════════════════════════════════════════════════════════════
    # PEAK / TROUGH DETECTION
    # ═══════════════════════════════════════════════════════════════

    def _find_peaks(self, highs: np.ndarray) -> np.ndarray:
        """Find local maxima (swing highs)"""
        indices = argrelextrema(highs, np.greater_equal, order=self.peak_order)[0]
        return indices

    def _find_troughs(self, lows: np.ndarray) -> np.ndarray:
        """Find local minima (swing lows)"""
        indices = argrelextrema(lows, np.less_equal, order=self.peak_order)[0]
        return indices

    def _levels_match(self, price1: float, price2: float) -> bool:
        """Check if two price levels are approximately equal (within tolerance)"""
        avg = (price1 + price2) / 2
        return abs(price1 - price2) / avg * 100 <= self.tolerance_pct

    def _avg_volume_ratio(self, volumes: np.ndarray, start: int, end: int) -> float:
        """Ratio of volume in range vs average volume"""
        if len(volumes) == 0:
            return 1.0
        segment = volumes[start:end+1]
        overall = volumes.mean()
        if overall == 0:
            return 1.0
        return segment.mean() / overall

    # ═══════════════════════════════════════════════════════════════
    # DOUBLE TOP / DOUBLE BOTTOM
    # ═══════════════════════════════════════════════════════════════

    def _detect_double_top(self, highs, lows, closes, volumes, peaks, troughs, window) -> Optional[ChartPattern]:
        """
        Double Top: Two peaks at approximately same level with a valley between.
        Bearish reversal pattern.
        Confirmed when price breaks below the neckline (the valley low).
        """
        if len(peaks) < 2:
            return None

        # Check last two peaks
        for i in range(len(peaks) - 1, 0, -1):
            p2 = peaks[i]       # More recent peak
            p1 = peaks[i - 1]   # Earlier peak

            # Pattern should span at least min_pattern candles
            if p2 - p1 < self.min_pattern:
                continue

            # Peaks must be at similar levels
            if not self._levels_match(highs[p1], highs[p2]):
                continue

            # Find the trough between the two peaks (neckline)
            between_troughs = troughs[(troughs > p1) & (troughs < p2)]
            if len(between_troughs) == 0:
                continue

            neckline_idx = between_troughs[np.argmin(lows[between_troughs])]
            neckline = lows[neckline_idx]

            # Current price should be near or below neckline for confirmation
            current_close = closes[-1]
            pattern_height = ((highs[p1] + highs[p2]) / 2) - neckline
            
            # Check if price has broken neckline or is approaching it
            is_confirmed = current_close <= neckline
            approaching = current_close <= neckline + pattern_height * 0.3

            if is_confirmed or approaching:
                vol_conf = self._avg_volume_ratio(volumes, p2, len(volumes)-1) > 1.1
                target = neckline - pattern_height  # Measured move target

                return ChartPattern(
                    name='Double Top',
                    direction='BEARISH',
                    pattern_type='reversal',
                    reliability='HIGH' if is_confirmed else 'MEDIUM',
                    reliability_score=0.85 if is_confirmed else 0.65,
                    start_index=p1,
                    end_index=p2,
                    key_levels={
                        'peak1': round(float(highs[p1]), 2),
                        'peak2': round(float(highs[p2]), 2),
                        'neckline': round(float(neckline), 2),
                        'target': round(float(target), 2),
                        'confirmed': is_confirmed,
                    },
                    description=f"Double Top at {highs[p1]:.0f}/{highs[p2]:.0f}, neckline {neckline:.0f}" +
                               (f" — CONFIRMED, target {target:.0f}" if is_confirmed else " — approaching neckline"),
                    volume_confirmed=vol_conf,
                )

        return None

    def _detect_double_bottom(self, highs, lows, closes, volumes, peaks, troughs, window) -> Optional[ChartPattern]:
        """
        Double Bottom: Two troughs at approximately same level with a peak between.
        Bullish reversal pattern.
        """
        if len(troughs) < 2:
            return None

        for i in range(len(troughs) - 1, 0, -1):
            t2 = troughs[i]
            t1 = troughs[i - 1]

            if t2 - t1 < self.min_pattern:
                continue

            if not self._levels_match(lows[t1], lows[t2]):
                continue

            between_peaks = peaks[(peaks > t1) & (peaks < t2)]
            if len(between_peaks) == 0:
                continue

            neckline_idx = between_peaks[np.argmax(highs[between_peaks])]
            neckline = highs[neckline_idx]

            current_close = closes[-1]
            pattern_height = neckline - ((lows[t1] + lows[t2]) / 2)

            is_confirmed = current_close >= neckline
            approaching = current_close >= neckline - pattern_height * 0.3

            if is_confirmed or approaching:
                vol_conf = self._avg_volume_ratio(volumes, t2, len(volumes)-1) > 1.1
                target = neckline + pattern_height

                return ChartPattern(
                    name='Double Bottom',
                    direction='BULLISH',
                    pattern_type='reversal',
                    reliability='HIGH' if is_confirmed else 'MEDIUM',
                    reliability_score=0.85 if is_confirmed else 0.65,
                    start_index=t1,
                    end_index=t2,
                    key_levels={
                        'trough1': round(float(lows[t1]), 2),
                        'trough2': round(float(lows[t2]), 2),
                        'neckline': round(float(neckline), 2),
                        'target': round(float(target), 2),
                        'confirmed': is_confirmed,
                    },
                    description=f"Double Bottom at {lows[t1]:.0f}/{lows[t2]:.0f}, neckline {neckline:.0f}" +
                               (f" — CONFIRMED, target {target:.0f}" if is_confirmed else " — approaching neckline"),
                    volume_confirmed=vol_conf,
                )

        return None

    # ═══════════════════════════════════════════════════════════════
    # HEAD & SHOULDERS
    # ═══════════════════════════════════════════════════════════════

    def _detect_head_shoulders(self, highs, lows, closes, volumes, peaks, troughs, window) -> Optional[ChartPattern]:
        """
        Head & Shoulders: Three peaks — middle (head) highest, two shoulders at similar levels.
        Bearish reversal.
        """
        if len(peaks) < 3:
            return None

        for i in range(len(peaks) - 1, 1, -1):
            right_shoulder = peaks[i]
            
            # Try each combination looking backward
            for j in range(i - 1, 0, -1):
                head = peaks[j]
                
                for k in range(j - 1, -1, -1):
                    left_shoulder = peaks[k]
                    
                    # Pattern span check
                    if right_shoulder - left_shoulder < self.min_pattern:
                        continue
                    if right_shoulder - left_shoulder > self.max_pattern:
                        break

                    # Head must be higher than both shoulders
                    if highs[head] <= highs[left_shoulder] or highs[head] <= highs[right_shoulder]:
                        continue

                    # Shoulders should be at similar levels
                    if not self._levels_match(highs[left_shoulder], highs[right_shoulder]):
                        continue

                    # Find neckline: troughs between left shoulder–head and head–right shoulder
                    t_left = troughs[(troughs > left_shoulder) & (troughs < head)]
                    t_right = troughs[(troughs > head) & (troughs < right_shoulder)]
                    
                    if len(t_left) == 0 or len(t_right) == 0:
                        continue

                    nl_left = lows[t_left[np.argmin(lows[t_left])]]
                    nl_right = lows[t_right[np.argmin(lows[t_right])]]
                    neckline = (nl_left + nl_right) / 2

                    current_close = closes[-1]
                    pattern_height = highs[head] - neckline
                    
                    is_confirmed = current_close <= neckline
                    approaching = current_close <= neckline + pattern_height * 0.2

                    if is_confirmed or approaching:
                        vol_conf = self._avg_volume_ratio(volumes, right_shoulder, len(volumes)-1) > 1.0
                        target = neckline - pattern_height

                        return ChartPattern(
                            name='Head & Shoulders',
                            direction='BEARISH',
                            pattern_type='reversal',
                            reliability='HIGH' if is_confirmed else 'MEDIUM',
                            reliability_score=0.90 if is_confirmed else 0.70,
                            start_index=left_shoulder,
                            end_index=right_shoulder,
                            key_levels={
                                'left_shoulder': round(float(highs[left_shoulder]), 2),
                                'head': round(float(highs[head]), 2),
                                'right_shoulder': round(float(highs[right_shoulder]), 2),
                                'neckline': round(float(neckline), 2),
                                'target': round(float(target), 2),
                                'confirmed': is_confirmed,
                            },
                            description=f"H&S: Head {highs[head]:.0f}, Shoulders {highs[left_shoulder]:.0f}/{highs[right_shoulder]:.0f}" +
                                       (f" — CONFIRMED" if is_confirmed else ""),
                            volume_confirmed=vol_conf,
                        )

        return None

    def _detect_inv_head_shoulders(self, highs, lows, closes, volumes, peaks, troughs, window) -> Optional[ChartPattern]:
        """
        Inverse Head & Shoulders: Three troughs — middle (head) lowest, two shoulders similar.
        Bullish reversal.
        """
        if len(troughs) < 3:
            return None

        for i in range(len(troughs) - 1, 1, -1):
            right_shoulder = troughs[i]
            
            for j in range(i - 1, 0, -1):
                head = troughs[j]
                
                for k in range(j - 1, -1, -1):
                    left_shoulder = troughs[k]
                    
                    if right_shoulder - left_shoulder < self.min_pattern:
                        continue
                    if right_shoulder - left_shoulder > self.max_pattern:
                        break

                    if lows[head] >= lows[left_shoulder] or lows[head] >= lows[right_shoulder]:
                        continue

                    if not self._levels_match(lows[left_shoulder], lows[right_shoulder]):
                        continue

                    p_left = peaks[(peaks > left_shoulder) & (peaks < head)]
                    p_right = peaks[(peaks > head) & (peaks < right_shoulder)]
                    
                    if len(p_left) == 0 or len(p_right) == 0:
                        continue

                    nl_left = highs[p_left[np.argmax(highs[p_left])]]
                    nl_right = highs[p_right[np.argmax(highs[p_right])]]
                    neckline = (nl_left + nl_right) / 2

                    current_close = closes[-1]
                    pattern_height = neckline - lows[head]
                    
                    is_confirmed = current_close >= neckline
                    approaching = current_close >= neckline - pattern_height * 0.2

                    if is_confirmed or approaching:
                        vol_conf = self._avg_volume_ratio(volumes, right_shoulder, len(volumes)-1) > 1.0
                        target = neckline + pattern_height

                        return ChartPattern(
                            name='Inverse Head & Shoulders',
                            direction='BULLISH',
                            pattern_type='reversal',
                            reliability='HIGH' if is_confirmed else 'MEDIUM',
                            reliability_score=0.90 if is_confirmed else 0.70,
                            start_index=left_shoulder,
                            end_index=right_shoulder,
                            key_levels={
                                'left_shoulder': round(float(lows[left_shoulder]), 2),
                                'head': round(float(lows[head]), 2),
                                'right_shoulder': round(float(lows[right_shoulder]), 2),
                                'neckline': round(float(neckline), 2),
                                'target': round(float(target), 2),
                                'confirmed': is_confirmed,
                            },
                            description=f"Inv H&S: Head {lows[head]:.0f}, Shoulders {lows[left_shoulder]:.0f}/{lows[right_shoulder]:.0f}" +
                                       (f" — CONFIRMED" if is_confirmed else ""),
                            volume_confirmed=vol_conf,
                        )

        return None

    # ═══════════════════════════════════════════════════════════════
    # TRIANGLES
    # ═══════════════════════════════════════════════════════════════

    def _fit_trendline(self, indices: np.ndarray, values: np.ndarray) -> Tuple[float, float, float]:
        """
        Fit a linear trendline to peak/trough values.
        Returns: (slope, intercept, r_squared)
        """
        if len(indices) < 2:
            return 0.0, values.mean() if len(values) > 0 else 0.0, 0.0
        
        slope, intercept, r_value, p_value, std_err = linregress(indices.astype(float), values.astype(float))
        return slope, intercept, r_value ** 2

    def _detect_asc_triangle(self, highs, lows, closes, volumes, peaks, troughs, window) -> Optional[ChartPattern]:
        """
        Ascending Triangle: Flat resistance (highs) + rising support (higher lows).
        Bullish breakout pattern.
        """
        if len(peaks) < 2 or len(troughs) < 2:
            return None

        # Need recent peaks and troughs
        recent_peaks = peaks[peaks > len(highs) - self.max_pattern]
        recent_troughs = troughs[troughs > len(lows) - self.max_pattern]
        
        if len(recent_peaks) < 2 or len(recent_troughs) < 2:
            return None

        # Flat resistance: peaks at similar levels (small slope)
        peak_slope, peak_intercept, peak_r2 = self._fit_trendline(recent_peaks, highs[recent_peaks])
        
        # Rising support: troughs making higher lows (positive slope)
        trough_slope, trough_intercept, trough_r2 = self._fit_trendline(recent_troughs, lows[recent_troughs])

        # Conditions for ascending triangle:
        # 1. Peak slope should be near flat (|slope| < threshold)
        # 2. Trough slope should be positive (rising lows)
        # 3. Lines should converge
        avg_price = closes[-1]
        flat_threshold = avg_price * 0.001  # Very small slope
        rising_threshold = avg_price * 0.0003  # Meaningful positive slope

        if abs(peak_slope) < flat_threshold and trough_slope > rising_threshold:
            resistance = float(highs[recent_peaks].mean())
            current_close = float(closes[-1])
            
            is_breakout = current_close > resistance
            approaching = current_close > resistance * 0.998

            if approaching:
                vol_conf = self._avg_volume_ratio(volumes, recent_troughs[0], len(volumes)-1) > 0.9
                target = resistance + (resistance - float(lows[recent_troughs[0]]))

                return ChartPattern(
                    name='Ascending Triangle',
                    direction='BULLISH',
                    pattern_type='breakout',
                    reliability='HIGH' if is_breakout else 'MEDIUM',
                    reliability_score=0.80 if is_breakout else 0.60,
                    start_index=int(min(recent_peaks[0], recent_troughs[0])),
                    end_index=int(max(recent_peaks[-1], recent_troughs[-1])),
                    key_levels={
                        'resistance': round(resistance, 2),
                        'support_slope': round(trough_slope, 4),
                        'target': round(target, 2),
                        'breakout': is_breakout,
                    },
                    description=f"Ascending Triangle, resistance at {resistance:.0f}" +
                               (f" — BREAKOUT above {resistance:.0f}" if is_breakout else ""),
                    volume_confirmed=vol_conf,
                )

        return None

    def _detect_desc_triangle(self, highs, lows, closes, volumes, peaks, troughs, window) -> Optional[ChartPattern]:
        """
        Descending Triangle: Flat support (lows) + falling resistance (lower highs).
        Bearish breakdown pattern.
        """
        if len(peaks) < 2 or len(troughs) < 2:
            return None

        recent_peaks = peaks[peaks > len(highs) - self.max_pattern]
        recent_troughs = troughs[troughs > len(lows) - self.max_pattern]
        
        if len(recent_peaks) < 2 or len(recent_troughs) < 2:
            return None

        peak_slope, _, _ = self._fit_trendline(recent_peaks, highs[recent_peaks])
        trough_slope, _, _ = self._fit_trendline(recent_troughs, lows[recent_troughs])

        avg_price = closes[-1]
        flat_threshold = avg_price * 0.001
        falling_threshold = avg_price * -0.0003

        if abs(trough_slope) < flat_threshold and peak_slope < falling_threshold:
            support = float(lows[recent_troughs].mean())
            current_close = float(closes[-1])

            is_breakdown = current_close < support
            approaching = current_close < support * 1.002

            if approaching:
                vol_conf = self._avg_volume_ratio(volumes, recent_peaks[0], len(volumes)-1) > 0.9
                target = support - (float(highs[recent_peaks[0]]) - support)

                return ChartPattern(
                    name='Descending Triangle',
                    direction='BEARISH',
                    pattern_type='breakout',
                    reliability='HIGH' if is_breakdown else 'MEDIUM',
                    reliability_score=0.80 if is_breakdown else 0.60,
                    start_index=int(min(recent_peaks[0], recent_troughs[0])),
                    end_index=int(max(recent_peaks[-1], recent_troughs[-1])),
                    key_levels={
                        'support': round(support, 2),
                        'resistance_slope': round(peak_slope, 4),
                        'target': round(target, 2),
                        'breakdown': is_breakdown,
                    },
                    description=f"Descending Triangle, support at {support:.0f}" +
                               (f" — BREAKDOWN below {support:.0f}" if is_breakdown else ""),
                    volume_confirmed=vol_conf,
                )

        return None

    def _detect_sym_triangle(self, highs, lows, closes, volumes, peaks, troughs, window) -> Optional[ChartPattern]:
        """
        Symmetric Triangle: Converging highs and lows (lower highs + higher lows).
        Neutral — breakout direction determines trade.
        """
        if len(peaks) < 2 or len(troughs) < 2:
            return None

        recent_peaks = peaks[peaks > len(highs) - self.max_pattern]
        recent_troughs = troughs[troughs > len(lows) - self.max_pattern]
        
        if len(recent_peaks) < 2 or len(recent_troughs) < 2:
            return None

        peak_slope, peak_int, _ = self._fit_trendline(recent_peaks, highs[recent_peaks])
        trough_slope, trough_int, _ = self._fit_trendline(recent_troughs, lows[recent_troughs])

        avg_price = closes[-1]
        slope_threshold = avg_price * 0.0002

        # Symmetric: peaks falling AND troughs rising (converging)
        if peak_slope < -slope_threshold and trough_slope > slope_threshold:
            current_close = float(closes[-1])
            
            # Project resistance and support at current bar
            n = len(highs) - 1
            proj_resistance = peak_int + peak_slope * n
            proj_support = trough_int + trough_slope * n
            
            # Determine breakout direction
            if current_close > proj_resistance:
                direction = 'BULLISH'
                is_breakout = True
            elif current_close < proj_support:
                direction = 'BEARISH'
                is_breakout = True
            else:
                direction = 'NEUTRAL'
                is_breakout = False

            pattern_height = abs(proj_resistance - proj_support)
            target_up = proj_resistance + pattern_height
            target_down = proj_support - pattern_height

            vol_conf = self._avg_volume_ratio(volumes, max(recent_peaks[0], recent_troughs[0]), len(volumes)-1) > 0.8

            return ChartPattern(
                name='Symmetric Triangle',
                direction=direction,
                pattern_type='breakout',
                reliability='MEDIUM' if is_breakout else 'LOW',
                reliability_score=0.70 if is_breakout else 0.45,
                start_index=int(min(recent_peaks[0], recent_troughs[0])),
                end_index=int(max(recent_peaks[-1], recent_troughs[-1])),
                key_levels={
                    'resistance': round(float(proj_resistance), 2),
                    'support': round(float(proj_support), 2),
                    'target_up': round(float(target_up), 2),
                    'target_down': round(float(target_down), 2),
                    'breakout': is_breakout,
                },
                description=f"Symmetric Triangle, range {proj_support:.0f}-{proj_resistance:.0f}" +
                           (f" — BREAKOUT {'UP' if direction == 'BULLISH' else 'DOWN'}" if is_breakout else " — coiling"),
                volume_confirmed=vol_conf,
            )

        return None

    # ═══════════════════════════════════════════════════════════════
    # FLAGS & PENNANTS
    # ═══════════════════════════════════════════════════════════════

    def _detect_bull_flag(self, highs, lows, closes, volumes, peaks, troughs, window) -> Optional[ChartPattern]:
        """
        Bull Flag: Sharp impulsive up-move (pole) followed by shallow down-sloping consolidation (flag).
        Bullish continuation.
        """
        n = len(closes)
        if n < 25:
            return None

        # Look for impulsive move in recent 40 candles
        for lookback in [30, 40, 50]:
            if n < lookback + 10:
                continue
                
            start = max(0, n - lookback)
            segment = closes[start:]
            
            # Find the pole: sharp up-move (>0.5% in <10 candles for 5-min NIFTY)
            best_pole = None
            for pole_start in range(0, len(segment) - 15):
                for pole_end in range(pole_start + 3, min(pole_start + 15, len(segment) - 5)):
                    move = (segment[pole_end] - segment[pole_start]) / segment[pole_start] * 100
                    if move > 0.3:  # At least 0.3% up-move
                        # Check flag: remaining candles should slope slightly down or sideways
                        flag_segment = segment[pole_end:]
                        if len(flag_segment) < 5:
                            continue
                        
                        flag_slope, _, flag_r2 = self._fit_trendline(
                            np.arange(len(flag_segment)), flag_segment
                        )
                        
                        # Flag should slope down gently or be flat
                        if flag_slope < 0 and abs(flag_slope) < abs(move * segment[pole_start] / 100) * 0.5:
                            # Flag range should be narrow compared to pole
                            flag_range = (flag_segment.max() - flag_segment.min()) / segment[pole_start] * 100
                            pole_range = move
                            
                            if flag_range < pole_range * 0.6:  # Flag narrower than 60% of pole
                                if best_pole is None or move > best_pole['move']:
                                    best_pole = {
                                        'start': start + pole_start,
                                        'end': start + pole_end,
                                        'move': move,
                                        'flag_slope': flag_slope,
                                    }

            if best_pole:
                current = float(closes[-1])
                pole_height = closes[best_pole['end']] - closes[best_pole['start']]
                target = current + pole_height  # Measured move = pole height

                vol_conf = self._avg_volume_ratio(
                    volumes, best_pole['start'], best_pole['end']
                ) > self._avg_volume_ratio(volumes, best_pole['end'], n - 1)

                return ChartPattern(
                    name='Bull Flag',
                    direction='BULLISH',
                    pattern_type='continuation',
                    reliability='MEDIUM',
                    reliability_score=0.70,
                    start_index=best_pole['start'],
                    end_index=n - 1,
                    key_levels={
                        'pole_start': round(float(closes[best_pole['start']]), 2),
                        'pole_end': round(float(closes[best_pole['end']]), 2),
                        'target': round(float(target), 2),
                        'pole_height': round(float(pole_height), 2),
                    },
                    description=f"Bull Flag: pole +{best_pole['move']:.1f}%, target {target:.0f}",
                    volume_confirmed=vol_conf,
                )

        return None

    def _detect_bear_flag(self, highs, lows, closes, volumes, peaks, troughs, window) -> Optional[ChartPattern]:
        """
        Bear Flag: Sharp down-move (pole) followed by shallow up-sloping consolidation.
        Bearish continuation.
        """
        n = len(closes)
        if n < 25:
            return None

        for lookback in [30, 40, 50]:
            if n < lookback + 10:
                continue
                
            start = max(0, n - lookback)
            segment = closes[start:]
            
            best_pole = None
            for pole_start in range(0, len(segment) - 15):
                for pole_end in range(pole_start + 3, min(pole_start + 15, len(segment) - 5)):
                    move = (segment[pole_start] - segment[pole_end]) / segment[pole_start] * 100
                    if move > 0.3:
                        flag_segment = segment[pole_end:]
                        if len(flag_segment) < 5:
                            continue
                        
                        flag_slope, _, _ = self._fit_trendline(
                            np.arange(len(flag_segment)), flag_segment
                        )
                        
                        if flag_slope > 0 and abs(flag_slope) < abs(move * segment[pole_start] / 100) * 0.5:
                            flag_range = (flag_segment.max() - flag_segment.min()) / segment[pole_start] * 100
                            
                            if flag_range < move * 0.6:
                                if best_pole is None or move > best_pole['move']:
                                    best_pole = {
                                        'start': start + pole_start,
                                        'end': start + pole_end,
                                        'move': move,
                                    }

            if best_pole:
                current = float(closes[-1])
                pole_height = closes[best_pole['start']] - closes[best_pole['end']]
                target = current - pole_height

                vol_conf = self._avg_volume_ratio(
                    volumes, best_pole['start'], best_pole['end']
                ) > self._avg_volume_ratio(volumes, best_pole['end'], n - 1)

                return ChartPattern(
                    name='Bear Flag',
                    direction='BEARISH',
                    pattern_type='continuation',
                    reliability='MEDIUM',
                    reliability_score=0.70,
                    start_index=best_pole['start'],
                    end_index=n - 1,
                    key_levels={
                        'pole_start': round(float(closes[best_pole['start']]), 2),
                        'pole_end': round(float(closes[best_pole['end']]), 2),
                        'target': round(float(target), 2),
                        'pole_height': round(float(pole_height), 2),
                    },
                    description=f"Bear Flag: pole -{best_pole['move']:.1f}%, target {target:.0f}",
                    volume_confirmed=vol_conf,
                )

        return None

    # ═══════════════════════════════════════════════════════════════
    # CHANNEL BREAKOUT & S/R BREAKOUT
    # ═══════════════════════════════════════════════════════════════

    def _detect_channel_breakout(self, highs, lows, closes, volumes, peaks, troughs, window) -> Optional[ChartPattern]:
        """
        Channel breakout: Price trading in a parallel channel, then breaks out.
        Direction depends on breakout side.
        """
        if len(peaks) < 3 or len(troughs) < 3:
            return None

        recent_peaks = peaks[peaks > len(highs) - 60]
        recent_troughs = troughs[troughs > len(lows) - 60]
        
        if len(recent_peaks) < 2 or len(recent_troughs) < 2:
            return None

        # Fit trendlines to peaks and troughs
        peak_slope, peak_int, peak_r2 = self._fit_trendline(recent_peaks, highs[recent_peaks])
        trough_slope, trough_int, trough_r2 = self._fit_trendline(recent_troughs, lows[recent_troughs])

        # Channel: slopes should be approximately parallel (similar direction)
        slope_diff = abs(peak_slope - trough_slope)
        avg_slope = (abs(peak_slope) + abs(trough_slope)) / 2

        if avg_slope > 0 and slope_diff / avg_slope < 0.5 and peak_r2 > 0.5 and trough_r2 > 0.5:
            # We have a channel!
            n = len(highs) - 1
            upper = peak_int + peak_slope * n
            lower = trough_int + trough_slope * n
            channel_width = upper - lower
            current = float(closes[-1])

            if current > upper:
                # Bullish breakout above channel
                return ChartPattern(
                    name='Channel Breakout Up',
                    direction='BULLISH',
                    pattern_type='breakout',
                    reliability='MEDIUM',
                    reliability_score=0.70,
                    start_index=int(min(recent_peaks[0], recent_troughs[0])),
                    end_index=n,
                    key_levels={
                        'upper_channel': round(float(upper), 2),
                        'lower_channel': round(float(lower), 2),
                        'target': round(float(upper + channel_width), 2),
                    },
                    description=f"Bullish channel breakout above {upper:.0f}",
                    volume_confirmed=self._avg_volume_ratio(volumes, n-5, n) > 1.1,
                )
            elif current < lower:
                return ChartPattern(
                    name='Channel Breakout Down',
                    direction='BEARISH',
                    pattern_type='breakout',
                    reliability='MEDIUM',
                    reliability_score=0.70,
                    start_index=int(min(recent_peaks[0], recent_troughs[0])),
                    end_index=n,
                    key_levels={
                        'upper_channel': round(float(upper), 2),
                        'lower_channel': round(float(lower), 2),
                        'target': round(float(lower - channel_width), 2),
                    },
                    description=f"Bearish channel breakdown below {lower:.0f}",
                    volume_confirmed=self._avg_volume_ratio(volumes, n-5, n) > 1.1,
                )

        return None

    def _detect_sr_breakout(self, highs, lows, closes, volumes, peaks, troughs, window) -> Optional[ChartPattern]:
        """
        Support/Resistance breakout: Price breaks a key level tested 2+ times, 
        with above-average volume.
        """
        n = len(closes)
        if n < 30:
            return None

        current = float(closes[-1])
        prev_close = float(closes[-2])
        avg_vol = float(volumes[-20:].mean()) if len(volumes) >= 20 else float(volumes.mean())
        curr_vol = float(volumes[-1])

        results = []

        # Check resistance breakout (using recent peaks)
        recent_peaks = peaks[peaks > n - 60]
        if len(recent_peaks) >= 2:
            # Cluster peaks at similar levels
            peak_levels = highs[recent_peaks]
            for level in peak_levels:
                touches = np.sum(np.abs(peak_levels - level) / level * 100 < self.tolerance_pct)
                if touches >= 2:  # Level tested 2+ times
                    # Current candle breaking above
                    if current > level and prev_close <= level and curr_vol > avg_vol * 1.1:
                        target = float(level) + (float(level) - float(lows[recent_peaks[0]:].min()))
                        results.append(ChartPattern(
                            name='Resistance Breakout',
                            direction='BULLISH',
                            pattern_type='breakout',
                            reliability='HIGH',
                            reliability_score=0.80,
                            start_index=int(recent_peaks[0]),
                            end_index=n - 1,
                            key_levels={
                                'level': round(float(level), 2),
                                'touches': int(touches),
                                'target': round(target, 2),
                            },
                            description=f"Resistance breakout at {level:.0f} ({touches} touches), vol {curr_vol/avg_vol:.1f}x avg",
                            volume_confirmed=True,
                        ))
                        break

        # Check support breakdown
        recent_troughs = troughs[troughs > n - 60]
        if len(recent_troughs) >= 2:
            trough_levels = lows[recent_troughs]
            for level in trough_levels:
                touches = np.sum(np.abs(trough_levels - level) / level * 100 < self.tolerance_pct)
                if touches >= 2:
                    if current < level and prev_close >= level and curr_vol > avg_vol * 1.1:
                        target = float(level) - (float(highs[recent_troughs[0]:].max()) - float(level))
                        results.append(ChartPattern(
                            name='Support Breakdown',
                            direction='BEARISH',
                            pattern_type='breakout',
                            reliability='HIGH',
                            reliability_score=0.80,
                            start_index=int(recent_troughs[0]),
                            end_index=n - 1,
                            key_levels={
                                'level': round(float(level), 2),
                                'touches': int(touches),
                                'target': round(target, 2),
                            },
                            description=f"Support breakdown at {level:.0f} ({touches} touches), vol {curr_vol/avg_vol:.1f}x avg",
                            volume_confirmed=True,
                        ))
                        break

        return results if results else None

    # ═══════════════════════════════════════════════════════════════
    # VWAP REACTION
    # ═══════════════════════════════════════════════════════════════

    def _detect_vwap_reaction(self, highs, lows, closes, volumes, peaks, troughs, window) -> Optional[ChartPattern]:
        """
        VWAP bounce/rejection: Price touches VWAP and reverses.
        Requires VWAP column in the DataFrame.
        """
        vwap_col = None
        for col in ['vwap', 'VWAP']:
            if col in window.columns:
                vwap_col = col
                break
        
        if vwap_col is None:
            return None

        vwap = window[vwap_col].values
        n = len(closes)
        
        if n < 10:
            return None

        current = float(closes[-1])
        prev = float(closes[-2])
        vwap_now = float(vwap[-1])
        
        # Price distance from VWAP (in %)
        distance_pct = abs(current - vwap_now) / vwap_now * 100

        # Check last 3 candles for VWAP touch and bounce
        touched_vwap = False
        for i in range(-3, 0):
            candle_low = float(lows[i])
            candle_high = float(highs[i])
            candle_vwap = float(vwap[i])
            if candle_low <= candle_vwap <= candle_high:
                touched_vwap = True
                break

        if touched_vwap and distance_pct < 0.15:
            if current > vwap_now and prev <= vwap_now:
                # VWAP bounce (bullish)
                return ChartPattern(
                    name='VWAP Bounce',
                    direction='BULLISH',
                    pattern_type='reversal',
                    reliability='MEDIUM',
                    reliability_score=0.60,
                    start_index=n - 3,
                    end_index=n - 1,
                    key_levels={
                        'vwap': round(vwap_now, 2),
                        'bounce_price': round(current, 2),
                    },
                    description=f"Bullish VWAP bounce at {vwap_now:.0f}",
                    volume_confirmed=float(volumes[-1]) > float(volumes[-5:].mean()),
                )
            elif current < vwap_now and prev >= vwap_now:
                # VWAP rejection (bearish)
                return ChartPattern(
                    name='VWAP Rejection',
                    direction='BEARISH',
                    pattern_type='reversal',
                    reliability='MEDIUM',
                    reliability_score=0.60,
                    start_index=n - 3,
                    end_index=n - 1,
                    key_levels={
                        'vwap': round(vwap_now, 2),
                        'rejection_price': round(current, 2),
                    },
                    description=f"Bearish VWAP rejection at {vwap_now:.0f}",
                    volume_confirmed=float(volumes[-1]) > float(volumes[-5:].mean()),
                )

        return None

    @staticmethod
    def _pattern_to_dict(p: ChartPattern) -> Dict:
        return {
            'name': p.name,
            'direction': p.direction,
            'pattern_type': p.pattern_type,
            'reliability': p.reliability,
            'reliability_score': p.reliability_score,
            'start_index': p.start_index,
            'end_index': p.end_index,
            'key_levels': p.key_levels,
            'description': p.description,
            'volume_confirmed': p.volume_confirmed,
        }
