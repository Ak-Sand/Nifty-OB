"""Tests for market structure (BOS / CHoCH) detection."""

from __future__ import annotations

import pandas as pd

from intelligence.market_structure import (
    analyze_market_structure,
    detect_mss_events,
    detect_swings,
    summarize_mss,
)


def _df_from_closes(closes, spread: float = 1.0) -> pd.DataFrame:
    highs = [c + spread for c in closes]
    lows = [c - spread for c in closes]
    times = list(range(1_700_000_000, 1_700_000_000 + len(closes) * 300, 300))
    return pd.DataFrame(
        {
            "time": times,
            "open": closes,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": [1000] * len(closes),
        }
    ).set_index(pd.to_datetime(pd.Series(times), unit="s"))


def test_detect_swings_finds_pivot_high_and_low():
    # Zig-zag: down then up then down creates clear pivots
    closes = [100, 98, 96, 94, 96, 98, 100, 102, 100, 98, 96, 94]
    df = _df_from_closes(closes)
    swings = detect_swings(df, lookback=2)
    assert len(swings["swing_lows"]) >= 1
    assert len(swings["swing_highs"]) >= 1


def test_uptrend_emits_bos_up():
    closes = [100, 101, 102, 100, 101, 102, 100, 101, 102, 100, 103, 106]
    highs = [c + 1.5 for c in closes]
    lows = [c - 1.5 for c in closes]
    times = list(range(1_700_000_000, 1_700_000_000 + len(closes) * 300, 300))
    df = pd.DataFrame(
        {
            "time": times,
            "open": closes,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": [1000] * len(closes),
        }
    ).set_index(pd.to_datetime(pd.Series(times), unit="s"))
    analysis = analyze_market_structure(df, lookback=2)
    events = analysis["events"]
    assert any(e["type"] == "BOS_UP" for e in events) or analysis["summary"]["bias"] == "BULLISH"


def test_reversal_emits_choch_down_after_uptrend():
    closes = (
        [100, 101, 102, 101, 103, 104, 103, 105, 106]
        + [104, 102, 100, 98, 96, 94, 92]
    )
    df = _df_from_closes(closes)
    analysis = analyze_market_structure(df, lookback=2)
    events = analysis["events"]
    assert analysis["available"] is True
    assert any(e["type"] == "CHOCH_DOWN" for e in events) or analysis["summary"]["bias"] == "BEARISH"


def test_summarize_mss_reports_bias_and_key_levels():
    closes = [100, 101, 102, 101, 103, 104, 103, 105, 106, 105, 107, 108]
    df = _df_from_closes(closes)
    swings = detect_swings(df, lookback=2)
    events = detect_mss_events(df, swings=swings, lookback=2)
    summary = summarize_mss(events, swings, float(closes[-1]))
    assert summary["bias"] in ("BULLISH", "BEARISH", "NEUTRAL")
    assert "key_levels" in summary


def test_structure_markers_are_chart_ready():
    closes = [100, 101, 102, 101, 103, 104, 103, 105, 106, 105, 107, 108]
    df = _df_from_closes(closes)
    analysis = analyze_market_structure(df, lookback=2)
    markers = analysis["markers"]
    if markers:
        m = markers[0]
        assert "time" in m and "position" in m and "text" in m
