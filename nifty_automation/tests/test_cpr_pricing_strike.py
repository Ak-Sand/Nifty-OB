"""CPR pricing strike select — cover premium target; ignore Gann."""

from __future__ import annotations

from gann import pricing_oracle as px
from gann import cockpit_view as cv


def _oc_row(strike: float, *, side: str, ltp: float, delta: float, oi: int = 10000):
    leg = {
        "last_price": ltp,
        "ltp": ltp,
        "oi": oi,
        "greeks": {"delta": delta if side == "CE" else -abs(delta), "gamma": 0.001},
        "implied_volatility": 0.15,
        "top_bid_price": ltp - 0.5,
        "top_ask_price": ltp + 0.5,
    }
    return {"ce": leg if side == "CE" else {"last_price": 1}, "pe": leg if side == "PE" else {"last_price": 1}}


def test_select_strike_covers_20pts_premium():
    spot = 22420.0
    oc = {}
    for k, d, ltp in (
        (22350, 0.35, 40.0),
        (22400, 0.48, 95.0),
        (22450, 0.55, 120.0),
        (22500, 0.62, 150.0),
    ):
        oc[k] = _oc_row(float(k), side="PE", ltp=ltp, delta=d, oi=50000 - abs(k - 22400))
    pick = px.select_strike_covering_premium(
        side="PE",
        spot=spot,
        index_pts=40.0,
        premium_target_pts=20.0,
        oc_data=oc,
        symbol="NIFTY",
        strike_step=50.0,
        premium_sl_pts=10.0,
    )
    assert pick["ok"] is True
    assert pick["strike"] in (22350, 22400, 22450, 22500)
    assert pick["ticket"]["available"] is True
    assert pick["expected_dp"] >= 17.0  # ~0.85 × 20


def test_select_strike_fails_when_none_cover():
    spot = 22420.0
    oc = {
        22400: _oc_row(22400.0, side="PE", ltp=80.0, delta=0.08, oi=1000),
    }
    pick = px.select_strike_covering_premium(
        side="PE",
        spot=spot,
        index_pts=20.0,
        premium_target_pts=25.0,
        oc_data=oc,
        symbol="NIFTY",
        strike_step=50.0,
    )
    assert pick["ok"] is False


def test_resolve_state_buy_only_on_place_ok():
    pkt = {
        "square_scalp": {"ok": True, "bubble_active": True, "premium_plan": {"entry": 100}},
        "move_bubble": {"active": True},
        "frozen_rulebook": {"place_ok": False, "entry_side": "PE", "lifecycle": {"place_ok": False, "side": "PE"}},
    }
    assert cv.resolve_state(pkt) != "BUY"


def test_resolve_state_buy_when_cpr_place_ok():
    pkt = {
        "live_confidence_pct": 70,
        "frozen_rulebook": {
            "place_ok": True,
            "entry_side": "PE",
            "lifecycle": {"place_ok": True, "side": "PE", "phase": "ENTRY_PE"},
        },
        "square_scalp": {"ok": False},
    }
    assert cv.resolve_state(pkt) == "BUY"


def test_resolve_state_place_ok_wins_over_abort():
    pkt = {
        "timing": "ABORT",
        "when_state": "WAIT",
        "live_confidence_pct": 70,
        "frozen_rulebook": {
            "place_ok": True,
            "entry_side": "CE",
            "lifecycle": {"place_ok": True, "side": "CE", "phase": "ENTRY_CE"},
        },
        "square_scalp": {"ok": False},
    }
    assert cv.resolve_state(pkt) == "BUY"
