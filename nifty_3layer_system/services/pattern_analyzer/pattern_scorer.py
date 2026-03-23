"""
PATTERN SCORER — Combines candlestick + chart patterns into a single directional score.

Takes outputs from CandlestickScanner and ChartPatternDetector,
applies context weighting (S/R zone, trend alignment, volume),
and produces a final pattern_score from -100 to +100.

This score is used as pattern_boost in LivePredictor's confidence formula.
"""

import numpy as np
import pandas as pd
from typing import Dict, List, Optional
from loguru import logger


class PatternScorer:
    """
    Aggregates and scores all detected patterns into a single directional signal.
    
    Weighting hierarchy:
    1. Chart patterns (more weight — multi-candle, structural)
    2. Candlestick patterns (less weight — 1-3 candle, tactical)
    3. Context multipliers (at S/R zone, with trend, with volume)
    """

    def __init__(self,
                 candlestick_weight: float = 0.4,
                 chart_pattern_weight: float = 0.6,
                 sr_context_boost: float = 1.5,
                 trend_alignment_boost: float = 1.3,
                 volume_confirmation_boost: float = 1.2,
                 max_boost: float = 12.0):
        """
        Args:
            candlestick_weight: Weight for candlestick pattern score (0-1)
            chart_pattern_weight: Weight for chart pattern score (0-1)
            sr_context_boost: Multiplier when pattern at S/R zone
            trend_alignment_boost: Multiplier when pattern aligns with EMA trend
            volume_confirmation_boost: Multiplier when volume confirms
            max_boost: Maximum absolute boost value (caps at ±max_boost)
        """
        self.cdl_weight = candlestick_weight
        self.chart_weight = chart_pattern_weight
        self.sr_boost = sr_context_boost
        self.trend_boost = trend_alignment_boost
        self.vol_boost = volume_confirmation_boost
        self.max_boost = max_boost

    def score(self,
              candlestick_summary: Dict,
              chart_pattern_summary: Dict,
              context: Optional[Dict] = None) -> Dict:
        """
        Calculate combined pattern score.
        
        Args:
            candlestick_summary: Output from CandlestickScanner.scan_summary()
            chart_pattern_summary: Output from ChartPatternDetector.detect_summary()
            context: Optional market context for weighting:
                {
                    'trend_direction': 'BUY' | 'SELL' | 'NEUTRAL',
                    'current_price': float,
                    'nearest_support': float,
                    'nearest_resistance': float,
                    'atr': float,  # for proximity calculation
                }
        
        Returns:
            {
                'pattern_score': float (-100 to +100),
                'pattern_boost': float (-max_boost to +max_boost),
                'pattern_direction': 'BULLISH' | 'BEARISH' | 'NEUTRAL',
                'confidence_level': 'HIGH' | 'MEDIUM' | 'LOW' | 'NONE',
                'candlestick_score': float (-1 to +1),
                'chart_pattern_score': float (-1 to +1),
                'context_multiplier': float,
                'total_patterns': int,
                'high_reliability_count': int,
                'summary': str,  # Human-readable summary
                'top_patterns': list,  # Top 3 most significant patterns
                'actionable_patterns': list,  # Patterns with HIGH reliability
            }
        """
        # Extract weighted scores from each scanner
        cdl_score = candlestick_summary.get('weighted_score', 0.0)  # -1 to +1
        chart_score = chart_pattern_summary.get('weighted_score', 0.0)  # -1 to +1

        # Combine with weights
        raw_score = (cdl_score * self.cdl_weight + chart_score * self.chart_weight)

        # Count total patterns and high-reliability ones
        cdl_patterns = candlestick_summary.get('patterns', [])
        chart_patterns = chart_pattern_summary.get('patterns', [])
        all_patterns = cdl_patterns + chart_patterns
        
        total = len(all_patterns)
        high_rel = sum(1 for p in all_patterns if p.get('reliability') == 'HIGH')
        med_rel = sum(1 for p in all_patterns if p.get('reliability') == 'MEDIUM')

        # ── Context multiplier ──
        context_mult = 1.0
        
        if context:
            # S/R proximity check
            price = context.get('current_price', 0)
            atr = context.get('atr', price * 0.005)  # ~0.5% default
            support = context.get('nearest_support', 0)
            resistance = context.get('nearest_resistance', 0)

            if support > 0 and abs(price - support) < atr * 1.5:
                # Pattern near support — bullish patterns get boosted
                if raw_score > 0:
                    context_mult *= self.sr_boost
                    logger.debug(f"Pattern at support zone → ×{self.sr_boost}")
            
            if resistance > 0 and abs(price - resistance) < atr * 1.5:
                # Pattern near resistance — bearish patterns get boosted
                if raw_score < 0:
                    context_mult *= self.sr_boost
                    logger.debug(f"Pattern at resistance zone → ×{self.sr_boost}")

            # Trend alignment
            trend = context.get('trend_direction', 'NEUTRAL')
            if trend == 'BUY' and raw_score > 0:
                context_mult *= self.trend_boost
            elif trend == 'SELL' and raw_score < 0:
                context_mult *= self.trend_boost
            elif trend == 'BUY' and raw_score < -0.3:
                # Counter-trend pattern — dampen
                context_mult *= 0.7
            elif trend == 'SELL' and raw_score > 0.3:
                context_mult *= 0.7

        # Volume confirmation across patterns
        vol_confirmed_count = sum(1 for p in chart_patterns if p.get('volume_confirmed', False))
        if vol_confirmed_count > 0 and total > 0:
            context_mult *= self.vol_boost

        # Final pattern score: -100 to +100
        pattern_score = raw_score * context_mult * 100
        pattern_score = max(-100, min(100, pattern_score))

        # Pattern boost for LivePredictor: scaled to ±max_boost
        pattern_boost = (pattern_score / 100) * self.max_boost
        pattern_boost = max(-self.max_boost, min(self.max_boost, pattern_boost))

        # Direction
        if pattern_score > 10:
            direction = 'BULLISH'
        elif pattern_score < -10:
            direction = 'BEARISH'
        else:
            direction = 'NEUTRAL'

        # Confidence level
        if high_rel >= 2 or (high_rel >= 1 and abs(pattern_score) > 50):
            confidence_level = 'HIGH'
        elif high_rel >= 1 or med_rel >= 2 or abs(pattern_score) > 30:
            confidence_level = 'MEDIUM'
        elif total > 0:
            confidence_level = 'LOW'
        else:
            confidence_level = 'NONE'

        # Top patterns (sorted by reliability × strength)
        sorted_patterns = sorted(
            all_patterns,
            key=lambda p: p.get('reliability_score', 0) * (1.3 if p.get('volume_confirmed', False) else 1.0),
            reverse=True
        )
        top_3 = sorted_patterns[:3]
        actionable = [p for p in sorted_patterns if p.get('reliability') == 'HIGH']

        # Human-readable summary
        summary = self._build_summary(direction, pattern_score, total, high_rel, top_3)

        return {
            'pattern_score': round(pattern_score, 2),
            'pattern_boost': round(pattern_boost, 2),
            'pattern_direction': direction,
            'confidence_level': confidence_level,
            'candlestick_score': round(cdl_score, 4),
            'chart_pattern_score': round(chart_score, 4),
            'context_multiplier': round(context_mult, 2),
            'total_patterns': total,
            'high_reliability_count': high_rel,
            'summary': summary,
            'top_patterns': top_3,
            'actionable_patterns': actionable,
        }

    def _build_summary(self, direction: str, score: float, total: int, 
                        high_rel: int, top_patterns: list) -> str:
        """Build human-readable summary string"""
        if total == 0:
            return "No patterns detected"

        parts = [f"{direction} bias ({score:+.0f})"]
        parts.append(f"{total} patterns ({high_rel} high-reliability)")
        
        if top_patterns:
            names = [p.get('name', 'Unknown') for p in top_patterns[:2]]
            parts.append("Top: " + ", ".join(names))

        return " | ".join(parts)

    def calculate_boost(self,
                        candlestick_summary: Dict,
                        chart_pattern_summary: Dict,
                        context: Optional[Dict] = None) -> float:
        """
        Convenience method — returns just the boost value for LivePredictor.
        
        Returns:
            float: pattern_boost value (±max_boost), ready to add to confidence.
        """
        result = self.score(candlestick_summary, chart_pattern_summary, context)
        return result['pattern_boost']
