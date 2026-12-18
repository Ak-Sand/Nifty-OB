"""Tests for signal orchestrator (A-Zone owns BUY permission)."""

from __future__ import annotations

import pytest

from gann import signal_orchestrator as orch
from gann import strike_ranker as _strike_ranker
from tests.test_strike_ranker import _oc


@pytest.fixture(autouse=True)
def _reset_and_rank_minutes(monkeypatch):
    orch.reset_symbol("SENSEX")
    orch.reset_symbol("NIFTY")

    _orig_rank = _strike_ranker.rank_strikes

    def _force_rank_minutes(**kwargs):
        """Keep strike ranking viable off-session (weekend / after hours)."""
        kwargs = dict(kwargs)
        kwargs["minutes_left"] = max(float(kwargs.get("minutes_left") or 0), 200.0)
        return _orig_rank(**kwargs)

    monkeypatch.setattr(orch.strike_ranker, "rank_strikes", _force_rank_minutes)
    yield


def _az(
    *,
    side="PE",
    setup_valid=True,
    buy_ok=False,
    phase="APPROACHING",
    reason="p_touch",
    ticket=None,
):
    return {
        "available": True,
        "enabled": True,
        "auto": True,
        "setup_valid": setup_valid,
        "buy_ok": buy_ok,
        "side": side if setup_valid else "",
        "allowed_side": side if setup_valid else "",
        "phase": phase,
        "phase_detail": {
            "phase": phase,
            "start_premium": phase in ("APPROACHING", "EDGE_TOUCH", "PULLBACK_OK", "EDGE_REJECT"),
            "side": side if setup_valid else "",
            "fibs": {},
        },
        "h1_trend": {"trend": "DOWN" if side == "PE" else "UP"},
        "reason": reason,
        "ticket": ticket,
        "probs": {
            "p_touch_upper": 0.6,
            "p_touch_lower": 0.7,
            "expected_index_pts": 120.0,
        },
        "range": {"frozen": True, "day_low": 24950, "day_high": 25050, "eq_50": 25000},
    }


def test_no_side_wait(monkeypatch):
    monkeypatch.setattr(orch.a_zone, "evaluate_a_zone", lambda **k: _az(side="", setup_valid=False, phase="NO_RANGE"))
    out = orch.evaluate(
        symbol="SENSEX",
        spot=25000,
        oc_data=_oc(),
        cpr_rules={"bias": "NO_TRADE", "stage": "NO_TRADE"},
        bar_time=100,
        bar_closed=True,
    )
    assert out["timing"] == "WAIT"
    assert out["best"] is None
    assert out.get("a_zone") is not None


def test_arms_with_a_zone_approach(monkeypatch):
    monkeypatch.setattr(orch.a_zone, "evaluate_a_zone", lambda **k: _az(side="PE", setup_valid=True, buy_ok=False))
    out = orch.evaluate(
        symbol="SENSEX",
        spot=25000,
        oc_data=_oc(25000, 50),
        cpr_rules={
            "bias": "PE",
            "stage": "CONTINUE_TREND",
            "location": "BELOW_BC",
            "path": "REJECT",
            "confirm": {"reclaim_or_reject": "REJECT", "scores": {"continue": 4}},
        },
        strike_round=50,
        bar_time=200,
        bar_closed=True,
    )
    assert out["side"] == "PE"
    assert out["best"] is not None
    assert out["timing"] in ("ARMED", "ENTER", "WAIT", "TRIGGERED")
    assert out["a_zone"]["phase"] == "APPROACHING"
    assert out["mtf_permission"]["regime"].startswith("A_ZONE_")


def test_a_zone_buy_ok_freezes_enter(monkeypatch):
    from gann.trade_strategy import premium_center

    seed = 100.0
    center = premium_center(seed)
    ticket = {
        "side": "PE",
        "strike": 25000,
        "entry": center,
        "target": 120.0,
        "center": center,
        "t1": 120.0,
        "sl_pts": 12.0,
        "sl_premium": center - 12,
        "target_pts": 20.0,
        "ltp": center,
        "fit": 1.0,
        "at_center": True,
        "satisfied": True,
    }
    monkeypatch.setattr(
        orch.a_zone,
        "evaluate_a_zone",
        lambda **k: _az(side="PE", setup_valid=True, buy_ok=True, phase="PULLBACK_OK", ticket=ticket),
    )
    monkeypatch.setenv("LIVE_CONF_MIN", "1")
    monkeypatch.setenv("A_ZONE_AUTO", "1")
    # Ranked OC LTP must sit on Gann center so bind keeps buy_ok
    oc = _oc(25000, 50)
    for row in oc.values():
        row["pe"]["last_price"] = center
        row["pe"]["top_bid_price"] = center - 0.5
        row["pe"]["top_ask_price"] = center + 0.5
        row["ce"]["last_price"] = center
        row["ce"]["top_bid_price"] = center - 0.5
        row["ce"]["top_ask_price"] = center + 0.5
    out = orch.evaluate(
        symbol="SENSEX",
        spot=25000,
        oc_data=oc,
        cpr_rules={
            "bias": "PE",
            "stage": "CONTINUE_TREND",
            "confirm": {"scores": {"continue": 4}},
            "breakeven": {"seed_pe_ltp": seed, "seed_ce_ltp": seed, "pe_ltp": seed, "ce_ltp": seed},
        },
        decision={"pe_ltp": seed, "ce_ltp": seed},
        strike_round=50,
        bar_time=210,
        bar_closed=True,
    )
    assert out["side"] == "PE"
    assert out["a_zone"]["buy_ok"] is True
    assert out["best"] is not None
    assert out["a_zone"]["ticket"]["strike"] == out["best"]["strike"]
    assert out["a_zone"].get("selected_strike") == out["best"]["strike"]
    assert out["timing"] in ("ENTER", "TRIGGERED", "ARMED")
    ck = out.get("cockpit") or {}
    assert ck.get("state") in ("BUY", "ARMED", "WAITING")


