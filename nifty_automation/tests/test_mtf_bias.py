"""Tests for MTF bias permission stack."""

from __future__ import annotations

from gann import mtf_bias
from gann.cpr_rule_engine import cpr_slope, daily_cpr_pair_from_daily_ohlc, weekly_cpr_pair_from_daily_ohlc


def _cpr(pivot, bc, tc):
    return {"pivot": pivot, "bc": bc, "tc": tc, "width_pct": (tc - bc) / pivot * 100}


def test_cpr_slope_ascending():
    assert cpr_slope(_cpr(100, 99, 101), _cpr(98, 97, 99)) == "ASCENDING"


def test_cpr_slope_descending():
    assert cpr_slope(_cpr(98, 96, 99), _cpr(100, 99, 101)) == "DESCENDING"


def test_weekly_pair():
    days = []
    for i in range(12):
        base = 100 + i
        days.append({"high": base + 2, "low": base - 2, "close": base})
    pair = weekly_cpr_pair_from_daily_ohlc(days)
    assert pair["available"]
    assert pair["slope"] in ("ASCENDING", "DESCENDING", "OVERLAP")
    assert pair["current"]


def test_daily_pair_width():
    days = [
        {"high": 100, "low": 90, "close": 95},
        {"high": 110, "low": 100, "close": 108},
    ]
    pair = daily_cpr_pair_from_daily_ohlc(days)
    assert pair["available"]
    assert pair["width"] in ("NARROW", "NORMAL", "WIDE")
    assert pair["slope"] in ("ASCENDING", "DESCENDING", "OVERLAP")


def test_h1_up_structure():
    bars = []
    t0 = 1_700_000_000
    px = 100.0
    for i in range(12):
        px += 1.5
        bars.append(
            {
                "time": t0 + i * 3600,
                "open": px - 1,
                "high": px + 0.5,
                "low": px - 1.2,
                "close": px,
                "volume": 1000,
            }
        )
    h1 = mtf_bias.classify_h1_trend(bars)
    assert h1["trend"] in ("UP", "CHOP")


def test_permission_with_trend_requires_micro():
    week = {"slope": "ASCENDING", "permission_side": "CE"}
    day = {"slope": "ASCENDING", "width": "NARROW", "permission": "BULLISH", "permission_side": "CE"}
    oi = {"context": "SUPPORTIVE", "near_support": True, "near_resist": False, "room_to_resist": 80}
    h1 = {"trend": "UP"}
    m15 = {"state": "ALIGNED", "bias": "CE", "permitted_side": "CE"}
    micro = {"state": "MICRO_UP", "strength": 78}
    perm = mtf_bias.resolve_mtf_permission(
        spot=23500, week=week, day=day, oi=oi, h1=h1, m15=m15, micro=micro
    )
    assert perm["setup_valid"] is True
    assert perm["allowed_side"] == "CE"
    assert perm["regime"] == "WITH_TREND"
    assert perm["setup_score"] >= 50


def test_h1_chop_blocks():
    week = {"slope": "ASCENDING"}
    day = {"slope": "ASCENDING", "width": "NARROW"}
    oi = {"context": "NEUTRAL"}
    h1 = {"trend": "CHOP"}
    m15 = {"state": "NEUTRAL", "bias": "", "permitted_side": "CE"}
    perm = mtf_bias.resolve_mtf_permission(
        spot=23500, week=week, day=day, oi=oi, h1=h1, m15=m15, micro={"state": "MICRO_UP", "strength": 70}
    )
    assert perm["setup_valid"] is False
    assert perm["regime"] == "CHOP"
    assert "1H" in perm["reason"] or "chop" in perm["reason"].lower()


