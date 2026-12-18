"""CPR desk — relationships, ATR phase, eligibility, playbooks, conviction."""

from __future__ import annotations

from gann.cpr_desk import (
    atr_phase_ratio,
    breakout_trigger,
    build_cpr_desk,
    classify_cpr_relationship,
    classify_oi_action,
    evaluate_premium_eligibility,
    multi_cpr_game_plan,
    pick_playbook,
    soft_conviction,
    virgin_cpr,
    wilder_atr,
)


def test_five_relationships():
    prior = {"bc": 100, "tc": 110, "pivot": 105}
    assert classify_cpr_relationship({"bc": 112, "tc": 120, "pivot": 116}, prior) == "HIGHER_VALUE"
    assert classify_cpr_relationship({"bc": 80, "tc": 90, "pivot": 85}, prior) == "LOWER_VALUE"
    assert classify_cpr_relationship({"bc": 102, "tc": 108, "pivot": 105}, prior) == "INSIDE_VALUE"
    assert classify_cpr_relationship({"bc": 90, "tc": 120, "pivot": 105}, prior) == "OUTSIDE_VALUE"
    assert classify_cpr_relationship({"bc": 105, "tc": 115, "pivot": 110}, prior) == "OVERLAPPING"


def test_atr_phase_contraction_expansion():
    r, ph = atr_phase_ratio(86, 100)
    assert ph == "Contraction"
    assert abs(r - 0.86) < 1e-6
    r2, ph2 = atr_phase_ratio(112, 100)
    assert ph2 == "Expansion"
    _, ph3 = atr_phase_ratio(100, 100)
    assert ph3 == "Stable"


def test_wilder_atr_basic():
    bars = []
    px = 100.0
    for i in range(20):
        bars.append({"high": px + 2, "low": px - 2, "close": px + (0.1 if i % 2 == 0 else -0.1)})
        px += 0.5
    atr = wilder_atr(bars, 14)
    assert atr > 0


def test_multi_cpr_game_plans():
    daily = {"tc": 100, "bc": 90, "pivot": 95, "r1": 110, "s1": 80}
    weekly = {"tc": 105, "bc": 85, "pivot": 95}
    up = multi_cpr_game_plan(spot=106, daily_cpr=daily, weekly_cpr=weekly, relationship="HIGHER_VALUE")
    assert up["game_plan"] == "Strong uptrend"
    assert up["prefer_side"] == "CE"
    relief = multi_cpr_game_plan(spot=106, daily_cpr=daily, weekly_cpr={"tc": 120, "bc": 110}, relationship="")
    # above daily, below weekly
    assert relief["game_plan"] == "Relief bounce"
    down = multi_cpr_game_plan(spot=85, daily_cpr=daily, weekly_cpr={"tc": 88, "bc": 70}, relationship="LOWER_VALUE")
    assert down["game_plan"] == "Strong downtrend"
    assert down["prefer_side"] == "PE"


def test_narrow_contraction_playbook_breakout():
    pb = pick_playbook(
        width_class="NARROW",
        atr_phase="Contraction",
        relationship="INSIDE_VALUE",
        spot=100,
        daily_cpr={"tc": 101, "bc": 99, "r1": 110, "s1": 90},
    )
    assert pb["playbook"] == "Breakout"
    assert "release" in (pb.get("plain") or "").lower() or "coiled" in (pb.get("plain") or "").lower()


def test_eligibility_blocks_coiled_contraction():
    elig = evaluate_premium_eligibility(
        atr_day=50,
        atr_ratio_day=0.86,
        atr_15m=8,
        cpr_room=80,
        delta=0.5,
        atr_phase="Contraction",
        width_class="NARROW",
        relationship="INSIDE_VALUE",
        game_plan="Inside chop",
    )
    assert elig["ok"] is False
    assert elig["target_premium_cap"] == 0


def test_eligibility_yes_with_fuel():
    elig = evaluate_premium_eligibility(
        atr_day=100,
        atr_ratio_day=1.1,
        atr_15m=12,
        cpr_room=80,
        delta=0.5,
        atr_phase="Expansion",
        width_class="NORMAL",
        relationship="HIGHER_VALUE",
        game_plan="Strong uptrend",
        minutes_since_open=120,
    )
    assert elig["ok"] is True
    assert elig["target_premium_cap"] == 20
    assert elig.get("min_index_room") == 40