def test_sticky_strike_across_bars(monkeypatch):
    monkeypatch.setattr(orch.a_zone, "evaluate_a_zone", lambda **k: _az(side="PE"))
    cpr = {
        "bias": "PE",
        "stage": "CONTINUE_TREND",
        "path": "REJECT",
        "confirm": {"reclaim_or_reject": "REJECT", "scores": {"continue": 3}},
    }
    a = orch.evaluate(
        symbol="SENSEX",
        spot=25000,
        oc_data=_oc(),
        cpr_rules=cpr,
        strike_round=50,
        bar_time=300,
        bar_closed=True,
    )
    strike1 = a["best"]["strike"]
    b = orch.evaluate(
        symbol="SENSEX",
        spot=25005,
        oc_data=_oc(),
        cpr_rules=cpr,
        strike_round=50,
        bar_time=400,
        bar_closed=True,
    )
    assert b["best"]["strike"] == strike1


def test_sticky_unlocks_when_far_from_spot(monkeypatch):
    """22100 sticky must not survive when spot has moved to ~22600."""
    monkeypatch.setattr(orch.a_zone, "evaluate_a_zone", lambda **k: _az(side="PE"))
    cpr = {
        "bias": "PE",
        "stage": "CONTINUE_TREND",
        "path": "REJECT",
        "confirm": {"reclaim_or_reject": "REJECT", "scores": {"continue": 3}},
    }
    # Seed sticky at low spot
    a = orch.evaluate(
        symbol="NIFTY",
        spot=22100,
        oc_data=_oc(spot=22100),
        cpr_rules=cpr,
        strike_round=50,
        bar_time=900,
        bar_closed=True,
    )
    assert a["best"]["strike"] is not None
    # Spot jumps ~500 pts — sticky must unlock into ATM window
    b = orch.evaluate(
        symbol="NIFTY",
        spot=22650,
        oc_data=_oc(spot=22650),
        cpr_rules=cpr,
        strike_round=50,
        bar_time=1000,
        bar_closed=True,
    )
    assert abs(b["best"]["strike"] - 22650) <= 5 * 50 + 1
    assert abs(b["best"]["strike"] - a["best"]["strike"]) > 100 or abs(b["best"]["strike"] - 22650) <= 100


def test_azone_shift_noted_and_resets_bubble(monkeypatch):
    calls = {"n": 0}

    def fake_az(**k):
        calls["n"] += 1
        base = _az(side="PE", setup_valid=True, phase="EDGE_TOUCH")
        if calls["n"] == 1:
            base["active_zone"] = {"id": 2, "low": 22700, "high": 22780, "height": 80}
        else:
            base["active_zone"] = {"id": 1, "low": 22609, "high": 22689, "height": 80}
            base["support_zone"] = {"id": 0, "low": 22498, "high": 22578}
        return base

    monkeypatch.setattr(orch.a_zone, "evaluate_a_zone", fake_az)
    cpr = {"bias": "PE", "stage": "RANGE_EDGE", "confirm": {"scores": {"continue": 3}}
    }
    orch.evaluate(symbol="NIFTY", spot=22740, oc_data=_oc(spot=22740), cpr_rules=cpr, bar_time=1100, bar_closed=True)
    # Plant an open bubble on session
    sess = orch._session("NIFTY")
    sess["move_bubble"] = {"id": "x", "side": "PE", "status": "ACTIVE", "opened_at": 1, "validate_until": 9e12}
    out = orch.evaluate(symbol="NIFTY", spot=22640, oc_data=_oc(spot=22640), cpr_rules=cpr, bar_time=1200, bar_closed=True)
    assert out.get("azone_shift")
    assert out["azone_shift"]["direction"] == "DOWN"
    assert out["azone_shift"]["to_id"] == 1
    ck = out.get("cockpit") or {}
    assert ck.get("azone_shift", {}).get("direction") == "DOWN"


