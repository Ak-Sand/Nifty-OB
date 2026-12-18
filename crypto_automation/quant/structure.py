"""Swing pivots, BOS / CHoCH, and HTF bias from OHLCV."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Tuple

import numpy as np
import pandas as pd


def candles_to_df(candles: List[dict]) -> pd.DataFrame:
    if not candles:
        return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume"])
    rows = []
    for c in candles:
        rows.append(
            {
                "time": int(c.get("time") or c.get("timestamp") or 0),
                "open": float(c.get("open")),
                "high": float(c.get("high")),
                "low": float(c.get("low")),
                "close": float(c.get("close")),
                "volume": float(c.get("volume") or 0),
            }
        )
    df = pd.DataFrame(rows).sort_values("time").reset_index(drop=True)
    return df


def ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = pd.concat(
        [(high - low), (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return tr.rolling(period).mean()


def adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low = df["high"], df["low"]
    up = high.diff()
    down = -low.diff()
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = atr(df, period)
    plus_di = 100 * pd.Series(plus_dm, index=df.index).rolling(period).mean() / tr
    minus_di = 100 * pd.Series(minus_dm, index=df.index).rolling(period).mean() / tr
    dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan))
    return dx.rolling(period).mean()


def detect_swings(df: pd.DataFrame, lookback: int = 2) -> Dict[str, List[Dict[str, Any]]]:
    if df is None or len(df) < lookback * 2 + 1:
        return {"swing_highs": [], "swing_lows": []}
    highs = df["high"].astype(float).values
    lows = df["low"].astype(float).values
    swing_highs: List[Dict[str, Any]] = []
    swing_lows: List[Dict[str, Any]] = []
    n = len(df)
    for i in range(lookback, n - lookback):
        window_high = highs[i - lookback : i + lookback + 1]
        window_low = lows[i - lookback : i + lookback + 1]
        if highs[i] >= window_high.max():
            swing_highs.append({"index": i, "price": float(highs[i]), "time": int(df["time"].iloc[i])})
        if lows[i] <= window_low.min():
            swing_lows.append({"index": i, "price": float(lows[i]), "time": int(df["time"].iloc[i])})
    return {"swing_highs": swing_highs, "swing_lows": swing_lows}


def detect_mss_events(df: pd.DataFrame, lookback: int = 2) -> Tuple[str, List[Dict[str, Any]]]:
    """Return latest bias and event list. Bias: bull / bear / conflict."""
    if df is None or len(df) < lookback * 2 + 3:
        return "conflict", []
    swings = detect_swings(df, lookback=lookback)
    highs = swings["swing_highs"]
    lows = swings["swing_lows"]
    closes = df["close"].astype(float).values
    events: List[Dict[str, Any]] = []
    bias = "conflict"
    last_high: Optional[Dict[str, Any]] = None
    last_low: Optional[Dict[str, Any]] = None
    hi_ptr = lo_ptr = 0
    for i in range(len(closes)):
        while hi_ptr < len(highs) and int(highs[hi_ptr]["index"]) < i:
            last_high = highs[hi_ptr]
            hi_ptr += 1
        while lo_ptr < len(lows) and int(lows[lo_ptr]["index"]) < i:
            last_low = lows[lo_ptr]
            lo_ptr += 1
        close_px = float(closes[i])
        prev = float(closes[i - 1]) if i else close_px
        if last_high:
            level = float(last_high["price"])
            if prev <= level < close_px:
                evt = "CHOCH_UP" if bias == "bear" else "BOS_UP"
                events.append({"type": evt, "level": level, "index": i})
                bias = "bull"
        if last_low:
            level = float(last_low["price"])
            if prev >= level > close_px:
                evt = "CHOCH_DOWN" if bias == "bull" else "BOS_DOWN"
                events.append({"type": evt, "level": level, "index": i})
                bias = "bear"
    return bias, events


def dealing_range(df: pd.DataFrame, bars: int = 48) -> Tuple[float, float, float]:
    """4h dealing range approx from last N bars of 1h data."""
    window = df.tail(bars)
    hi = float(window["high"].max())
    lo = float(window["low"].min())
    eq = (hi + lo) / 2.0
    return hi, lo, eq


def location_vs_eq(spot: float, eq: float, hi: float, lo: float) -> Literal["premium", "discount", "value"]:
    band = (hi - lo) * 0.15
    if spot > eq + band:
        return "premium"
    if spot < eq - band:
        return "discount"
    return "value"


def realized_vol_close(df: pd.DataFrame, period: int = 14) -> Optional[float]:
    if len(df) < period + 1:
        return None
    rets = np.log(df["close"] / df["close"].shift(1)).dropna().tail(period)
    if rets.empty:
        return None
    return float(rets.std() * np.sqrt(365) * 100)
