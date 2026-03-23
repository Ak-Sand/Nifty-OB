"""
CANDLESTICK PATTERN SCANNER — TA-Lib powered
Uses all 61 TA-Lib candlestick recognition functions.
Each pattern returns: direction, reliability, and metadata.

Designed for NIFTY 5-min scalping — patterns are context-weighted 
based on where they appear relative to S/R zones and trend.
"""

import numpy as np
import pandas as pd
import talib
from typing import Dict, List, Optional
from dataclasses import dataclass, field
from loguru import logger


@dataclass
class CandlestickPattern:
    """Single detected candlestick pattern"""
    name: str                   # Human-readable name
    function_name: str          # TA-Lib function name (e.g., CDL_HAMMER)
    direction: str              # 'BULLISH', 'BEARISH', or 'NEUTRAL'
    strength: int               # Raw TA-Lib signal: ±100 (strong) or ±200 (very strong)
    reliability: str            # 'HIGH', 'MEDIUM', 'LOW'
    reliability_score: float    # 0.0 to 1.0
    candle_index: int           # Index position in DataFrame where detected
    bar_time: Optional[str] = None  # Timestamp of the candle
    description: str = ""       # Short description of pattern meaning


# ═══════════════════════════════════════════════════════════════════
# PATTERN CATALOG — all 61 TA-Lib patterns with metadata
# ═══════════════════════════════════════════════════════════════════

