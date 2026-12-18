"""Guards against the PE-default / tight-SL / SL-reentry failure mode."""

from __future__ import annotations

from gann.order_block import _resolve_scalp_bias, _scalp_premium_plan
from gann import scalp_journal
from gann.trade_intelligence import evaluate_trade_intelligence, reset_state

from tests.test_trade_intelligence import _decision, _kwargs


def test_expanding_ce_overrides_ce_oi_pe_bias():
    bias, why = _resolve_scalp_bias(
        blocks=[],
        scalp_index_max=55.0,
        market={
            "day_change_pct": -0.18,
            "total_ce_oi": 2_000_000,
            "total_pe_oi": 1_000_000,
            "ce_short_chg_pct": 6.0,
            "pe_short_chg_pct": -18.0,
            "is_expiry_day": True,
        },
        ce_ltp=40.0,
        pe_ltp=28.0,
        be={},
    )
    assert bias == "UP"
    assert "override" in why.lower() or "crushing" in why.lower()


def test_premium_plan_does_not_use_five_rupee_stop():
    plan = _scalp_premium_plan("PE", 25.45, 20.0, 50.0, strike=24200, expiry="")
    assert plan["entry"] == 25.45
    assert plan["entry"] - plan["sl"] >= 7.99
    assert plan["t1"] - plan["entry"] <= 12.0


def test_sl_cooldown_blocks_same_strike(monkeypatch):
    reset_state("NIFTY")
    monkeypatch.setattr(scalp_journal, "recently_stopped_out", lambda *a, **k: True)
    result = evaluate_trade_intelligence(**_kwargs(spot=90, decision=_decision("PE")))
    assert result["lifecycle"] == "NO_TRADE"
    assert result["action"] == "WAIT"
    assert "stopped out" in result["headline"]
