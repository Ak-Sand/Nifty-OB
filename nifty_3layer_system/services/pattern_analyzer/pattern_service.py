"""
PATTERN SERVICE — Main orchestrator for the Pattern Analyser microservice.

Single entry point that:
1. Runs CandlestickScanner (TA-Lib 61 patterns)
2. Runs ChartPatternDetector (geometric patterns)
3. Combines via PatternScorer
4. Generates chart annotations
5. Returns everything as a unified result dict

This is what gets called from the trading pipeline and API endpoints.
"""

import pandas as pd
import numpy as np
from typing import Dict, Optional
from loguru import logger
from datetime import datetime

from .candlestick_patterns import CandlestickScanner
from .chart_patterns import ChartPatternDetector
from .pattern_scorer import PatternScorer


class PatternService:
    """
    Unified pattern analysis service — entry point for all pattern detection.
    
    Usage:
        service = PatternService()
        result = service.analyze(df)
        boost = result['pattern_boost']  # ±12 for LivePredictor
    """

    def __init__(self,
                 candlestick_lookback: int = 5,
                 peak_order: int = 5,
                 tolerance_pct: float = 0.15,
                 min_pattern_candles: int = 10,
                 max_pattern_candles: int = 100,
                 max_boost: float = 12.0):
        """
        Initialize all sub-components.
        
        Args:
            candlestick_lookback: How many recent candles to check for candlestick patterns
            peak_order: scipy peak detection order
            tolerance_pct: Price tolerance for level matching (%)
            min_pattern_candles: Minimum chart pattern width
            max_pattern_candles: Maximum lookback for chart patterns
            max_boost: Maximum confidence boost/penalty (±)
        """
        self.candlestick_scanner = CandlestickScanner(lookback=candlestick_lookback)
        self.chart_detector = ChartPatternDetector(
            peak_order=peak_order,
            tolerance_pct=tolerance_pct,
            min_pattern_candles=min_pattern_candles,
            max_pattern_candles=max_pattern_candles,
        )
        self.scorer = PatternScorer(max_boost=max_boost)
        
        self._last_result = None
        self._last_timestamp = None
        
        logger.info(f"✓ PatternService initialized | max_boost=±{max_boost}")

    def analyze(self, 
                df: pd.DataFrame,
                context: Optional[Dict] = None) -> Dict:
        """
        Run full pattern analysis on OHLCV DataFrame.
        
        Args:
            df: OHLCV DataFrame (needs ≥20 rows for candlestick, ≥30 for chart patterns)
            context: Optional market context for scoring:
                {
                    'trend_direction': 'BUY' | 'SELL' | 'NEUTRAL',
                    'current_price': float,
                    'nearest_support': float,
                    'nearest_resistance': float,
                    'atr': float,
                }
        
        Returns:
            {
                # ── Scoring ──
                'pattern_boost': float,          # ±12 — plug directly into LivePredictor
                'pattern_score': float,           # -100 to +100
                'pattern_direction': str,         # 'BULLISH' | 'BEARISH' | 'NEUTRAL'
                'confidence_level': str,          # 'HIGH' | 'MEDIUM' | 'LOW' | 'NONE'
                
                # ── Candlestick patterns ──
                'candlestick': {
                    'patterns': [...],
                    'bullish_count': int,
                    'bearish_count': int,
                    'weighted_score': float,
                    'dominant_direction': str,
                },
                
                # ── Chart patterns ──
                'chart_patterns': {
                    'patterns': [...],
                    'bullish_count': int,
                    'bearish_count': int,
                    'weighted_score': float,
                    'dominant_direction': str,
                },
                
                # ── Combined ──
                'total_patterns': int,
                'high_reliability_count': int,
                'summary': str,
                'top_patterns': list,
                'actionable_patterns': list,
                
                # ── Chart annotations ──
                'annotations': list,  # For drawing on the chart
                
                # ── Meta ──
                'analyzed_at': str,
                'candles_analyzed': int,
            }
        """
        if len(df) < 20:
            logger.warning(f"PatternService: Insufficient data ({len(df)} candles)")
            return self._empty_result()

        try:
            # ── Step 1: Candlestick pattern scan ──
            cdl_summary = self.candlestick_scanner.scan_summary(df)

            # ── Step 2: Chart pattern detection ──
            chart_summary = self.chart_detector.detect_summary(df)

            # ── Step 3: Combined scoring ──
            score_result = self.scorer.score(cdl_summary, chart_summary, context)

            # ── Step 4: Build annotations for chart overlay ──
            annotations = self._build_annotations(cdl_summary, chart_summary, df)

            # ── Assemble final result ──
            result = {
                # Scoring
                'pattern_boost': score_result['pattern_boost'],
                'pattern_score': score_result['pattern_score'],
                'pattern_direction': score_result['pattern_direction'],
                'confidence_level': score_result['confidence_level'],
                
                # Candlestick
                'candlestick': cdl_summary,
                
                # Chart patterns
                'chart_patterns': chart_summary,
                
                # Combined
                'total_patterns': score_result['total_patterns'],
                'high_reliability_count': score_result['high_reliability_count'],
                'summary': score_result['summary'],
                'top_patterns': score_result['top_patterns'],
                'actionable_patterns': score_result['actionable_patterns'],
                'candlestick_score': score_result['candlestick_score'],
                'chart_pattern_score': score_result['chart_pattern_score'],
                'context_multiplier': score_result['context_multiplier'],
                
                # Annotations
                'annotations': annotations,
                
                # Meta
                'analyzed_at': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                'candles_analyzed': len(df),
            }

            self._last_result = result
            self._last_timestamp = datetime.now()

            logger.info(
                f"Pattern Analysis: {score_result['pattern_direction']} | "
                f"Score: {score_result['pattern_score']:+.1f} | "
                f"Boost: {score_result['pattern_boost']:+.1f} | "
                f"Patterns: {score_result['total_patterns']} "
                f"({score_result['high_reliability_count']} HIGH) | "
                f"{score_result['summary']}"
            )

            return result

        except Exception as e:
            logger.error(f"PatternService.analyze() error: {e}")
            return self._empty_result()

    def get_boost(self, 
                  df: pd.DataFrame,
                  context: Optional[Dict] = None) -> float:
        """
        Convenience method — returns just the pattern_boost value.
        For direct use in LivePredictor confidence formula.
        
        Returns:
            float: ±12 boost value
        """
        result = self.analyze(df, context)
        return result['pattern_boost']

    def get_last_result(self) -> Optional[Dict]:
        """Return last analysis result (cached)"""
        return self._last_result

    def _build_annotations(self, cdl_summary: Dict, chart_summary: Dict, df: pd.DataFrame) -> list:
        """
        Build chart annotation markers for the frontend.
        
        ONLY chart patterns (structural: triangles, H&S, flags, etc.) are shown
        as chart markers. Candlestick patterns are too numerous and clutter the
        chart — they are displayed in the Patterns sidebar tab instead.
        
        Each annotation:
        {
            'time': unix_timestamp,
            'position': 'aboveBar' | 'belowBar',
            'color': '#hex',
            'shape': 'arrowUp' | 'arrowDown' | 'circle',
            'text': 'Short Label',
            'size': 1 | 2,
        }
        
        Compatible with LightweightCharts markers API.
        """
        annotations = []

        # Short abbreviations for chart pattern names (keep labels clean)
        _abbrev = {
            'Double Top': 'DblTop',
            'Double Bottom': 'DblBot',
            'Head & Shoulders': 'H&S',
            'Inv Head & Shoulders': 'iH&S',
            'Ascending Triangle': 'AscTri',
            'Descending Triangle': 'DescTri',
            'Symmetric Triangle': 'SymTri',
            'Bull Flag': 'BullFlag',
            'Bear Flag': 'BearFlag',
            'Channel Breakout Up': 'ChBrkUp',
            'Channel Breakout Down': 'ChBrkDn',
            'Support Breakout': 'SupBrk',
            'Resistance Breakout': 'ResBrk',
            'VWAP Bounce': 'VWAPBnc',
            'VWAP Rejection': 'VWAPRej',
        }

        # Only chart pattern markers (structural patterns — max ~5)
        for p in chart_summary.get('patterns', []):
            end_idx = p.get('end_index', -1)
            if end_idx < 0 or end_idx >= len(df):
                continue

            try:
                time_val = int(df.index[end_idx].timestamp()) if hasattr(df.index[end_idx], 'timestamp') else 0
            except:
                continue

            is_bullish = p['direction'] == 'BULLISH'
            label = _abbrev.get(p['name'], p['name'][:8])

            annotations.append({
                'time': time_val,
                'position': 'belowBar' if is_bullish else 'aboveBar',
                'color': '#00e676' if is_bullish else '#ff1744',
                'shape': 'arrowUp' if is_bullish else 'arrowDown',
                'text': label,
                'size': 2,
            })

        # Deduplicate markers at the same time (keep only the best one per bar)
        seen_times = {}
        for a in annotations:
            t = a['time']
            if t not in seen_times:
                seen_times[t] = a
            else:
                # Keep the one with larger size, or first seen
                if a['size'] > seen_times[t]['size']:
                    seen_times[t] = a
        annotations = sorted(seen_times.values(), key=lambda a: a['time'])

        return annotations

    def _empty_result(self) -> Dict:
        """Return empty/neutral result when analysis can't be performed"""
        return {
            'pattern_boost': 0.0,
            'pattern_score': 0.0,
            'pattern_direction': 'NEUTRAL',
            'confidence_level': 'NONE',
            'candlestick': {
                'patterns': [], 'bullish_count': 0, 'bearish_count': 0,
                'neutral_count': 0, 'total_count': 0, 'dominant_direction': 'NEUTRAL',
                'weighted_score': 0.0,
            },
            'chart_patterns': {
                'patterns': [], 'bullish_count': 0, 'bearish_count': 0,
                'total_count': 0, 'dominant_direction': 'NEUTRAL',
                'weighted_score': 0.0,
            },
            'total_patterns': 0,
            'high_reliability_count': 0,
            'summary': 'Insufficient data for pattern analysis',
            'top_patterns': [],
            'actionable_patterns': [],
            'candlestick_score': 0.0,
            'chart_pattern_score': 0.0,
            'context_multiplier': 1.0,
            'annotations': [],
            'analyzed_at': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            'candles_analyzed': 0,
        }
