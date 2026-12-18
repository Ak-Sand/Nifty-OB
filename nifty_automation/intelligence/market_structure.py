"""Market structure (MSS): swing pivots, BOS, and CHoCH detection."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import pandas as pd


def _col(df: pd.DataFrame, name: str) -> pd.Series:
    for key in (name, name.capitalize(), name.upper()):
        if key in df.columns:
            return df[key]
    raise KeyError(name)


def _time_at(df: pd.DataFrame, idx: int) -> int:
    if isinstance(df.index, pd.DatetimeIndex):
        return int(df.index[idx].timestamp())
    if "time" in df.columns:
        return int(df["time"].iloc[idx])
    return int(idx)


def detect_swings(df: pd.DataFrame, lookback: int = 2) -> Dict[str, List[Dict[str, Any]]]:
    """Return confirmed swing highs and lows."""
    if df is None or len(df) < lookback * 2 + 1:
        return {"swing_highs": [], "swing_lows": []}

    highs = _col(df, "high").astype(float).values
    lows = _col(df, "low").astype(float).values
    n = len(df)
    swing_highs: List[Dict[str, Any]] = []
    swing_lows: List[Dict[str, Any]] = []

    for i in range(lookback, n - lookback):
        left = i - lookback
        right = i + lookback + 1
        window_high = highs[left:right]
        window_low = lows[left:right]
        if highs[i] >= window_high.max():
            swing_highs.append(
                {
                    "index": i,
                    "price": round(float(highs[i]), 2),
                    "time": _time_at(df, i),
                    "kind": "high",
                }
            )
        if lows[i] <= window_low.min():
            swing_lows.append(
                {
                    "index": i,
                    "price": round(float(lows[i]), 2),
                    "time": _time_at(df, i),
                    "kind": "low",
                }
            )

    return {"swing_highs": swing_highs, "swing_lows": swing_lows}


def detect_mss_events(
    df: pd.DataFrame,
    swings: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    lookback: int = 2,
) -> List[Dict[str, Any]]:
    """
    Walk price through confirmed swings and emit BOS / CHoCH events.

    BOS = continuation break in trend direction.
    CHoCH = break against prior bias (character change).
    """
    if df is None or len(df) < lookback * 2 + 3:
        return []

    swings = swings or detect_swings(df, lookback=lookback)
    highs = swings.get("swing_highs") or []
    lows = swings.get("swing_lows") or []
    if not highs and not lows:
        return []

    closes = _col(df, "close").astype(float).values
    events: List[Dict[str, Any]] = []
    bias = "NEUTRAL"
    last_swing_high: Optional[Dict[str, Any]] = None
    last_swing_low: Optional[Dict[str, Any]] = None
    hi_ptr = 0
    lo_ptr = 0

    for i in range(len(closes)):
        while hi_ptr < len(highs) and int(highs[hi_ptr]["index"]) < i:
            last_swing_high = highs[hi_ptr]
            hi_ptr += 1
        while lo_ptr < len(lows) and int(lows[lo_ptr]["index"]) < i:
            last_swing_low = lows[lo_ptr]
            lo_ptr += 1

        close_px = float(closes[i])
        prev_close = float(closes[i - 1]) if i > 0 else close_px
        bar_time = _time_at(df, i)

        if last_swing_high:
            level = float(last_swing_high["price"])
            if prev_close <= level < close_px:
                evt_type = "CHOCH_UP" if bias == "BEARISH" else "BOS_UP"
                events.append(
                    {
                        "type": evt_type,
                        "time": bar_time,
                        "index": i,
                        "level": round(level, 2),
                        "close": round(close_px, 2),
                        "bias_after": "BULLISH",
                    }
                )
                bias = "BULLISH"

        if last_swing_low:
            level = float(last_swing_low["price"])
            if prev_close >= level > close_px:
                evt_type = "CHOCH_DOWN" if bias == "BULLISH" else "BOS_DOWN"
                events.append(
                    {
                        "type": evt_type,
                        "time": bar_time,
                        "index": i,
                        "level": round(level, 2),
                        "close": round(close_px, 2),
                        "bias_after": "BEARISH",
                    }
                )
                bias = "BEARISH"

    return events


def summarize_mss(
    events: List[Dict[str, Any]],
    swings: Dict[str, List[Dict[str, Any]]],
    current_price: float,
) -> Dict[str, Any]:
    """Compact MSS summary for API / trade intelligence."""
    swing_highs = swings.get("swing_highs") or []
    swing_lows = swings.get("swing_lows") or []
    last_event = events[-1] if events else None
    last_bos = next((e for e in reversed(events) if str(e.get("type", "")).startswith("BOS_")), None)
    last_choch = next((e for e in reversed(events) if str(e.get("type", "")).startswith("CHOCH_")), None)

    bias = "NEUTRAL"
    if last_event:
        bias = str(last_event.get("bias_after") or "NEUTRAL").upper()
    elif len(swing_highs) >= 2 and len(swing_lows) >= 2:
        hh = float(swing_highs[-1]["price"]) > float(swing_highs[-2]["price"])
        hl = float(swing_lows[-1]["price"]) > float(swing_lows[-2]["price"])
        lh = float(swing_highs[-1]["price"]) < float(swing_highs[-2]["price"])
        ll = float(swing_lows[-1]["price"]) < float(swing_lows[-2]["price"])
        if hh and hl:
            bias = "BULLISH"
        elif lh and ll:
            bias = "BEARISH"

    last_high = float(swing_highs[-1]["price"]) if swing_highs else None
    last_low = float(swing_lows[-1]["price"]) if swing_lows else None

    return {
        "bias": bias,
        "last_event": last_event,
        "last_bos": last_bos,
        "last_choch": last_choch,
        "event_count": len(events),
        "key_levels": {
            "last_swing_high": round(last_high, 2) if last_high is not None else None,
            "last_swing_low": round(last_low, 2) if last_low is not None else None,
        },
        "current_price": round(float(current_price or 0), 2),
    }


def structure_markers(events: List[Dict[str, Any]], limit: int = 12) -> List[Dict[str, Any]]:
    """LightweightCharts marker payloads for recent MSS events."""
    markers: List[Dict[str, Any]] = []
    for evt in events[-limit:]:
        evt_type = str(evt.get("type") or "")
        bullish = evt_type.endswith("_UP")
        label = "CHoCH" if evt_type.startswith("CHOCH") else "BOS"
        markers.append(
            {
                "time": int(evt.get("time") or 0),
                "position": "belowBar" if bullish else "aboveBar",
                "color": "#22c55e" if bullish else "#ef4444",
                "shape": "circle",
                "text": label,
                "size": 1 if evt_type.startswith("BOS") else 2,
            }
        )
    # Deduplicate by time — keep latest label per bar
    dedup: Dict[int, Dict[str, Any]] = {}
    for m in markers:
        t = int(m["time"])
        dedup[t] = m
    return sorted(dedup.values(), key=lambda row: row["time"])


def analyze_market_structure(
    df: pd.DataFrame,
    *,
    lookback: int = 2,
    marker_limit: int = 12,
) -> Dict[str, Any]:
    """Full MSS analysis for one OHLC dataframe."""
    if df is None or df.empty:
        return {
            "available": False,
            "summary": {"bias": "NEUTRAL", "event_count": 0, "key_levels": {}},
            "events": [],
            "markers": [],
            "swings": {"swing_highs": [], "swing_lows": []},
        }

    swings = detect_swings(df, lookback=lookback)
    events = detect_mss_events(df, swings=swings, lookback=lookback)
    try:
        spot = float(_col(df, "close").iloc[-1])
    except Exception:
        spot = 0.0
    summary = summarize_mss(events, swings, spot)

    return {
        "available": True,
        "summary": summary,
        "events": events[-20:],
        "markers": structure_markers(events, limit=marker_limit),
        "swings": {
            "swing_highs": swings.get("swing_highs", [])[-6:],
            "swing_lows": swings.get("swing_lows", [])[-6:],
        },
    }
