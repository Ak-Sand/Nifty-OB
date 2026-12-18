"""Tests for CPR + VWAP + OI rule engine (approved rule card)."""

from __future__ import annotations

from gann.cpr import calculate_cpr
from gann.cpr_rule_engine import (
    build_levels,
    classify_break,
    day_type_from_cpr,
    detect_break_event,
    evaluate_cpr_rules,
    weekly_cpr_from_daily_ohlc,
)


def _daily(spot=24000.0, width="wide", vwap=None, **extra):
    """Build a realistic prior-day CPR. Close must not sit mid-range or width collapses."""
    if width == "wide":
        # width% >= 0.35
        high, low, close = spot + 500, spot - 500, spot + 200
    elif width == "narrow":
        # width% <= 0.08
        high, low, close = spot + 50, spot - 20, spot + 40
    else:
        high, low, close = spot + 120, spot - 80, spot + 60
    cpr = calculate_cpr(high, low, close)
    cpr["source_high"] = float(high)
    cpr["source_low"] = float(low)
    cpr["source_close"] = float(close)
    cpr["pdh"] = float(high)
    cpr["pdl"] = float(low)
    if vwap is not None:
        cpr["vwap"] = vwap
    cpr.update(extra)
    return cpr


def _candle(o, h, l, c):
    return {"open": o, "high": h, "low": l, "close": c}


def test_day_type_narrow_wide_normal():
    narrow = calculate_cpr(24010, 23990, 24000)  # width  ~ small
    # force width_pct
    narrow["width_pct"] = 0.05
    assert day_type_from_cpr(narrow) == "NARROW"

    wide = dict(narrow)
    wide["width_pct"] = 0.40
    assert day_type_from_cpr(wide) == "WIDE"

    normal = dict(narrow)
    normal["width_pct"] = 0.15
    assert day_type_from_cpr(normal) == "NORMAL"


def test_build_levels_includes_cpr_pdh_oi():
    cpr = _daily(24000, "wide", vwap=23995)
    levels = build_levels(
        spot=23950,
        daily_cpr=cpr,
        oi_liquidity=[
            {"price": 23900, "wall": "pe_wall", "qty": 1000},
            {"price": 24100, "wall": "ce_wall", "qty": 2000},
        ],
    )
    names = {lv["name"] for lv in levels}
    assert "BC" in names and "TC" in names and "PDL" in names and "PDH" in names
    assert "VWAP" in names
    assert "OI_Support" in names and "OI_Resist" in names


def test_detect_downside_break_pdl():
    cpr = _daily(24000, "narrow", vwap=23980)
    pdl = cpr["source_low"]
    levels = build_levels(spot=pdl - 5, daily_cpr=cpr)
    candles = [
        _candle(pdl + 20, pdl + 25, pdl + 10, pdl + 15),
        _candle(pdl + 15, pdl + 18, pdl - 5, pdl - 8),  # close below PDL
        _candle(pdl - 8, pdl - 2, pdl - 12, pdl - 10),
    ]
    event = detect_break_event(candles, levels, spot=pdl - 10)
    assert event is not None
    assert event["event_side"] == "DOWNSIDE_BREAK"
    assert event["event_level"] in ("PDL", "S1", "BC", "OI_Support", "S2", "S3")


def test_continuation_pe_after_support_break():
    """Narrow day: break support, hold below, PE lead → CONTINUE PE."""
    cpr = _daily(24000, "narrow", vwap=24020)
    # Ensure S1 exists below
    level = cpr["s1"]
    assert level > 0
    candles = [
        _candle(level + 30, level + 35, level + 20, level + 25),
        _candle(level + 20, level + 22, level - 10, level - 15),  # break
        _candle(level - 10, level + 2, level - 20, level - 12),  # retest touch + fail
        _candle(level - 12, level - 5, level - 25, level - 20),
    ]
    out = evaluate_cpr_rules(
        spot=level - 20,
        daily_cpr=cpr,
        candles=candles,
        tape={"ce_fast_pct": -0.5, "pe_fast_pct": 2.5},
        market={"ce_premium_chg_pct": 0.0, "pe_premium_chg_pct": 4.0},
        order_flow={"side_hint": "PE", "signal": "STACKED_SELLING"},
        oi_liquidity=[
            {"price": level - 80, "wall": "pe_wall", "qty": 5000},
            {"price": level + 150, "wall": "ce_wall", "qty": 4000},
        ],
    )
    assert out["available"] is True
    assert out["day_type"] == "NARROW"
    assert out["stage"] == "CONTINUE_TREND"
    assert out["bias"] == "PE"
    assert out["sl"] is not None and out["sl"] > out["spot"] if "spot" in out else out["sl"] > level - 20
    assert out["t1"] is not None
    assert out["room_ok"] is True


