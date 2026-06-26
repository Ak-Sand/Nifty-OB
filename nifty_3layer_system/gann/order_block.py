"""
Gann Order Block Detector
==========================
Detects bullish/bearish order blocks from an OHLCV DataFrame.

DEFINITIONS:
    Bearish OB = Last green (bullish) candle immediately before a bearish impulse
                 where impulse body > ATR_MULTIPLIER × ATR(14)
                 Zone: candle.high → candle.close

    Bullish OB = Last red (bearish) candle immediately before a bullish impulse
                 where impulse body > ATR_MULTIPLIER × ATR(14)
                 Zone: candle.low → candle.close

FRESHNESS:
    OB is "fresh" if spot price has NOT returned into the OB zone since formation.
    OB is "mitigated" if spot entered the zone (partial or full fill).

INPUT:
    df — pandas DataFrame with columns: open, high, low, close, volume
         Index must be DatetimeIndex or have a 'timestamp' column.
"""

import math
from dataclasses import dataclass, field
from typing import List

ATR_PERIOD = 14
ATR_MULTIPLIER = 1.5   # impulse must be > 1.5× ATR to qualify
MAX_OBS = 10           # keep only the last N active OBs


@dataclass
class OrderBlock:
    ob_type: str        # "bullish" | "bearish"
    zone_high: float    # top of OB zone
    zone_low: float     # bottom of OB zone
    formed_at: str      # ISO timestamp of formation candle
    fresh: bool         # True if price hasn't returned to zone
    strength: float     # impulse_body / ATR — higher = stronger OB


def _atr(df, period: int) -> float:
    """Simple ATR from last N candles."""
    if len(df) < period:
        return float(df["high"].max() - df["low"].min())
    recent = df.iloc[-period:]
    trs = []
    for i in range(1, len(recent)):
        prev_close = recent["close"].iloc[i - 1]
        h = recent["high"].iloc[i]
        l = recent["low"].iloc[i]
        trs.append(max(h - l, abs(h - prev_close), abs(l - prev_close)))
    return sum(trs) / len(trs) if trs else (df["high"].max() - df["low"].min())


def detect(df, spot: float = None) -> List[OrderBlock]:
    """
    Detect active order blocks from OHLCV DataFrame.

    Args:
        df:   DataFrame with open/high/low/close/volume columns.
        spot: Current spot price. Used to mark fresh/mitigated. If None, uses last close.

    Returns:
        List of OrderBlock sorted by strength (strongest first), max MAX_OBS entries.
    """
    if df is None or len(df) < ATR_PERIOD + 2:
        return []

    current_spot = spot if spot else float(df["close"].iloc[-1])
    atr = _atr(df, ATR_PERIOD)
    obs: List[OrderBlock] = []

    for i in range(1, len(df) - 1):
        candle = df.iloc[i]
        next_c = df.iloc[i + 1]

        c_body = abs(candle["close"] - candle["open"])
        n_body = abs(next_c["close"] - next_c["open"])

        # Timestamp
        ts = str(candle.name) if hasattr(candle.name, "isoformat") else str(df.index[i])

        # ── Bearish OB ──
        # Current candle is green, next candle is a strong red impulse
        if (candle["close"] > candle["open"]          # green
                and next_c["close"] < next_c["open"]  # next is red
                and n_body > ATR_MULTIPLIER * atr):    # strong impulse

            zone_high = float(candle["high"])
            zone_low = float(candle["close"])
            # Fresh = spot has NOT entered the zone (spot still below zone_high)
            fresh = current_spot < zone_high
            strength = round(n_body / atr, 2) if atr > 0 else 0.0
            obs.append(OrderBlock(
                ob_type="bearish",
                zone_high=zone_high,
                zone_low=zone_low,
                formed_at=ts,
                fresh=fresh,
                strength=strength,
            ))

        # ── Bullish OB ──
        # Current candle is red, next candle is a strong green impulse
        elif (candle["close"] < candle["open"]         # red
                and next_c["close"] > next_c["open"]   # next is green
                and n_body > ATR_MULTIPLIER * atr):     # strong impulse

            zone_high = float(candle["close"])
            zone_low = float(candle["low"])
            # Fresh = spot has NOT entered the zone (spot still above zone_low)
            fresh = current_spot > zone_low
            strength = round(n_body / atr, 2) if atr > 0 else 0.0
            obs.append(OrderBlock(
                ob_type="bullish",
                zone_high=zone_high,
                zone_low=zone_low,
                formed_at=ts,
                fresh=fresh,
                strength=strength,
            ))

    # Keep only fresh OBs, sorted by strength, capped at MAX_OBS
    obs = [o for o in obs if o.fresh]
    obs.sort(key=lambda o: o.strength, reverse=True)
    return obs[:MAX_OBS]


def nearest_ob(spot: float, obs: List[OrderBlock]) -> OrderBlock | None:
    """Return the fresh OB whose zone is nearest to the current spot price."""
    if not obs:
        return None
    return min(obs, key=lambda o: min(abs(spot - o.zone_high), abs(spot - o.zone_low)))


def ob_bias(obs: List[OrderBlock]) -> str:
    """
    Overall OB bias from list of active OBs.
    Returns: "bearish" | "bullish" | "neutral"
    """
    if not obs:
        return "neutral"
    bearish_count = sum(1 for o in obs if o.ob_type == "bearish")
    bullish_count = sum(1 for o in obs if o.ob_type == "bullish")
    if bearish_count > bullish_count:
        return "bearish"
    if bullish_count > bearish_count:
        return "bullish"
    return "neutral"