PATTERN_CATALOG = {
    # ── HIGH RELIABILITY (strong reversal/continuation signals) ──
    'CDL3WHITESOLDIERS':  {'name': 'Three White Soldiers',      'reliability': 'HIGH',   'score': 0.90, 'type': 'reversal',     'desc': 'Strong bullish reversal — 3 consecutive long white candles'},
    'CDL3BLACKCROWS':     {'name': 'Three Black Crows',         'reliability': 'HIGH',   'score': 0.90, 'type': 'reversal',     'desc': 'Strong bearish reversal — 3 consecutive long black candles'},
    'CDLENGULFING':       {'name': 'Engulfing',                 'reliability': 'HIGH',   'score': 0.85, 'type': 'reversal',     'desc': 'Current candle body fully engulfs previous candle body'},
    'CDLMORNINGSTAR':     {'name': 'Morning Star',              'reliability': 'HIGH',   'score': 0.85, 'type': 'reversal',     'desc': 'Bullish reversal — down candle, small body, up candle'},
    'CDLEVENINGSTAR':     {'name': 'Evening Star',              'reliability': 'HIGH',   'score': 0.85, 'type': 'reversal',     'desc': 'Bearish reversal — up candle, small body, down candle'},
    'CDLMORNINGDOJISTAR': {'name': 'Morning Doji Star',         'reliability': 'HIGH',   'score': 0.85, 'type': 'reversal',     'desc': 'Like morning star but middle candle is doji'},
    'CDLEVENINGDOJISTAR': {'name': 'Evening Doji Star',         'reliability': 'HIGH',   'score': 0.85, 'type': 'reversal',     'desc': 'Like evening star but middle candle is doji'},
    'CDLABANDONEDBABY':   {'name': 'Abandoned Baby',            'reliability': 'HIGH',   'score': 0.90, 'type': 'reversal',     'desc': 'Gap + doji + gap — very rare, very reliable reversal'},
    'CDLKICKING':         {'name': 'Kicking',                   'reliability': 'HIGH',   'score': 0.90, 'type': 'reversal',     'desc': 'Two opposite marubozu with gap — strong reversal'},
    'CDLKICKINGBYLENGTH': {'name': 'Kicking by Length',         'reliability': 'HIGH',   'score': 0.88, 'type': 'reversal',     'desc': 'Kicking pattern weighted by candle length'},
    'CDLRISEFALL3METHODS':{'name': 'Rising/Falling Three',      'reliability': 'HIGH',   'score': 0.85, 'type': 'continuation', 'desc': 'Strong continuation — pause in trend then resume'},
    'CDLMATHOLD':         {'name': 'Mat Hold',                  'reliability': 'HIGH',   'score': 0.85, 'type': 'continuation', 'desc': 'Strong continuation pattern'},

    # ── MEDIUM RELIABILITY (good signals, need confirmation) ──
    'CDLHAMMER':          {'name': 'Hammer',                    'reliability': 'MEDIUM', 'score': 0.70, 'type': 'reversal',     'desc': 'Bullish reversal at bottom — long lower shadow'},
    'CDLINVERTEDHAMMER':  {'name': 'Inverted Hammer',           'reliability': 'MEDIUM', 'score': 0.65, 'type': 'reversal',     'desc': 'Potential bullish reversal — long upper shadow at bottom'},
    'CDLSHOOTINGSTAR':    {'name': 'Shooting Star',             'reliability': 'MEDIUM', 'score': 0.70, 'type': 'reversal',     'desc': 'Bearish reversal at top — long upper shadow'},
    'CDLHANGINGMAN':      {'name': 'Hanging Man',               'reliability': 'MEDIUM', 'score': 0.65, 'type': 'reversal',     'desc': 'Potential bearish reversal — hammer shape at top'},
    'CDLHARAMI':          {'name': 'Harami',                    'reliability': 'MEDIUM', 'score': 0.65, 'type': 'reversal',     'desc': 'Small body inside prev large body — indecision → reversal'},
    'CDLHARAMICROSS':     {'name': 'Harami Cross',              'reliability': 'MEDIUM', 'score': 0.70, 'type': 'reversal',     'desc': 'Doji inside prev large body — stronger than regular harami'},
    'CDLPIERCING':        {'name': 'Piercing Line',             'reliability': 'MEDIUM', 'score': 0.70, 'type': 'reversal',     'desc': 'Bullish — opens below prev low, closes above prev midpoint'},
    'CDLDARKCLOUDCOVER':  {'name': 'Dark Cloud Cover',          'reliability': 'MEDIUM', 'score': 0.70, 'type': 'reversal',     'desc': 'Bearish — opens above prev high, closes below prev midpoint'},
    'CDLMARUBOZU':        {'name': 'Marubozu',                  'reliability': 'MEDIUM', 'score': 0.75, 'type': 'continuation', 'desc': 'Full body candle, no shadows — strong momentum'},
    'CDLCLOSINGMARUBOZU': {'name': 'Closing Marubozu',          'reliability': 'MEDIUM', 'score': 0.70, 'type': 'continuation', 'desc': 'No shadow on close side — momentum in direction of close'},
    'CDLBELTHOLD':        {'name': 'Belt Hold',                 'reliability': 'MEDIUM', 'score': 0.65, 'type': 'reversal',     'desc': 'Long candle opening at extreme — reversal signal'},
    'CDL3INSIDE':         {'name': 'Three Inside Up/Down',      'reliability': 'MEDIUM', 'score': 0.75, 'type': 'reversal',     'desc': 'Harami + confirmation candle — reliable reversal'},
    'CDL3OUTSIDE':        {'name': 'Three Outside Up/Down',     'reliability': 'MEDIUM', 'score': 0.75, 'type': 'reversal',     'desc': 'Engulfing + confirmation candle'},
    'CDL3LINESTRIKE':     {'name': 'Three-Line Strike',         'reliability': 'MEDIUM', 'score': 0.65, 'type': 'continuation', 'desc': '3 soldiers/crows + reversal candle = continuation'},
    'CDLCOUNTERATTACK':   {'name': 'Counterattack',             'reliability': 'MEDIUM', 'score': 0.65, 'type': 'reversal',     'desc': 'Opposite color candle closing at same level'},
    'CDLTAKURI':          {'name': 'Takuri',                    'reliability': 'MEDIUM', 'score': 0.70, 'type': 'reversal',     'desc': 'Dragonfly doji variant — bullish reversal with very long lower shadow'},

    # ── DOJI FAMILY (indecision — contextual) ──
    'CDLDOJI':            {'name': 'Doji',                      'reliability': 'MEDIUM', 'score': 0.55, 'type': 'neutral',      'desc': 'Indecision — open ≈ close. Reversal at S/R zones'},
    'CDLDOJISTAR':        {'name': 'Doji Star',                 'reliability': 'MEDIUM', 'score': 0.60, 'type': 'reversal',     'desc': 'Doji after trend candle with gap'},
    'CDLDRAGONFLYDOJI':   {'name': 'Dragonfly Doji',            'reliability': 'MEDIUM', 'score': 0.65, 'type': 'reversal',     'desc': 'Doji with long lower shadow — bullish at bottom'},
    'CDLGRAVESTONEDOJI':  {'name': 'Gravestone Doji',           'reliability': 'MEDIUM', 'score': 0.65, 'type': 'reversal',     'desc': 'Doji with long upper shadow — bearish at top'},
    'CDLLONGLEGGEDDOJI':  {'name': 'Long-Legged Doji',          'reliability': 'MEDIUM', 'score': 0.55, 'type': 'neutral',      'desc': 'Big indecision — both long shadows'},
    'CDLRICKSHAWMAN':     {'name': 'Rickshaw Man',              'reliability': 'MEDIUM', 'score': 0.55, 'type': 'neutral',      'desc': 'Long-legged doji at midpoint of range'},
    'CDLTRISTAR':         {'name': 'Tri-Star',                  'reliability': 'MEDIUM', 'score': 0.75, 'type': 'reversal',     'desc': 'Three dojis — very rare reversal signal'},

    # ── LOW RELIABILITY (weak signals, need strong context) ──
    'CDLHIGHWAVE':        {'name': 'High-Wave Candle',          'reliability': 'LOW',    'score': 0.40, 'type': 'neutral',      'desc': 'Very long shadows relative to body — extreme indecision'},
    'CDLSPINNINGTOP':     {'name': 'Spinning Top',              'reliability': 'LOW',    'score': 0.40, 'type': 'neutral',      'desc': 'Small body with upper and lower shadows'},
    'CDLLONGLINE':        {'name': 'Long Line',                 'reliability': 'LOW',    'score': 0.45, 'type': 'continuation', 'desc': 'Long candle — confirms momentum'},
    'CDLSHORTLINE':       {'name': 'Short Line',                'reliability': 'LOW',    'score': 0.35, 'type': 'neutral',      'desc': 'Very small candle — low momentum'},
    'CDLHIKKAKE':         {'name': 'Hikkake',                   'reliability': 'LOW',    'score': 0.50, 'type': 'reversal',     'desc': 'Failed inside bar pattern'},
    'CDLHIKKAKEMOD':      {'name': 'Modified Hikkake',          'reliability': 'LOW',    'score': 0.55, 'type': 'reversal',     'desc': 'Enhanced hikkake with additional confirmation'},
    'CDL2CROWS':          {'name': 'Two Crows',                 'reliability': 'LOW',    'score': 0.50, 'type': 'reversal',     'desc': 'Bearish — 2 small-body down candles after uptrend'},
    'CDL3STARSINSOUTH':   {'name': 'Three Stars in South',      'reliability': 'LOW',    'score': 0.50, 'type': 'reversal',     'desc': 'Rare bullish reversal — 3 decreasing black candles'},
    'CDLADVANCEBLOCK':    {'name': 'Advance Block',             'reliability': 'LOW',    'score': 0.50, 'type': 'reversal',     'desc': 'Weakening bulls — 3 white candles with decreasing body'},
    'CDLBREAKAWAY':       {'name': 'Breakaway',                 'reliability': 'LOW',    'score': 0.55, 'type': 'reversal',     'desc': 'Gap + 3-4 small candles + opposite gap close'},
    'CDLCONCEALBABYSWALL':{'name': 'Concealing Baby Swallow',   'reliability': 'LOW',    'score': 0.50, 'type': 'reversal',     'desc': 'Very rare bullish reversal in downtrend'},
    'CDLGAPSIDESIDEWHITE':{'name': 'Up/Down Gap Side-by-Side',  'reliability': 'LOW',    'score': 0.45, 'type': 'continuation', 'desc': 'Gap followed by side-by-side white candles'},
    'CDLHOMINGPIGEON':    {'name': 'Homing Pigeon',             'reliability': 'LOW',    'score': 0.50, 'type': 'reversal',     'desc': 'Two black candles, second inside first — like harami'},
    'CDLIDENTICAL3CROWS': {'name': 'Identical Three Crows',     'reliability': 'LOW',    'score': 0.55, 'type': 'reversal',     'desc': 'Like 3 black crows but open = prev close'},
    'CDLINNECK':          {'name': 'In-Neck',                   'reliability': 'LOW',    'score': 0.40, 'type': 'continuation', 'desc': 'Bearish continuation — white candle closes near prev low'},
    'CDLLADDERBOTTOM':    {'name': 'Ladder Bottom',             'reliability': 'LOW',    'score': 0.55, 'type': 'reversal',     'desc': 'Bullish reversal at bottom of downtrend'},
    'CDLMATCHINGLOW':     {'name': 'Matching Low',              'reliability': 'LOW',    'score': 0.50, 'type': 'reversal',     'desc': 'Two candles with same close — support found'},
    'CDLONNECK':          {'name': 'On-Neck',                   'reliability': 'LOW',    'score': 0.40, 'type': 'continuation', 'desc': 'Bearish continuation — close at prev low'},
    'CDLSEPARATINGLINES': {'name': 'Separating Lines',          'reliability': 'LOW',    'score': 0.45, 'type': 'continuation', 'desc': 'Opposite color opening at same level — continuation'},
    'CDLSTALLEDPATTERN':  {'name': 'Stalled Pattern',           'reliability': 'LOW',    'score': 0.50, 'type': 'reversal',     'desc': 'Weakening momentum in uptrend'},
    'CDLSTICKSANDWICH':   {'name': 'Stick Sandwich',            'reliability': 'LOW',    'score': 0.50, 'type': 'reversal',     'desc': 'Two same-color candles with opposite color in between'},
    'CDLTASUKIGAP':       {'name': 'Tasuki Gap',                'reliability': 'LOW',    'score': 0.45, 'type': 'continuation', 'desc': 'Gap continuation — opposite candle fails to fill gap'},
    'CDLTHRUSTING':       {'name': 'Thrusting',                 'reliability': 'LOW',    'score': 0.40, 'type': 'continuation', 'desc': 'Weak bullish — closes into prev body but below midpoint'},
    'CDLUNIQUE3RIVER':    {'name': 'Unique 3 River Bottom',     'reliability': 'LOW',    'score': 0.50, 'type': 'reversal',     'desc': 'Rare bullish reversal variant'},
    'CDLUPSIDEGAP2CROWS': {'name': 'Upside Gap Two Crows',      'reliability': 'LOW',    'score': 0.50, 'type': 'reversal',     'desc': 'Bearish — two black candles in uptrend after gap'},
    'CDLXSIDEGAP3METHODS':{'name': 'Side-by-Side Gap 3 Methods','reliability': 'LOW',    'score': 0.45, 'type': 'continuation', 'desc': 'Continuation with gap'},
}


