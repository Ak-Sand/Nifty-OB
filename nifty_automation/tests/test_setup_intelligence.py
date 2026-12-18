"""Tests for trade setup intelligence payload."""

from gann.setup_intelligence import build_setup_intelligence, build_chart_overlays


def _ema_pullback_decision(*, action="PREPARE_PE", rejected=True, at_center=False):
    return {
        "action": action,
        "headline": "Index rejected EMA12 — wait for PE to tag Gann center 81",
        "premium_plan": {
            "strike": 24500,
            "side": "PE",
            "entry": 95.0,
            "t1": 121.0,
            "t2": 144.0,
            "sl": 64.0,
        },
        "setup_conditions": {
            "side": "PE",
            "ema_rejected": rejected,
            "ema_at_zone": rejected,
            "ema_label": "EMA12",
            "ema_px": 24180.0,
            "premium_at_center": at_center,
            "premium_at_t1": False,
            "tape_ok": False,
            "cpr_ok": True,
            "center": 81.0,
            "ltp": 95.0,
        },
    }


def test_watch_pe_grade_b_when_ema_rejected_not_at_center():
    setup = build_setup_intelligence(
        decision=_ema_pullback_decision(),
        day_context={"day_type": "TREND_DOWN", "trade_style": "EMA_PULLBACK", "premium_activity": "EXPANDING_PE"},
        trade_map={"side": "PE", "entry_zone": {"price": 81.0}, "targets": {"t1": {"price": 121.0}, "realistic_today": "T1"}},
        premium_map={"center": 81.0, "ltp": 95.0, "at_center": False, "center_tolerance": 3.0, "cpr": {"available": True, "bias": "BEARISH"}},
        spot=24150.0,
        index_cpr={"bc": 24100, "pivot": 24150, "tc": 24200},
        market={"pcr": 1.1, "total_ce_oi": 100, "total_pe_oi": 120},
        blocks=[],
        gann_levels=[{"price": 24200, "direction": "resistance", "angle": 360}],
        breakeven={"upper_breakeven": 24300, "lower_breakeven": 23900},
        tape={"ce_fast_pct": 0.5, "pe_fast_pct": 2.0},
    )
    assert setup["phase"] == "WAITING"
    assert setup["side"] == "PE"
    assert setup["setup_type"] == "EMA_PULLBACK"
    assert setup["grade"] in ("B", "C", "D")
    assert setup["waiting_for"] == "PE to tag Gann center 81"
    checks = {c["id"]: c["met"] for c in setup["checklist"]}
    assert checks["day_trend"] is True
    assert checks["ema_reject"] is True
    assert checks["premium_center"] is False


def test_enter_grade_a_when_all_checks_met():
    setup = build_setup_intelligence(
        decision=_ema_pullback_decision(action="BUY_PE", at_center=True),
        day_context={"day_type": "TREND_DOWN", "trade_style": "EMA_PULLBACK"},
        trade_map={"side": "PE", "entry_zone": {"price": 81.0}, "targets": {"t1": {"price": 121.0}}},
        premium_map={"center": 81.0, "ltp": 81.0, "at_center": True, "cpr": {"available": True, "bias": "BEARISH"}},
        spot=24150.0,
        index_cpr={"bc": 24100, "pivot": 24150, "tc": 24200},
        market={},
        blocks=[],
        gann_levels=[],
        breakeven={},
        tape={"ce_fast_pct": 0.5, "pe_fast_pct": 2.5},
        setup_conditions={
            "side": "PE",
            "ema_rejected": True,
            "premium_at_center": True,
            "tape_ok": True,
            "cpr_ok": True,
        },
    )
    assert setup["phase"] == "ENTER"
    assert setup["grade"] == "A"


def test_sit_out_on_dead_range():
    setup = build_setup_intelligence(
        decision={"action": "WAIT", "headline": "Range DEAD — premiums flat. No edge today."},
        day_context={"day_type": "RANGE_BOUND", "trade_style": "NO_TRADE", "range_mode": "DEAD", "premium_activity": "FLAT"},
        trade_map={"side": "PE"},
        premium_map={"center": 81, "ltp": 80},
        spot=24150.0,
        index_cpr={},
        market={},
        blocks=[],
        gann_levels=[],
        breakeven={},
    )
    assert setup["phase"] == "SIT_OUT"
    assert setup["setup_type"] == "NO_TRADE"


def test_chart_overlays_bundle():
    overlays = build_chart_overlays(
        emas={"ema_5": 24100, "ema_12": 24180, "ema_20": 24250},
        index_cpr={"bc": 24100, "pivot": 24150, "tc": 24200},
        gann_levels=[{"price": 24200, "direction": "resistance", "angle": 360}],
        breakeven={"upper_breakeven": 24300, "lower_breakeven": 23900},
        blocks=[{"in_zone": True, "ob_type": "bearish", "zone_low": 24140, "zone_high": 24160}],
        spot=24150.0,
    )
    assert overlays["emas"]["ema_12"] == 24180
    assert "bc" in overlays["cpr"]
    assert len(overlays["gann_nearest"]) >= 1
    assert overlays["breakeven"]["upper"] == 24300
