"""Tests for day type classification and premium confluence."""

from __future__ import annotations

from gann.day_classifier import classify_day
from gann.premium_confluence import build_premium_map, build_trade_map, realistic_targets
from gann.trend_pullback import build_trend_decision


def _trend_down_candles():
    base = 77000
    rows = []
    for i in range(8):
        px = base - i * 40
        rows.append({"open": px + 20, "high": px + 30, "low": px - 10, "close": px})
    return rows


def test_classify_skips_trend_down_when_calls_are_paying():
    ctx = classify_day(
        spot=76700,
        ema5=76900,
        ema12=77050,
        ema20=77200,
        day_change_pct=-0.55,
        regime={"regime": "TRENDING_DOWN", "adx": 28},
        index_cpr={"opening_range": {"high": 77100, "low": 76800}},
        tape={"ce_fast_pct": 6.0, "pe_fast_pct": -12.0},
        market={"ce_premium_chg_pct": 5.0, "pe_premium_chg_pct": -18.0},
        candles=_trend_down_candles(),
    )
    assert ctx.day_type != "TREND_DOWN"
    assert ctx.premium_activity == "EXPANDING_CE"


def test_classify_trend_down_day():
    ctx = classify_day(
        spot=76700,
        ema5=76900,
        ema12=77050,
        ema20=77200,
        day_change_pct=-0.55,
        regime={"regime": "TRENDING_DOWN", "adx": 28},
        index_cpr={"opening_range": {"high": 77100, "low": 76800}},
        tape={"ce_fast_pct": -1, "pe_fast_pct": 3.5},
        market={"ce_premium_chg_pct": 1, "pe_premium_chg_pct": 6},
        candles=_trend_down_candles(),
    )
    assert ctx.day_type == "TREND_DOWN"
    assert ctx.trade_style == "EMA_PULLBACK"


def test_classify_range_dead_day():
    ctx = classify_day(
        spot=24215,
        ema5=24216,
        ema12=24217,
        ema20=24218,
        day_change_pct=-0.05,
        regime={"regime": "RANGING", "adx": 15},
        index_cpr={"opening_range": {"high": 24220, "low": 24210}},
        tape={"ce_fast_pct": 0.5, "pe_fast_pct": -0.4},
        market={"ce_premium_chg_pct": 0.5, "pe_premium_chg_pct": -0.3},
        candles=[{"open": 24214, "high": 24216, "low": 24213, "close": 24215}] * 6,
    )
    assert ctx.day_type == "RANGE_BOUND"
    assert ctx.range_mode == "DEAD"
    assert ctx.trade_style == "NO_TRADE"


def test_classify_range_active_day():
    ctx = classify_day(
        spot=24215,
        ema5=24214,
        ema12=24216,
        ema20=24218,
        day_change_pct=0.05,
        regime={"regime": "RANGING", "adx": 18},
        index_cpr={"opening_range": {"high": 24225, "low": 24205}},
        tape={"ce_fast_pct": -0.5, "pe_fast_pct": 4.2},
        market={"ce_premium_chg_pct": 0.5, "pe_premium_chg_pct": 5.0},
        candles=[{"open": 24214, "high": 24216, "low": 24212, "close": 24215}] * 6,
    )
    assert ctx.day_type == "RANGE_BOUND"
    assert ctx.range_mode == "ACTIVE"
    assert ctx.trade_style == "LEVEL_SCALP"


def test_premium_gann_map_center_and_targets():
    pmap = build_premium_map(side="PE", seed_ltp=150, current_ltp=121, premium_cpr={"available": False})
    assert pmap["center"] == 121.0
    assert len(pmap["targets"]) >= 3
    assert pmap["at_center"] is True
    targets = realistic_targets("TREND_DOWN", "EMA_PULLBACK", pmap)
    assert targets["realistic_today"] in ("T1", "T2")


def test_trend_decision_watch_at_ema_without_center():
    pmap = build_premium_map(side="PE", seed_ltp=130, current_ltp=135, premium_cpr={"available": False})
    candles = [
        {"open": 76900, "high": 77020, "low": 76880, "close": 76950},
        {"open": 76950, "high": 77010, "low": 76900, "close": 76920},
    ]
    decision, conf = build_trend_decision(
        day_context={"day_type": "TREND_DOWN", "trade_style": "EMA_PULLBACK"},
        spot=76920,
        ema5=77000,
        ema12=77050,
        ema20=77200,
        candles=candles,
        premium_map=pmap,
        tape={"ce_fast_pct": -1, "pe_fast_pct": 2},
        market={},
        be_up=77300,
        be_dn=76700,
        ce_contract={"strike": 77000, "ltp": 80, "gann_center": 81, "gann_high": 100},
        pe_contract={"strike": 77000, "ltp": 135, "gann_center": 121, "gann_high": 169},
        symbol="SENSEX",
        scalp_label="20-50",
        t1=20,
        t2=50,
    )
    assert decision["action"] in ("PREPARE_PE", "BUY_PE")
    assert "EMA" in decision["headline"] or "center" in decision["headline"].lower()


def test_trade_map_includes_entry_and_targets():
    day = {"day_type": "TREND_DOWN", "trade_style": "EMA_PULLBACK", "premium_activity": "EXPANDING_PE"}
    pmap = build_premium_map(side="PE", seed_ltp=150, current_ltp=121, premium_cpr={"available": False})
    tm = build_trade_map(day_context=day, premium_map=pmap, side="PE", confluence={"score": 4, "checks": ["a"]})
    assert tm["entry_zone"]["price"] == 121.0
    assert tm["targets"]["t1"]["price"] > 121