def test_counter_day_mode():
    week = {"slope": "ASCENDING"}
    day = {"slope": "DESCENDING", "width": "NORMAL"}
    oi = {"context": "RESISTIVE", "near_resist": True, "near_support": False, "room_to_support": 60}
    h1 = {"trend": "DOWN"}
    m15 = {"state": "ALIGNED", "bias": "PE", "permitted_side": "PE"}
    micro = {"state": "MICRO_DOWN", "strength": 70}
    # Remap m15 for PE preferred
    m15 = mtf_bias.classify_m15_alignment(permitted_side="PE", mss_summary={"bias": "BEARISH"})
    perm = mtf_bias.resolve_mtf_permission(
        spot=23500, week=week, day=day, oi=oi, h1=h1, m15=m15, micro=micro
    )
    assert perm["mode"] == "COUNTER_DAY"
    assert perm["preferred_side"] == "PE"
    if perm["setup_valid"]:
        assert perm["allowed_side"] == "PE"
        assert perm["setup_score"] <= 90  # penalized vs pure with-trend


def test_micro_down_blocks_ce():
    week = {"slope": "ASCENDING"}
    day = {"slope": "ASCENDING", "width": "NARROW"}
    oi = {"context": "SUPPORTIVE", "near_support": True, "near_resist": False, "room_to_resist": 100}
    h1 = {"trend": "UP"}
    m15 = {"state": "ALIGNED", "bias": "CE", "permitted_side": "CE"}
    micro = {"state": "MICRO_DOWN", "strength": 70}
    perm = mtf_bias.resolve_mtf_permission(
        spot=23500, week=week, day=day, oi=oi, h1=h1, m15=m15, micro=micro
    )
    assert perm["setup_valid"] is False
    assert perm["waiting_for_micro"] is True
    assert "Micro" in perm["reason"] or "micro" in perm["reason"].lower()


def test_pe_micro_up_soft_wait_without_support():
    """PE + MICRO_UP mid-range → soft wait (not hard dead), no CE flip."""
    week = {"slope": "DESCENDING"}
    day = {"slope": "DESCENDING", "width": "NORMAL"}
    oi = {
        "context": "NEUTRAL",
        "near_support": False,
        "near_resist": False,
        "support": 23000,
        "room_to_support": 400,
    }
    h1 = {"trend": "DOWN"}
    m15 = {"state": "ALIGNED", "bias": "PE", "permitted_side": "PE"}
    micro = {"state": "MICRO_UP", "strength": 70}
    perm = mtf_bias.resolve_mtf_permission(
        spot=23500, week=week, day=day, oi=oi, h1=h1, m15=m15, micro=micro
    )
    assert perm["setup_valid"] is False
    assert perm["waiting_for_micro"] is True
    assert perm["structure_side"] == "PE"
    assert perm["phase"] == "WAIT_MICRO"
    # Raw compute_setup_score — no hard 44 ceiling / 48–62 clamp
    assert 0 <= perm["setup_score"] <= 100


def test_support_reclaim_unlocks_ce_after_sweep():
    """PE day + hold S3 + MICRO_UP → Window B CE (invalidates PE deadlock)."""
    week = {"slope": "DESCENDING"}
    day = {"slope": "DESCENDING", "width": "NORMAL"}
    oi = {
        "context": "SUPPORTIVE",
        "near_support": True,
        "near_resist": False,
        "support": 74980,
        "dist_support": 40,
        "room_to_support": 40,
        "room_to_resist": 200,
    }
    h1 = {"trend": "UP"}  # bounce already turning 1H
    m15 = {"state": "ALIGNED", "bias": "PE", "permitted_side": "PE"}
    micro = {"state": "MICRO_UP", "strength": 72}
    cpr = {
        "stage": "SWEEP_REVERSAL",
        "structure": {"key_levels": {"S3": 74950, "S2": 75020}},
    }
    # Preferred PE from descending day, but 1H UP → COUNTER; reclaim should still unlock CE
    perm = mtf_bias.resolve_mtf_permission(
        spot=75020,
        week=week,
        day=day,
        oi=oi,
        h1=h1,
        m15=m15,
        micro=micro,
        cpr_rules=cpr,
    )
    assert perm["regime"] == "SUPPORT_RECLAIM"
    assert perm["phase"] == "BOUNCE_CE"
    assert perm["setup_valid"] is True
    assert perm["allowed_side"] == "CE"
    assert "reclaim" in perm["reason"].lower() or "Bounce" in perm["reason"]


