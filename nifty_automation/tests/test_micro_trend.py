"""Tests for micro trend engine."""

from __future__ import annotations

from gann import micro_trend


def _bars_up(n=16, start=23400.0):
    out = []
    t0 = 1_700_000_000
    px = start
    for i in range(n):
        px += 3.0
        out.append(
            {
                "time": t0 + i * 300,
                "open": px - 2,
                "high": px + 1,
                "low": px - 2.5,
                "close": px,
                "volume": 2000 + i * 50,
            }
        )
    return out


def _bars_chop(n=16, start=23400.0):
    out = []
    t0 = 1_700_000_000
    for i in range(n):
        px = start + (2 if i % 2 == 0 else -2)
        out.append(
            {
                "time": t0 + i * 300,
                "open": start,
                "high": start + 3,
                "low": start - 3,
                "close": px,
                "volume": 500,
            }
        )
    return out


def test_micro_up():
    m = micro_trend.evaluate_micro_trend(candles=_bars_up(), tape={"ce_fast_pct": 1.2, "pe_fast_pct": 0.1})
    assert m["available"]
    assert m["state"] in ("MICRO_UP", "MICRO_TRANSITION")
    assert m["strength"] >= 40


def test_micro_chop():
    m = micro_trend.evaluate_micro_trend(candles=_bars_chop())
    assert m["state"] in ("MICRO_CHOP", "MICRO_TRANSITION")


def test_strength_bounded():
    m = micro_trend.evaluate_micro_trend(candles=_bars_up(24))
    assert 0 <= m["strength"] <= 100