def test_sweep_ce_after_support_break_reclaim():
    """Break support then reclaim → SWEEP CE (the trap/opportunity case)."""
    cpr = _daily(24000, "wide", vwap=23990)
    level = cpr["source_low"]  # PDL
    candles = [
        _candle(level + 20, level + 25, level + 5, level + 10),
        _candle(level + 5, level + 8, level - 15, level - 12),  # break down
        _candle(level - 5, level + 12, level - 8, level + 8),  # reclaim above
        _candle(level + 5, level + 15, level + 2, level + 10),
    ]
    out = evaluate_cpr_rules(
        spot=level + 10,
        daily_cpr=cpr,
        candles=candles,
        tape={"ce_fast_pct": 2.0, "pe_fast_pct": -1.0},
        market={"ce_premium_chg_pct": 3.0, "pe_premium_chg_pct": -2.0},
        order_flow={"side_hint": "CE", "signal": "SELLING_ABSORPTION"},
        oi_liquidity=[
            {"price": level - 50, "wall": "pe_wall", "qty": 3000},
            {"price": level + 120, "wall": "ce_wall", "qty": 3000},
        ],
    )
    assert out["stage"] == "SWEEP_REVERSAL"
    assert out["bias"] == "CE"
    assert out["entry_zone"] is not None
    assert out["sl"] < out["entry_zone"]
    assert out["t1"] is not None


def test_continuation_ce_after_resist_break():
    cpr = _daily(24000, "narrow", vwap=23980)
    level = cpr["source_high"]  # PDH
    candles = [
        _candle(level - 25, level - 10, level - 30, level - 15),
        _candle(level - 10, level + 12, level - 12, level + 10),  # break up
        _candle(level + 5, level + 18, level - 2, level + 8),  # retest hold
        _candle(level + 8, level + 25, level + 5, level + 20),
    ]
    out = evaluate_cpr_rules(
        spot=level + 20,
        daily_cpr=cpr,
        candles=candles,
        tape={"ce_fast_pct": 2.2, "pe_fast_pct": -0.4},
        market={"ce_premium_chg_pct": 3.5, "pe_premium_chg_pct": -1.0},
        order_flow={"side_hint": "CE", "move": "BUY CE"},
        oi_liquidity=[
            {"price": level - 100, "wall": "pe_wall", "qty": 2000},
            {"price": level + 100, "wall": "ce_wall", "qty": 2500},
        ],
    )
    assert out["stage"] == "CONTINUE_TREND"
    assert out["bias"] == "CE"


def test_sweep_pe_after_resist_fail():
    cpr = _daily(24000, "wide", vwap=24020)
    level = cpr["tc"]
    candles = [
        _candle(level - 15, level - 5, level - 20, level - 8),
        _candle(level - 5, level + 15, level - 6, level + 10),  # break TC
        _candle(level + 5, level + 12, level - 10, level - 8),  # fail back below
        _candle(level - 5, level - 2, level - 18, level - 12),
    ]
    out = evaluate_cpr_rules(
        spot=level - 12,
        daily_cpr=cpr,
        candles=candles,
        tape={"ce_fast_pct": -1.0, "pe_fast_pct": 2.0},
        market={"ce_premium_chg_pct": -2.0, "pe_premium_chg_pct": 3.0},
        order_flow={"side_hint": "PE"},
        oi_liquidity=[
            {"price": level - 150, "wall": "pe_wall", "qty": 4000},
            {"price": level + 50, "wall": "ce_wall", "qty": 4000},
        ],
    )
    assert out["stage"] == "SWEEP_REVERSAL"
    assert out["bias"] == "PE"