def test_cockpit_waiting_not_notrade_on_soft_micro():
    from gann import cockpit_view as cv

    packet = {
        "timing": "WAIT",
        "when_state": "WAIT",
        "cpr_stage": "SWEEP_REVERSAL",
        "side": "PE",
        "best": {"strike": 75000, "side": "PE", "premium": 120, "fit": "OK", "score": 60},
        "mtf": {"available": True},
        "mtf_permission": {
            "setup_valid": False,
            "waiting_for_micro": True,
            "structure_side": "PE",
            "phase": "WAIT_MICRO",
            "regime": "WITH_TREND",
            "reason": "Micro trend up — wait for current flow to turn",
            "setup_score": 52,
        },
        "micro": {"state": "MICRO_UP", "label": "UP", "strength": 70},
    }
    assert cv.resolve_state(packet) == "WAITING"
    ck = cv.project(packet, spot=75100)
    assert ck["state"] == "WAITING"
    assert "micro" in (ck.get("title") or "").lower() or "micro" in (ck.get("trigger") or "").lower()


def test_wide_cpr_mid_range_blocked_without_strength():
    week = {"slope": "ASCENDING"}
    day = {"slope": "ASCENDING", "width": "WIDE"}
    oi = {"context": "NEUTRAL", "near_support": False, "near_resist": False}
    h1 = {"trend": "UP"}
    m15 = {"state": "ALIGNED", "bias": "CE", "permitted_side": "CE"}
    micro = {"state": "MICRO_UP", "strength": 40}  # weak
    perm = mtf_bias.resolve_mtf_permission(
        spot=23500, week=week, day=day, oi=oi, h1=h1, m15=m15, micro=micro
    )
    assert perm["setup_valid"] is False
    assert perm["regime"] in ("RANGE_BIAS", "BLOCKED", "WITH_TREND")


def test_be_expansion_pe_escapes_h1_chop():
    """Today's miss: dump through BE− while 1H labeled CHOP must unlock PE."""
    week = {"slope": "DESCENDING"}
    day = {"slope": "DESCENDING", "width": "NORMAL"}
    oi = {"context": "NEUTRAL", "near_support": False, "near_resist": False}
    h1 = {"trend": "CHOP"}
    m15 = {"state": "ALIGNED", "bias": "PE", "permitted_side": "PE"}
    micro = {"state": "MICRO_DOWN", "strength": 55}
    be = {"upper_breakeven": 23555.0, "lower_breakeven": 23447.0}
    perm = mtf_bias.resolve_mtf_permission(
        spot=23340,
        week=week,
        day=day,
        oi=oi,
        h1=h1,
        m15=m15,
        micro=micro,
        breakeven=be,
    )
    assert perm["regime"] == "BE_EXPANSION"
    assert perm["setup_valid"] is True
    assert perm["allowed_side"] == "PE"
    assert "Expansion PE" in perm["reason"] or "BE−" in perm["reason"]


def test_be_reverse_ce_at_be_minus():
    week = {"slope": "DESCENDING"}
    day = {"slope": "DESCENDING", "width": "NORMAL"}
    oi = {"context": "SUPPORTIVE", "near_support": True, "near_resist": False}
    h1 = {"trend": "CHOP"}
    m15 = {"state": "NEUTRAL", "bias": "", "permitted_side": "PE"}
    micro = {"state": "MICRO_UP", "strength": 60}
    be = {"upper_breakeven": 23555.0, "lower_breakeven": 23447.0}
    perm = mtf_bias.resolve_mtf_permission(
        spot=23450,
        week=week,
        day=day,
        oi=oi,
        h1=h1,
        m15=m15,
        micro=micro,
        breakeven=be,
    )
    assert perm["regime"] == "BE_REVERSE"
    assert perm["allowed_side"] == "CE"
    assert perm["setup_valid"] is True