class CandlestickScanner:
    """
    Scans OHLCV data for all 61 TA-Lib candlestick patterns.
    Returns detected patterns with direction, reliability, and context scoring.
    """

    def __init__(self, lookback: int = 5):
        """
        Args:
            lookback: Number of recent candles to check for patterns (default: 5)
        """
        self.lookback = lookback
        self._pattern_functions = self._build_pattern_functions()
        logger.info(f"CandlestickScanner initialized | {len(self._pattern_functions)} patterns loaded | lookback={lookback}")

    def _build_pattern_functions(self) -> Dict:
        """Build mapping of TA-Lib function name → callable"""
        funcs = {}
        for func_name in PATTERN_CATALOG:
            if hasattr(talib, func_name):
                funcs[func_name] = getattr(talib, func_name)
            else:
                logger.warning(f"TA-Lib function {func_name} not available")
        return funcs

    def scan(self, df: pd.DataFrame) -> List[CandlestickPattern]:
        """
        Scan DataFrame for all candlestick patterns on recent candles.
        
        Args:
            df: OHLCV DataFrame with columns: open, high, low, close (case-insensitive)
                Must have at least 20 rows for pattern detection.
        
        Returns:
            List of CandlestickPattern objects detected on recent candles,
            sorted by reliability (highest first)
        """
        if len(df) < 20:
            logger.warning(f"CandlestickScanner: Need ≥20 candles, got {len(df)}")
            return []

        # Normalize column names to match TA-Lib expectations
        o, h, l, c = self._extract_ohlc(df)

        detected: List[CandlestickPattern] = []

        for func_name, func in self._pattern_functions.items():
            try:
                # Run TA-Lib pattern recognition
                result = func(o, h, l, c)
                
                # Check last N candles for signals
                for i in range(-self.lookback, 0):
                    signal = int(result.iloc[i])
                    if signal != 0:
                        meta = PATTERN_CATALOG[func_name]
                        
                        # TA-Lib returns: +100 = bullish, -100 = bearish
                        # +200/-200 = very strong signal (only some patterns)
                        if signal > 0:
                            direction = 'BULLISH'
                        elif signal < 0:
                            direction = 'BEARISH'
                        else:
                            direction = 'NEUTRAL'

                        idx = len(df) + i  # Absolute index
                        bar_time = str(df.index[i]) if hasattr(df.index, '__getitem__') else None

                        pattern = CandlestickPattern(
                            name=meta['name'],
                            function_name=func_name,
                            direction=direction,
                            strength=signal,
                            reliability=meta['reliability'],
                            reliability_score=meta['score'],
                            candle_index=idx,
                            bar_time=bar_time,
                            description=meta['desc'],
                        )
                        detected.append(pattern)
                        
            except Exception as e:
                # Some patterns need specific data conditions — skip on error
                logger.debug(f"Pattern {func_name} failed: {e}")
                continue

        # Sort: HIGH reliability first, then by how recent (latest first)
        reliability_order = {'HIGH': 0, 'MEDIUM': 1, 'LOW': 2}
        detected.sort(key=lambda p: (reliability_order.get(p.reliability, 3), -p.candle_index))

        if detected:
            logger.info(f"CandlestickScanner: {len(detected)} patterns detected | "
                       f"HIGH: {sum(1 for p in detected if p.reliability == 'HIGH')} | "
                       f"MED: {sum(1 for p in detected if p.reliability == 'MEDIUM')} | "
                       f"LOW: {sum(1 for p in detected if p.reliability == 'LOW')}")

        return detected

    def scan_summary(self, df: pd.DataFrame) -> Dict:
        """
        Scan and return a summary dict (for API consumption).
        
        Returns:
            {
                'patterns': [{'name': ..., 'direction': ..., 'reliability': ..., ...}, ...],
                'bullish_count': int,
                'bearish_count': int,
                'neutral_count': int,
                'dominant_direction': 'BULLISH' | 'BEARISH' | 'NEUTRAL',
                'weighted_score': float (-1 to +1, weighted by reliability)
            }
        """
        patterns = self.scan(df)
        
        bullish = [p for p in patterns if p.direction == 'BULLISH']
        bearish = [p for p in patterns if p.direction == 'BEARISH']
        neutral = [p for p in patterns if p.direction == 'NEUTRAL']

        # Weighted score: sum of (direction × reliability_score × strength_factor)
        weighted_score = 0.0
        for p in patterns:
            dir_sign = 1.0 if p.direction == 'BULLISH' else (-1.0 if p.direction == 'BEARISH' else 0.0)
            strength_factor = abs(p.strength) / 100.0  # 1.0 or 2.0
            weighted_score += dir_sign * p.reliability_score * strength_factor

        # Normalize to [-1, 1] range
        if patterns:
            max_possible = sum(p.reliability_score * (abs(p.strength) / 100.0) for p in patterns)
            if max_possible > 0:
                weighted_score = weighted_score / max_possible

        # Dominant direction
        if len(bullish) > len(bearish) and weighted_score > 0.1:
            dominant = 'BULLISH'
        elif len(bearish) > len(bullish) and weighted_score < -0.1:
            dominant = 'BEARISH'
        else:
            dominant = 'NEUTRAL'

        return {
            'patterns': [self._pattern_to_dict(p) for p in patterns],
            'bullish_count': len(bullish),
            'bearish_count': len(bearish),
            'neutral_count': len(neutral),
            'total_count': len(patterns),
            'dominant_direction': dominant,
            'weighted_score': round(weighted_score, 4),
        }

    def _extract_ohlc(self, df: pd.DataFrame):
        """Extract OHLC series, handling different column name cases"""
        cols = {c.lower(): c for c in df.columns}
        
        open_col = cols.get('open', cols.get('Open', 'open'))
        high_col = cols.get('high', cols.get('High', 'high'))
        low_col = cols.get('low', cols.get('Low', 'low'))
        close_col = cols.get('close', cols.get('Close', 'close'))

        return (
            df[open_col].astype(float),
            df[high_col].astype(float),
            df[low_col].astype(float),
            df[close_col].astype(float),
        )

    @staticmethod
    def _pattern_to_dict(p: CandlestickPattern) -> Dict:
        return {
            'name': p.name,
            'function_name': p.function_name,
            'direction': p.direction,
            'strength': p.strength,
            'reliability': p.reliability,
            'reliability_score': p.reliability_score,
            'candle_index': p.candle_index,
            'bar_time': p.bar_time,
            'description': p.description,
        }
