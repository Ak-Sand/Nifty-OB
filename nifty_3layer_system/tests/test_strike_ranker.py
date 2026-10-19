"""Tests for strike_ranker WHERE engine."""

from __future__ import annotations

from gann.strike_ranker import (
    expected_move_pts,
    fit_label,
    rank_strikes,
    required_index_move,
)


def _oc(spot=25000.0, step=50.0):
    """Synthetic chain with delta sloping away from ATM."""
    data = {}
    atm = round(spot / step) * step
    for i in range(-6, 7):
        k = atm + i * step
        # CE delta ~ 0.5 at ATM, lower OTM
        ce_d = max(0.08, 0.55 - abs(i) * 0.07)
        pe_d = -max(0.08, 0.55 - abs(i) * 0.07)
        dist = abs(i)
        ce_px = max(20.0, 180.0 - dist * 22)
        pe_px = max(20.0, 180.0 - dist * 22)
        data[str(k)] = {
            "ce": {
                "last_price": ce_px,
                "implied_volatility": 14.0,
                "oi": 50000 - dist * 3000,
                "volume": 2000,
                "top_bid_price": ce_px - 0.5,
                "top_ask_price": ce_px + 0.5,
                "greeks": {"delta": ce_d, "gamma": 0.0008},
            },
            "pe": {
                "last_price": pe_px,
                "implied_volatility": 14.0,
                "oi": 48000 - dist * 2500,
                "volume": 1800,
                "top_bid_price": pe_px - 0.5,
                "top_ask_price": pe_px + 0.5,
                "greeks": {"delta": pe_d, "gamma": 0.0008},
            },
        }
    return data


def test_expected_move_positive():
    em = expected_move_pts(25000, 0.14, minutes_left=180)
    assert em["points"] > 0
    assert em["range_high"] > em["spot"]


def test_required_move_delta_only():
    x = required_index_move(22.5, 0.45, 0.0)
    assert abs(x - 22.5 / 0.45) < 1e-6


def test_required_move_with_gamma():
    x = required_index_move(45.0, 0.4, 0.001)
    assert x > 0
    assert x < 45.0 / 0.4  # gamma helps → less index move


def test_fit_labels():
    assert fit_label(0.4) == "Easy"
    assert fit_label(0.7) == "OK"
    assert fit_label(1.0) == "Hard"


def test_rank_pe_returns_top3():
    out = rank_strikes(
        symbol="SENSEX",
        spot=25000,
        side="PE",
        oc_data=_oc(25000, 50),
        strike_round=50,
        minutes_left=200,
    )
    assert out["available"] is True
    assert out["side"] == "PE"
    assert len(out["top"]) >= 1
    assert out["target_lo"] == 40
    assert out["top"][0]["fit"] in ("Easy", "OK", "Hard")
    assert "p_target_lo_est" in out["top"][0]
    assert "p_target_hi_est" in out["top"][0]


def test_rank_rejects_bad_side():
    out = rank_strikes(symbol="NIFTY", spot=25000, side="XX", oc_data=_oc())
    assert out["available"] is False


def test_rank_nifty_band():
    out = rank_strikes(
        symbol="NIFTY",
        spot=25000,
        side="CE",
        oc_data=_oc(),
        minutes_left=200,
    )
    assert out["target_lo"] == 20
    assert out["target_hi"] == 25
