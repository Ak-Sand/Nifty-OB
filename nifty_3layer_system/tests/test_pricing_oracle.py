"""Unit tests for pricing-native ticket oracle."""

from __future__ import annotations

from gann import pricing_oracle as po


def test_expected_premium_move_linear_and_gamma():
    linear = po.expected_premium_move(need_pts=40, delta=0.5, gamma=0.0)
    assert linear == 20.0
    with_g = po.expected_premium_move(need_pts=40, delta=0.5, gamma=0.001)
    assert with_g > linear
    assert with_g == round(20.0 + 0.5 * 0.001 * 1600, 2)


def test_black_scholes_atm_positive():
    ce = po.black_scholes_premium(spot=24500, strike=24500, iv=0.14, t_years=7 / 365, side="CE")
    pe = po.black_scholes_premium(spot=24500, strike=24500, iv=0.14, t_years=7 / 365, side="PE")
    assert ce > 20
    assert pe > 20


def test_richness_near_ask_is_rich():
    tag, score, reason = po.richness_tag(ltp=105, bid=100, ask=106)
    assert tag == "RICH"
    assert reason == "near_ask"


def test_richness_near_bid_is_cheap():
    tag, _, reason = po.richness_tag(ltp=100.5, bid=100, ask=106)
    assert tag == "CHEAP"
    assert reason == "near_bid"


def test_build_ticket_levels_and_soft_thin():
    t = po.build_ticket(
        ltp=100,
        need_pts=10,
        delta=0.4,
        gamma=0.0,
        side="CE",
        strike=24500,
        spot=24500,
        bid=99,
        ask=101,
        atr_1m=8,
        room_pts=40,
    )
    assert t["engine"] == "pricing_native"
    assert t["entry"] == 100.0  # mid
    assert t["expected_dp"] < po.min_expected_dp()  # 10*0.4 - slip
    assert t["soft"]["thin_runway"] is True
    assert t["blocks_entry"] is True
    assert t["available"] is False
    assert t["target"] > t["entry"]
    assert t["sl"] < t["entry"]
    assert t["t1"] < t["target"]
    assert "thin_runway" in " ".join(t["alerts"])
    assert "BLOCKED" in t["commentary"]


def test_build_ticket_healthy_runway():
    t = po.build_ticket(
        ltp=120,
        need_pts=50,
        delta=0.5,
        gamma=0.0008,
        side="PE",
        strike=24400,
        spot=24500,
        bid=119,
        ask=121,
        atr_1m=10,
        room_pts=80,
        iv=0.15,
        dte_days=3,
    )
    assert t["available"] is True
    assert t["blocks_entry"] is False
    assert t["expected_dp"] >= po.min_expected_dp()
    assert t["soft"]["thin_runway"] is False
    assert t["rr"] > 0
    assert t["richness"] in ("CHEAP", "FAIR", "RICH")
    plan = po.attach_to_plan(t)
    assert plan["engine"] == "pricing_native"
    assert plan["entry"] == t["entry"]
    assert plan["sl_source"] == "pricing_oracle"


def test_resolve_need_pts_magnet_preferred():
    need = po.resolve_need_pts(
        spot=24500,
        locked_magnet={"price": 24580},
        room_pts=30,
        m1_required_pts=40,
        bub_need_pts=25,
        side="CE",
    )
    assert need == 80.0


def test_resolve_need_pts_tiny_magnet_falls_back_to_m1():
    """Spot on magnet (~3 pts) must not produce junk ΔP — use m1/room instead."""
    need = po.resolve_need_pts(
        spot=22686,
        locked_magnet={"price": 22689.55},
        room_pts=0,
        m1_required_pts=40,
        bub_need_pts=0,
        side="CE",
    )
    assert need == 40.0


def test_resolve_need_pts_falls_back_to_room():
    need = po.resolve_need_pts(
        spot=24500,
        locked_magnet=None,
        room_pts=55,
        m1_required_pts=0,
        bub_need_pts=0,
        side="CE",
    )
    assert need == 55.0


def test_tiny_need_never_available_as_trade():
    """The 58→59 class ticket must be unavailable."""
    t = po.build_ticket(
        ltp=58.15,
        need_pts=3.25,
        delta=0.41,
        gamma=0.00275,
        side="CE",
        strike=22650,
        spot=22680,
        atr_1m=5,
        room_pts=10,
    )
    assert t["expected_dp"] < 2.0
    assert t["available"] is False
    assert t["blocks_entry"] is True
    assert t["soft"]["thin_runway"] is True


def test_ticket_engine_env(monkeypatch):
    monkeypatch.delenv("ACTIVE_SETUP_ENGINE", raising=False)
    monkeypatch.setenv("TICKET_ENGINE", "gann_square")
    assert po.ticket_engine() == "gann_square"
    monkeypatch.setenv("TICKET_ENGINE", "pricing_native")
    assert po.ticket_engine() == "pricing_native"
    monkeypatch.delenv("TICKET_ENGINE", raising=False)
    monkeypatch.setenv("ACTIVE_SETUP_ENGINE", "pricing_native")
    assert po.ticket_engine() == "pricing_native"
    monkeypatch.setenv("ACTIVE_SETUP_ENGINE", "gann_square")
    assert po.ticket_engine() == "gann_square"