def test_wide_range_bounce_at_bc():
    cpr = _daily(24000, "wide", vwap=23970)
    bc = cpr["bc"]
    out = evaluate_cpr_rules(
        spot=bc + 3,
        daily_cpr=cpr,
        candles=[_candle(bc + 10, bc + 15, bc + 1, bc + 3)] * 4,
        tape={"ce_fast_pct": 0.4, "pe_fast_pct": -0.2},
        market={},
        order_flow={},
        oi_liquidity=[
            {"price": bc - 100, "wall": "pe_wall", "qty": 2000},
            {"price": bc + 150, "wall": "ce_wall", "qty": 2000},
        ],
    )
    assert out["stage"] == "RANGE_EDGE"
    assert out["bias"] == "CE"
    assert out["event_level"] == "BC"


def test_wide_range_reject_at_tc():
    cpr = _daily(24000, "wide", vwap=24030)
    tc = cpr["tc"]
    out = evaluate_cpr_rules(
        spot=tc - 3,
        daily_cpr=cpr,
        candles=[_candle(tc - 10, tc - 1, tc - 15, tc - 3)] * 4,
        tape={"ce_fast_pct": -0.3, "pe_fast_pct": 0.5},
        market={},
        order_flow={},
        oi_liquidity=[
            {"price": tc - 150, "wall": "pe_wall", "qty": 2000},
            {"price": tc + 100, "wall": "ce_wall", "qty": 2000},
        ],
    )
    assert out["stage"] == "RANGE_EDGE"
    assert out["bias"] == "PE"


def test_no_trade_on_first_break_alone_mixed_metrics():
    """Fresh break with mixed confirms → WATCH/NO_TRADE, never forced entry."""
    cpr = _daily(24000, "normal", vwap=24000)
    level = cpr["s1"]
    candles = [
        _candle(level + 20, level + 25, level + 10, level + 15),
        _candle(level + 10, level + 12, level - 8, level - 5),  # just broke
    ]
    out = evaluate_cpr_rules(
        spot=level - 5,
        daily_cpr=cpr,
        candles=candles,
        tape={"ce_fast_pct": 0.2, "pe_fast_pct": 0.2},
        market={"ce_premium_chg_pct": 0.5, "pe_premium_chg_pct": 0.4},
        order_flow={},
        oi_liquidity=[],
    )
    assert out["bias"] == "NO_TRADE"
    assert out["stage"] in ("WATCH_BREAK", "NO_TRADE", "SCAN_LEVEL", "IDLE")


def test_insufficient_inputs():
    out = evaluate_cpr_rules(spot=0, daily_cpr={})
    assert out["available"] is False
    assert out["bias"] == "NO_TRADE"


def test_classify_scores_both_sides():
    event_down = {"event_side": "DOWNSIDE_BREAK", "event_price": 100}
    path_reclaim = {"reclaimed": True, "held_beyond": False, "retest_fail": False, "path": "RECLAIM"}
    c = classify_break(
        event=event_down,
        path=path_reclaim,
        day_type="WIDE",
        vwap_side="ABOVE",
        premium_lead="CE",
        flow_hint="CE",
    )
    assert c["stage"] == "SWEEP_REVERSAL" and c["bias"] == "CE"

    path_cont = {"reclaimed": False, "held_beyond": True, "retest_fail": True, "path": "REJECT"}
    c2 = classify_break(
        event=event_down,
        path=path_cont,
        day_type="NARROW",
        vwap_side="BELOW",
        premium_lead="PE",
        flow_hint="PE",
    )
    assert c2["stage"] == "CONTINUE_TREND" and c2["bias"] == "PE"

    event_up = {"event_side": "UPSIDE_BREAK", "event_price": 100}
    path_up_hold = {
        "reclaimed": False,
        "held_beyond": True,
        "retest_fail": True,
        "successful_hold": True,
        "path": "HOLD",
    }
    c3 = classify_break(
        event=event_up,
        path=path_up_hold,
        day_type="NARROW",
        vwap_side="ABOVE",
        premium_lead="CE",
        flow_hint="CE",
    )
    assert c3["stage"] == "CONTINUE_TREND" and c3["bias"] == "CE"


def test_weekly_cpr_helper():
    days = [
        {"high": 24100, "low": 23900, "close": 24000},
        {"high": 24150, "low": 23950, "close": 24050},
        {"high": 24200, "low": 23980, "close": 24100},
        {"high": 24180, "low": 24000, "close": 24080},
        {"high": 24120, "low": 23970, "close": 24020},
    ]
    w = weekly_cpr_from_daily_ohlc(days)
    assert w.get("bc") and w.get("tc") and w["tc"] >= w["bc"]