def test_eligibility_exhausted_no_15_cap():
    elig = evaluate_premium_eligibility(
        atr_day=80,
        atr_ratio_day=1.0,
        atr_15m=10,
        cpr_room=60,
        delta=0.5,
        atr_phase="Stable",
        width_class="NORMAL",
        relationship="LOWER_VALUE",
        game_plan="Strong downtrend",
        minutes_since_open=200,
        day_range=90.0,  # ≥ 1.0×ATR
    )
    assert elig["ok"] is False
    assert elig["target_premium_cap"] == 0
    assert elig.get("day_exhausted") is True


def test_oi_action_four_ways():
    assert classify_oi_action(price_change=10, oi_change=100) == "Long Buildup"
    assert classify_oi_action(price_change=-10, oi_change=100) == "Short Buildup"
    assert classify_oi_action(price_change=-10, oi_change=-50) == "Long Unwinding"
    assert classify_oi_action(price_change=10, oi_change=-50) == "Short Covering"


def test_soft_conviction_vwap_oi():
    strong = soft_conviction(
        spot=101, vwap=100, oi_action="Long Buildup", prefer_side="CE", pe_oi_change=500, ce_oi_change=10,
    )
    assert strong["conviction"] == "strong"
    weak = soft_conviction(
        spot=99, vwap=100, oi_action="Short Buildup", prefer_side="CE",
    )
    assert weak["damp"] is True


def test_breakout_trigger_needs_close_and_energy():
    daily = {"tc": 100, "bc": 90}
    m15 = [{"close": 101, "high": 102, "low": 99}]
    ok, side, _ = breakout_trigger(
        m15_bars=m15, daily_cpr=daily, prefer_side="CE",
        m5_climax={"uptick": True, "ratio": 1.3},
    )
    assert ok and side == "CE"
    ok2, _, det = breakout_trigger(
        m15_bars=m15, daily_cpr=daily, prefer_side="CE",
        m5_climax={"uptick": False, "ratio": 1.0},
    )
    assert not ok2
    assert "uptick" in det.lower() or "atr" in det.lower()


def test_virgin_and_build_desk():
    cpr = {"bc": 100, "tc": 110, "pivot": 105, "width_pct": 0.05, "r1": 120, "s1": 90}
    assert virgin_cpr(cpr, session_high=99, session_low=95) is True
    assert virgin_cpr(cpr, session_high=105, session_low=102) is False
    desk = build_cpr_desk(
        spot=112,
        daily_cpr=cpr,
        weekly_cpr={"bc": 95, "tc": 115, "pivot": 105, "width_pct": 0.2},
        prior_daily_cpr={"bc": 90, "tc": 98, "pivot": 94},
        day_slope="ASCENDING",
        atr_day_override={"atr": 80, "atr_prior": 70, "ratio": 1.14, "phase": "Expansion", "available": True},
        cpr_room=60,
        minutes_since_open=100,
        vwap=110,
        max_pain=108,
        pe_oi_change=1000,
        ce_oi_change=100,
        price_change=5,
    )
    assert desk["available"]
    assert desk["relationship"] == "HIGHER_VALUE"
    assert desk["game_plan"] == "Strong uptrend"
    assert desk["daily"]["atr_phase"].startswith("Expansion")
    assert "premium_eligibility" in desk
    assert desk["conviction"]["vwap_side"] == "CE"


def test_lock_freezes_premium_mark_only():
    from gann import cpr_fvg_lock

    lock = {
        "active": True,
        "side": "CE",
        "playbook": "Magnet",
        "premium_ticket": {"entry": 50.0, "target": 70.0, "sl": 40.0, "mark": 50.0, "frozen": True},
        "fvg": {"side": "CE"},
    }
    packet = {
        "pricing_ticket": {"entry": 55.0, "target": 80.0, "sl": 30.0, "mark": 56.0},
        "best": {"premium": 56.5, "ltp": 56.5},
    }
    refreshed = cpr_fvg_lock.refresh_lock_mark(lock, packet)
    prem = refreshed["premium_ticket"]
    assert prem["entry"] == 50.0
    assert prem["target"] == 70.0
    assert prem["sl"] == 40.0
    assert prem["mark"] == 56.5
