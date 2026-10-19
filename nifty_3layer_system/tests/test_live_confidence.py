"""Tests for regime-aware live confidence blend + multipliers."""

from __future__ import annotations

import pytest

from gann.live_confidence import (
    attach_live_confidence,
    compute_live_confidence,
    live_conf_min,
    sanitize_market_regime,
)


def _pkt(
    *,
    ranker=0.70,
    setup=70,
    side="CE",
    mtf_regime="WITH_TREND",
    session_label="",
    det_regime="",
    det_strength=0,
    micro_state="MICRO_UP",
):
    return {
        "side": side,
        "setup_score": setup,
        "best": {
            "side": side,
            "p_target_before_sl_est": ranker,
            "p_target_mid_est": ranker,
        },
        "mtf_permission": {"regime": mtf_regime, "setup_score": setup},
        "mtf": {
            "session_trend": {"label": session_label} if session_label else {},
            "permission": {"regime": mtf_regime, "setup_score": setup},
        },
        "micro": {"state": micro_state},
        "market_regime": {
            "regime": det_regime,
            "regime_strength": det_strength,
        }
        if det_regime
        else {},
    }


def test_blend_ranker_and_setup():
    out = compute_live_confidence(_pkt(ranker=0.80, setup=60, micro_state="", mtf_regime="DAY_LEAD"))
    # base = 0.55*80 + 0.45*60 = 44+27 = 71; no mults → 71
    assert out["blend"] == "ranker+setup"
    assert out["base_pct"] == pytest.approx(71.0)
    assert out["live_confidence_pct"] == 71
    assert out["regime_mult"] == 1.0


def test_setup_only_fallback():
    pkt = _pkt(setup=65, mtf_regime="DAY_LEAD", micro_state="")
    pkt["best"] = {"side": "CE"}
    out = compute_live_confidence(pkt)
    assert out["blend"] == "setup"
    assert out["live_confidence_pct"] == 65


def test_chop_cuts_confidence():
    out = compute_live_confidence(
        _pkt(ranker=0.80, setup=80, mtf_regime="CHOP", micro_state=""),
    )
    assert out["regime_mult"] == pytest.approx(0.55)
    assert out["live_confidence_pct"] == round(80 * 0.55)  # 44
    assert any("chop" in f for f in out["factors"])


def test_ranging_detector_cuts():
    out = compute_live_confidence(
        _pkt(
            ranker=0.70,
            setup=70,
            mtf_regime="DAY_LEAD",
            micro_state="",
            det_regime="RANGING",
        ),
    )
    assert out["regime_mult"] == pytest.approx(0.70)
    assert out["live_confidence_pct"] == round(70 * 0.70)


def test_trending_aligned_boost():
    out = compute_live_confidence(
        _pkt(
            ranker=0.70,
            setup=70,
            side="CE",
            mtf_regime="DAY_LEAD",
            micro_state="",
            session_label="BULLISH",
            det_regime="TRENDING_UP",
            det_strength=60,
        ),
    )
    assert out["regime_mult"] == pytest.approx(1.10)
    assert out["live_confidence_pct"] == round(70 * 1.10)


def test_session_conflict_cuts():
    out = compute_live_confidence(
        _pkt(
            ranker=0.70,
            setup=70,
            side="CE",
            mtf_regime="DAY_LEAD",
            micro_state="",
            session_label="BEARISH",
        ),
    )
    assert out["regime_mult"] == pytest.approx(0.75)
    assert out["live_confidence_pct"] == round(70 * 0.75)


def test_with_trend_micro_boost():
    out = compute_live_confidence(
        _pkt(
            ranker=0.70,
            setup=70,
            side="CE",
            mtf_regime="WITH_TREND",
            micro_state="MICRO_UP",
        ),
    )
    assert out["regime_mult"] == pytest.approx(1.05)
    assert out["live_confidence_pct"] == round(70 * 1.05)


def test_missing_session_no_penalty():
    out = compute_live_confidence(
        _pkt(ranker=0.70, setup=70, mtf_regime="DAY_LEAD", micro_state="", session_label=""),
    )
    assert out["regime_mult"] == 1.0
    assert out["live_confidence_pct"] == 70


def test_sanitize_market_regime_strips_numpy():
    import numpy as np

    raw = {
        "regime": "SQUEEZE",
        "regime_strength": 70,
        "adx": np.float64(22.5),
        "should_trade": np.False_,
        "is_squeeze": np.True_,
        "price_change_pct": np.float64(1.2),
        "vol_profile": {"up_vol_ratio": np.float64(0.5)},
        "regime_note": "wait",
    }
    out = sanitize_market_regime(raw)
    assert out == {
        "regime": "SQUEEZE",
        "regime_strength": 70.0,
        "adx": 22.5,
        "should_trade": False,
        "is_squeeze": True,
        "regime_note": "wait",
    }
    assert "vol_profile" not in out
    assert type(out["should_trade"]) is bool
    assert type(out["is_squeeze"]) is bool


def test_attach_sanitizes_regime_on_packet():
    import numpy as np

    pkt = _pkt(ranker=0.65, setup=65, mtf_regime="DAY_LEAD", micro_state="")
    attach_live_confidence(
        pkt,
        market_regime={
            "regime": "SQUEEZE",
            "regime_strength": 40,
            "is_squeeze": np.True_,
            "should_trade": np.False_,
        },
    )
    assert pkt["market_regime"]["is_squeeze"] is True
    assert type(pkt["market_regime"]["is_squeeze"]) is bool
    assert pkt["live_confidence_pct"] == round(65 * 0.70)


def test_live_conf_min_env(monkeypatch):
    monkeypatch.setenv("LIVE_CONF_MIN", "55")
    assert live_conf_min() == 55.0
    out = compute_live_confidence(_pkt(ranker=0.60, setup=60, mtf_regime="DAY_LEAD", micro_state=""))
    assert out["passes_floor"] is True
    assert out["min_floor"] == 55.0