def test_invalid_setup_score_not_hard_capped_at_44():
    week = {"slope": "ASCENDING"}
    day = {"slope": "ASCENDING", "width": "NARROW"}
    oi = {"context": "SUPPORTIVE", "near_support": True, "near_resist": False, "room_to_resist": 80}
    h1 = {"trend": "CHOP", "structure": "MIXED"}
    m15 = {"state": "ALIGNED", "bias": "CE", "permitted_side": "CE"}
    micro = {"state": "MICRO_UP", "strength": 70}
    raw = mtf_bias.compute_setup_score(
        week=week, day=day, oi=oi, h1=h1, m15=m15, micro=micro, mode="CHOP"
    )
    perm = mtf_bias.resolve_mtf_permission(
        spot=23500, week=week, day=day, oi=oi, h1=h1, m15=m15, micro=micro
    )
    assert perm["setup_valid"] is False
    assert perm["setup_score"] == raw
    # If raw lands above 44, we must not squash it to 44
    if raw > 44:
        assert perm["setup_score"] > 44


def test_compute_session_trend_prefers_mss():
    st = mtf_bias.compute_session_trend(
        mss_5m_summary={"bias": "BEARISH"},
        regime={"regime": "RANGING", "regime_strength": 40},
        spot=23300,
        session_open=23550,
        symbol="NIFTY",
    )
    assert st["label"] == "BEARISH"
    assert "MSS" in st["detail"]
    assert st["session_pts"] == -250.0


def test_compute_session_trend_session_move_fallback():
    st = mtf_bias.compute_session_trend(
        mss_5m_summary={"bias": "NEUTRAL"},
        regime={"regime": "RANGING", "regime_strength": 30},
        spot=23300,
        session_open=23550,
        symbol="NIFTY",
    )
    assert st["label"] == "BEARISH"
    assert st["source"] == "session_move"


def test_h1_chop_session_override_pe_path(monkeypatch):
    monkeypatch.setenv("MTF_SESSION_TREND_OVERRIDE", "1")
    week = {"slope": "DESCENDING"}
    day = {"slope": "DESCENDING", "width": "NORMAL"}
    oi = {"context": "NEUTRAL", "near_support": False, "near_resist": False}
    h1 = {"trend": "CHOP", "structure": "MIXED"}
    m15 = {"state": "ALIGNED", "bias": "PE", "permitted_side": "PE"}
    micro = {"state": "MICRO_DOWN", "strength": 62}
    session = {"label": "BEARISH", "display": "Bearish ↓"}
    perm = mtf_bias.resolve_mtf_permission(
        spot=23300,
        week=week,
        day=day,
        oi=oi,
        h1=h1,
        m15=m15,
        micro=micro,
        session_trend=session,
    )
    assert perm["regime"] != "CHOP"
    assert perm["allowed_side"] == "PE"
    assert perm["setup_valid"] is True
    assert "session bearish" in perm["reason"].lower() or "swings mixed" in perm["reason"].lower()


def test_be_travel_waiting_not_valid_yet():
    week = {"slope": "DESCENDING"}
    day = {"slope": "DESCENDING", "width": "NORMAL"}
    oi = {"context": "NEUTRAL"}
    h1 = {"trend": "CHOP"}
    m15 = {"state": "ALIGNED", "bias": "PE", "permitted_side": "PE"}
    micro = {"state": "MICRO_DOWN", "strength": 50}
    be = {"upper_breakeven": 23555.0, "lower_breakeven": 23447.0}
    # Between BEs, approaching BE− (not yet outside)
    perm = mtf_bias.resolve_mtf_permission(
        spot=23490,
        week=week,
        day=day,
        oi=oi,
        h1=h1,
        m15=m15,
        micro=micro,
        breakeven=be,
    )
    assert perm["regime"] == "BE_TRAVEL"
    assert perm["setup_valid"] is False
    assert perm["waiting_for_micro"] is True
    assert perm["structure_side"] == "PE"