def test_idempotent_same_bar(monkeypatch):
    monkeypatch.setattr(orch.a_zone, "evaluate_a_zone", lambda **k: _az(side="CE"))
    cpr = {"bias": "CE", "stage": "RANGE_EDGE", "confirm": {"scores": {"continue": 3}}}
    a = orch.evaluate(
        symbol="NIFTY",
        spot=25000,
        oc_data=_oc(),
        cpr_rules=cpr,
        bar_time=500,
        bar_closed=True,
    )
    b = orch.evaluate(
        symbol="NIFTY",
        spot=25000,
        oc_data=_oc(),
        cpr_rules=cpr,
        bar_time=500,
        bar_closed=True,
    )
    assert a["bar_time"] == b["bar_time"]
    assert a["when_state"] == b["when_state"]
    assert "insight" in b
    assert b["insight"]["headline"]
    assert "a_zone" in b


def test_mid_bar_a_zone_side_refresh(monkeypatch):
    """Same bar: when A-Zone gains a side, packet refreshes (not stuck empty)."""
    calls = {"n": 0}

    def fake_az(**k):
        calls["n"] += 1
        if calls["n"] == 1:
            return _az(side="", setup_valid=False, phase="NO_RANGE")
        return _az(side="CE", setup_valid=True, phase="APPROACHING")

    monkeypatch.setattr(orch.a_zone, "evaluate_a_zone", fake_az)
    orch.evaluate(
        symbol="NIFTY",
        spot=23800,
        oc_data=_oc(23800, 50),
        cpr_rules={"bias": "NO_TRADE", "stage": "NO_TRADE"},
        bar_time=900,
        bar_closed=True,
    )
    out = orch.evaluate(
        symbol="NIFTY",
        spot=23800,
        oc_data=_oc(23800, 50),
        cpr_rules={"bias": "CE", "stage": "CONTINUE_TREND", "confirm": {"scores": {"continue": 3}}},
        strike_round=50,
        bar_time=900,
        bar_closed=True,
    )
    assert out["side"] == "CE"
    assert out["best"] is not None
    assert "cockpit" in out
    assert out["cockpit"]["state"] in ("WAITING", "NO_TRADE", "BUY", "ARMED")
    assert "a_zone" in out


def test_mtf_no_longer_gates_buy(monkeypatch):
    """MTF CHOP / sweep permission must not override A-Zone side."""
    monkeypatch.setattr(
        orch.a_zone,
        "evaluate_a_zone",
        lambda **k: _az(side="CE", setup_valid=True, buy_ok=False, phase="APPROACHING"),
    )
    mtf = {
        "available": True,
        "permission": {
            "setup_valid": False,
            "allowed_side": "",
            "regime": "CHOP",
            "reason": "sweep chop",
            "setup_score": 20,
        },
    }
    out = orch.evaluate(
        symbol="NIFTY",
        spot=23751,
        oc_data=_oc(23750, 50),
        cpr_rules={
            "bias": "CE",
            "stage": "SWEEP_REVERSAL",
            "path": "RECLAIM",
            "confirm": {"reclaim_or_reject": "RECLAIM", "scores": {"sweep": 4}},
        },
        strike_round=50,
        bar_time=1000,
        bar_closed=True,
        mtf=mtf,
    )
    assert out["side"] == "CE"
    assert out["mtf_permission"]["regime"].startswith("A_ZONE_")
    assert out["cockpit"]["state"] in ("WAITING", "ARMED", "BUY", "NO_TRADE")


def test_a_zone_invalid_is_tracked(monkeypatch):
    monkeypatch.setattr(
        orch.a_zone,
        "evaluate_a_zone",
        lambda **k: _az(side="", setup_valid=False, phase="INVALID", reason="failed_through_060"),
    )
    out = orch.evaluate(
        symbol="NIFTY",
        spot=23751,
        oc_data=_oc(23750, 50),
        cpr_rules={"bias": "CE", "stage": "SWEEP_REVERSAL"},
        bar_time=1100,
        bar_closed=True,
    )
    assert out["a_zone"]["phase"] == "INVALID"


def test_open_position_forces_cockpit_in_trade(monkeypatch):
    monkeypatch.setattr(orch.a_zone, "evaluate_a_zone", lambda **k: _az(side="CE"))
    out = orch.evaluate(
        symbol="NIFTY",
        spot=23800,
        oc_data=_oc(23800, 50),
        cpr_rules={
            "bias": "CE",
            "stage": "CONTINUE_TREND",
            "path": "HOLD",
            "event_level": "S1",
            "event_price": 23780,
            "confirm": {"scores": {"continue": 3}},
        },
        strike_round=50,
        bar_time=1200,
        bar_closed=True,
        has_open_position=True,
        open_position={
            "id": 1,
            "symbol": "NIFTY",
            "option_type": "CE",
            "strike": 23800,
            "entry_ltp": 100,
            "current_ltp": 110,
            "lot_size": 65,
            "num_lots": 1,
            "status": "OPEN",
        },
    )
    assert out["cockpit"]["state"] == "IN_TRADE"
    assert out["has_open_position"] is True
