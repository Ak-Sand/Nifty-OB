"""Tests for cockpit BUY → auto 1-lot helpers (prob gate + durable dedupe)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gann import auto_live_entry as ale


@pytest.fixture(autouse=True)
def _reset(tmp_path, monkeypatch):
    fired = tmp_path / "auto_cockpit_fired.json"
    monkeypatch.setenv("AUTO_LIVE_FIRED_PATH", str(fired))
    monkeypatch.setenv("AUTO_LIVE_MIN_PROB", "60")
    monkeypatch.setenv("AUTO_LIVE_MIN_SETUP", "55")
    ale.reset_for_tests(fired_path=str(fired))
    yield
    ale.reset_for_tests(fired_path=str(fired))


def _buy_pkt(
    *,
    prob=0.70,
    setup=70,
    bar_time=42,
    side="PE",
    strike=23400,
    state="BUY",
    live_conf=None,
    regime_mult=1.0,
    place_ok=True,
    entry=50.0,
    target=72.5,
    sl=36.5,
):
    """CPR pilot packet: place_ok + FVG lock (fire when mark at entry)."""
    conf_pct = int(live_conf) if live_conf is not None else int(round(prob * 100))
    life = {
        "phase": f"ENTRY_{side}",
        "side": side,
        "place_ok": place_ok,
        "path": "BREAK",
        "trend_15m": "DOWN" if side == "PE" else "UP",
        "status_line": f"Start — BUY {side}" if place_ok else "Wait",
        "fvg": {"side": side, "gap_lo": 1.0, "gap_hi": 2.0, "bar_time": bar_time},
        "ticket": {
            "ok": True,
            "index_pts": 40.0,
            "premium_target_pts": 20.0,
            "premium_sl_pts": 13.5,
            "entry_index": 23400.0,
        },
    }
    cpr_pricing = {
        "ok": True,
        "available": True,
        "side": side,
        "strike": strike,
        "ticket": {
            "available": True,
            "blocks_entry": False,
            "entry": entry,
            "target": target,
            "t1": entry + 13.0,
            "sl": sl,
            "mark": entry,
            "target_pts": max(0.0, target - entry),
            "sl_pts": max(0.0, entry - sl),
            "side": side,
            "strike": strike,
            "rr": 1.5,
            "setup_label": "CPR + pricing strike",
        },
    }
    fvg_lock = {
        "active": True,
        "side": side,
        "entry": entry,
        "target": target,
        "sl": sl,
        "strike": strike,
        "mark": entry,
        "premium_ticket": {
            "entry": entry,
            "target": target,
            "sl": sl,
            "t1": entry + 13.0,
            "mark": entry,
            "strike": strike,
            "side": side,
            "target_pts": max(0.0, target - entry),
            "sl_pts": max(0.0, entry - sl),
            "rr": 1.5,
        },
    }
    return {
        "available": True,
        "symbol": "NIFTY",
        "spot": 23420.0,
        "bar_time": bar_time,
        "setup_score": setup,
        "side": side,
        "live_confidence_pct": conf_pct,
        "live_confidence": {
            "live_confidence_pct": conf_pct,
            "regime_mult": regime_mult,
            "base_pct": conf_pct,
        },
        "best": {
            "strike": strike,
            "side": side,
            "premium": entry,
            "p_target_before_sl_est": prob,
            "p_target_mid_est": prob,
            "confidence": "High",
        },
        "frozen_rulebook": {
            "place_ok": place_ok,
            "entry_side": side,
            "lifecycle": life,
            "index_ticket": life["ticket"],
        },
        "level_lifecycle": life,
        "pricing_ticket": dict(cpr_pricing["ticket"]),
        "cpr_fvg_lock": fvg_lock,
        "cockpit": {
            "state": state,
            "symbol": "NIFTY",
            "spot": 23420.0,
            "setup_score": setup,
            "confidence_pct": conf_pct,
            "regime_mult": regime_mult,
            "candidate": {"strike": strike, "side": side, "premium": entry},
            "ticket": {
                "entry": entry,
                "target": target,
                "sl": sl,
                "target_pts": max(0.0, target - entry),
                "sl_pts": max(0.0, entry - sl),
                "lot_size": 65,
                "prob_target_pct": int(prob * 100),
            },
            "frozen_rulebook": {
                "place_ok": place_ok,
                "entry_side": side,
                "lifecycle": life,
                "index_ticket": life["ticket"],
            },
            "level_lifecycle": life,
            "cpr_pricing": cpr_pricing,
            "cpr_fvg_lock": fvg_lock,
        },
        "cpr_pricing": cpr_pricing,
    }


def test_ticket_pts_nifty_defaults():
    t_pts, sl_pts = ale.ticket_pts("NIFTY", {})
    assert t_pts == 22.5
    assert sl_pts == 13.5


def test_ticket_pts_sensex_defaults():
    t_pts, sl_pts = ale.ticket_pts("SENSEX", {})
    assert t_pts == 45.0
    assert sl_pts == 27.0


def test_risk_levels_from_fill_rr():
    levels = ale.risk_levels_from_fill(100.0, symbol="NIFTY")
    assert levels["sl"] == 86.5
    assert levels["target"] == 122.5
    assert levels["rr"] == pytest.approx(1.67, abs=0.01)


def test_risk_levels_prefer_gann_ticket_absolute():
    levels = ale.risk_levels_from_fill(
        101.0,
        symbol="NIFTY",
        ticket={"entry": 100.0, "sl": 81.0, "target": 121.0, "sl_pts": 13.5, "target_pts": 22.5},
    )
    assert levels["sl"] == 81.0
    assert levels["target"] == 121.0
    assert levels["sl_source"] == "gann_ticket"


def test_risk_levels_pricing_ticket_source():
    levels = ale.risk_levels_from_fill(
        111.0,
        symbol="NIFTY",
        ticket={
            "entry": 110.0,
            "sl": 95.0,
            "target": 135.0,
            "engine": "pricing_native",
            "sl_pts": 15.0,
            "target_pts": 25.0,
        },
    )
    assert levels["sl"] == 95.0
    assert levels["target"] == 135.0
    assert levels["sl_source"] == "pricing_ticket"


def test_extract_buy_intent_includes_prob():
    intent = ale.extract_buy_intent(_buy_pkt(prob=0.72, setup=68))
    assert intent is not None
    assert intent["prob_pct"] >= 70.0  # CPR path floors conf
    assert intent["setup_score"] >= 68
    assert intent["source"] in ("cpr_fvg_lock", "cpr_pricing")
    assert "NIFTY|PE|23400|" in intent["key"]
    assert "cpr" in intent["key"]


def test_extract_buy_intent_none_when_waiting_without_place_ok():
    pkt = _buy_pkt(state="WAITING", place_ok=False)
    assert ale.extract_buy_intent(pkt) is None


def test_extract_buy_intent_none_without_place_ok():
    pkt = _buy_pkt(place_ok=False)
    assert ale.extract_buy_intent(pkt) is None


def test_extract_buy_intent_place_ok_even_if_state_no_trade():
    """Stale ABORT left state NO_TRADE — place_ok still allows CPR intent."""
    pkt = _buy_pkt(state="NO_TRADE", place_ok=True, side="CE", strike=23500, entry=110.0, target=135.0, sl=95.0)
    intent = ale.extract_buy_intent(pkt)
    assert intent is not None
    assert intent["side"] == "CE"
    assert intent["strike"] == 23500
    assert intent["source"] in ("cpr_fvg_lock", "cpr_pricing")


def test_extract_buy_intent_ignores_gann_square_strike():
    pkt = _buy_pkt(side="PE", strike=23400)
    pkt["square_scalp"] = {
        "ok": True,
        "side": "CE",
        "strike": 22500,
        "premium_plan": {
            "entry": 100, "target": 121, "sl": 90, "side": "CE", "strike": 22500, "ltp": 105,
        },
    }
    intent = ale.extract_buy_intent(pkt)
    assert intent is not None
    assert intent["side"] == "PE"
    assert intent["strike"] == 23400
    assert intent["source"] in ("cpr_fvg_lock", "cpr_pricing")


def test_should_attempt_gates(monkeypatch):
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    intent = {
        "key": "NIFTY|CE|23500|1",
        "side": "CE",
        "strike": 23500,
        "symbol": "NIFTY",
        "prob_pct": 70,
        "setup_score": 70,
        "live_confidence_pct": 70,
        "day_lock": ale.day_lock_key("NIFTY"),
    }
    ok, reason = ale.should_attempt(intent=intent, has_open_position=False, trading_live=True)
    assert ok and reason == "ok"
    ok, reason = ale.should_attempt(intent=intent, has_open_position=True, trading_live=True)
    assert not ok and reason == "already_open"
    # Paper mode is allowed (live toggle off → paper trade)
    ok, reason = ale.should_attempt(intent=intent, has_open_position=False, trading_live=False)
    assert ok and reason == "ok"
    monkeypatch.setattr(ale, "enabled", lambda: False)
    ok, reason = ale.should_attempt(intent=intent, has_open_position=False, trading_live=True)
    assert not ok and reason == "disabled"


def test_target_lt_20pts_blocked(monkeypatch):
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    monkeypatch.setenv("MIN_TARGET_PTS", "20")
    intent = {
        "key": "NIFTY|CE|23500|thin",
        "symbol": "NIFTY",
        "side": "CE",
        "strike": 23500,
        "prob_pct": 80,
        "setup_score": 80,
        "live_confidence_pct": 80,
        "target_pts": 12.0,
        "ticket": {"target_pts": 12.0, "sl_pts": 8.0},
        "day_lock": ale.day_lock_key("NIFTY"),
    }
    ok, reason = ale.should_attempt(intent=intent, has_open_position=False, trading_live=False)
    assert not ok and reason == "target_lt_20pts"


def test_target_ge_20pts_allowed(monkeypatch):
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    monkeypatch.setenv("MIN_TARGET_PTS", "20")
    intent = {
        "key": "NIFTY|CE|23500|ok",
        "symbol": "NIFTY",
        "side": "CE",
        "strike": 23500,
        "prob_pct": 80,
        "setup_score": 80,
        "live_confidence_pct": 80,
        "target_pts": 22.5,
        "ticket": {"target_pts": 22.5, "sl_pts": 13.5},
        "day_lock": ale.day_lock_key("NIFTY"),
    }
    ok, reason = ale.should_attempt(intent=intent, has_open_position=False, trading_live=False)
    assert ok and reason == "ok"


def test_low_live_conf_blocked(monkeypatch):
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    monkeypatch.setenv("LIVE_CONF_MIN", "60")
    intent = {
        "key": "NIFTY|PE|23400|9",
        "symbol": "NIFTY",
        "side": "PE",
        "strike": 23400,
        "prob_pct": 70,
        "setup_score": 70,
        "live_confidence_pct": 36,
        "day_lock": ale.day_lock_key("NIFTY"),
    }
    ok, reason = ale.should_attempt(intent=intent, has_open_position=False, trading_live=True)
    assert not ok and reason == "low_live_conf"


def test_low_prob_fallback_blocked(monkeypatch):
    """When live_confidence missing, fall back to prob_pct against LIVE_CONF_MIN."""
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    intent = {
        "key": "NIFTY|PE|23400|9",
        "symbol": "NIFTY",
        "side": "PE",
        "strike": 23400,
        "prob_pct": 36,
        "setup_score": 70,
        "day_lock": ale.day_lock_key("NIFTY"),
    }
    ok, reason = ale.should_attempt(intent=intent, has_open_position=False, trading_live=True)
    assert not ok and reason == "low_live_conf"


def test_low_setup_blocked(monkeypatch):
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    intent = {
        "key": "NIFTY|PE|23400|10",
        "symbol": "NIFTY",
        "side": "PE",
        "strike": 23400,
        "prob_pct": 72,
        "setup_score": 40,
        "live_confidence_pct": 72,
        "day_lock": ale.day_lock_key("NIFTY"),
    }
    ok, reason = ale.should_attempt(intent=intent, has_open_position=False, trading_live=True)
    assert not ok and reason == "low_setup"


def test_maybe_enter_low_live_conf_does_not_place(monkeypatch):
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    placed = []
    pkt = _buy_pkt(prob=0.70, setup=70, live_conf=36)
    out = ale.maybe_enter(
        pkt,
        symbol="NIFTY",
        oc_data={"23400.000000": {"pe": {"security_id": "1", "lot_size": 65}}},
        has_open_position=False,
        trading_live=True,
        place_order=lambda **k: placed.append(k) or {},
    )
    assert out["attempted"] is False
    assert out["reason"] == "low_live_conf"
    assert out["live_confidence_pct"] == pytest.approx(36.0)
    assert placed == []

def test_dedupe_mark_fired():
    assert ale.mark_fired("k1") is True
    assert ale.mark_fired("k1") is False
    assert ale.already_fired("k1")
    ale.clear_fired("k1")
    assert not ale.already_fired("k1")


def test_maybe_enter_places_once_and_sets_risk(monkeypatch):
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    placed = []
    risks = []

    def place_order(**kwargs):
        placed.append(kwargs)
        return {
            "order_status": "TRADED",
            "position_id": 99,
            "fill_price": 50.0,
            "avg_traded_price": 50.0,
        }

    def set_risk(pid, sl, target, auto_target_exit=True):
        risks.append({"pid": pid, "sl": sl, "target": target, "auto": auto_target_exit})

    oc = {"23400.000000": {"pe": {"security_id": "12345", "lot_size": 65, "ltp": 50.0}}}
    pkt = _buy_pkt(prob=0.70, setup=70, bar_time=42)
    out = ale.maybe_enter(
        pkt,
        symbol="NIFTY",
        oc_data=oc,
        has_open_position=False,
        trading_live=True,
        available_balance=100000,
        require_funds=True,
        place_order=place_order,
        set_risk=set_risk,
    )
    assert out["ok"] is True
    assert len(placed) == 1
    assert placed[0]["quantity"] == 65
    assert placed[0].get("order_type") == "LIMIT"
    assert placed[0].get("price") == 50.0
    assert placed[0].get("fill_price") == 50.0
    assert risks[0]["sl"] == 36.5
    assert risks[0]["target"] == 72.5

    out2 = ale.maybe_enter(
        pkt,
        symbol="NIFTY",
        oc_data=oc,
        has_open_position=False,
        trading_live=True,
        available_balance=100000,
        place_order=place_order,
        set_risk=set_risk,
    )
    assert out2["attempted"] is False
    assert out2["reason"] in ("already_fired", "day_locked")
    assert len(placed) == 1


def test_insufficient_funds_blocks_live_no_spam(monkeypatch):
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    placed = []
    oc = {"23400.000000": {"pe": {"security_id": "12345", "lot_size": 65, "ltp": 50.0}}}
    pkt = _buy_pkt(prob=0.70, setup=70, bar_time=77)
    # Need 50*65=3250; balance 100 → shortfall
    out = ale.maybe_enter(
        pkt,
        symbol="NIFTY",
        oc_data=oc,
        has_open_position=False,
        trading_live=True,
        available_balance=100.0,
        require_funds=True,
        place_order=lambda **k: placed.append(k) or {"order_status": "TRADED", "position_id": 1},
    )
    assert out["attempted"] is False
    assert out["reason"] == "insufficient_funds"
    assert out["funds"]["shortfall"] == pytest.approx(3150.0)
    assert "need" in (out.get("warning") or "").lower()
    assert placed == []
    # Second poll still does not place (no spam)
    out2 = ale.maybe_enter(
        pkt,
        symbol="NIFTY",
        oc_data=oc,
        has_open_position=False,
        trading_live=True,
        available_balance=100.0,
        require_funds=True,
        place_order=lambda **k: placed.append(k) or {"order_status": "TRADED", "position_id": 1},
    )
    assert out2["reason"] == "insufficient_funds"
    assert placed == []


def test_paper_mode_places_without_funds_gate(monkeypatch):
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    placed = []

    def place_order(**kwargs):
        placed.append(kwargs)
        return {
            "order_status": "TRADED",
            "position_id": 55,
            "fill_price": 50.0,
            "avg_traded_price": 50.0,
        }

    oc = {"23400.000000": {"pe": {"security_id": "12345", "lot_size": 65, "ltp": 50.0}}}
    pkt = _buy_pkt(prob=0.70, setup=70, bar_time=88)
    out = ale.maybe_enter(
        pkt,
        symbol="NIFTY",
        oc_data=oc,
        has_open_position=False,
        trading_live=False,
        available_balance=0.0,
        require_funds=False,
        place_order=place_order,
        set_risk=lambda *a, **k: None,
    )
    assert out["ok"] is True
    assert out["trade_mode"] == "paper"
    assert len(placed) == 1
    assert placed[0].get("trade_mode") == "paper" or placed[0].get("tag") == "auto_cockpit_paper"


def test_day_lock_blocks_second_buy_same_day(monkeypatch):
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    placed = []

    def place_order(**kwargs):
        placed.append(kwargs)
        return {"order_status": "TRADED", "position_id": 7, "fill_price": 40.0}

    oc = {"23400.000000": {"pe": {"security_id": "12345", "lot_size": 65}}}
    pkt1 = _buy_pkt(prob=0.75, setup=80, bar_time=100)
    out1 = ale.maybe_enter(
        pkt1,
        symbol="NIFTY",
        oc_data=oc,
        trading_live=True,
        place_order=place_order,
        set_risk=lambda *a, **k: None,
    )
    assert out1["ok"] is True

    # Different bar / strike key but same symbol day
    pkt2 = _buy_pkt(prob=0.80, setup=80, bar_time=200, strike=23450)
    oc2 = {"23450.000000": {"pe": {"security_id": "999", "lot_size": 65}}}
    out2 = ale.maybe_enter(
        pkt2,
        symbol="NIFTY",
        oc_data=oc2,
        trading_live=True,
        place_order=place_order,
        set_risk=lambda *a, **k: None,
    )
    assert out2["attempted"] is False
    assert out2["reason"] == "day_locked"
    assert len(placed) == 1


def test_durable_dedupe_survives_reload(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    fired = tmp_path / "fired.json"
    monkeypatch.setenv("AUTO_LIVE_FIRED_PATH", str(fired))
    ale.reset_for_tests(fired_path=str(fired))

    def place_order(**kwargs):
        return {"order_status": "TRADED", "position_id": 55, "fill_price": 50.0}

    oc = {"23400.000000": {"pe": {"security_id": "12345", "lot_size": 65}}}
    pkt = _buy_pkt(prob=0.70, setup=70, bar_time=77)
    out = ale.maybe_enter(
        pkt,
        symbol="NIFTY",
        oc_data=oc,
        trading_live=True,
        place_order=place_order,
        set_risk=lambda *a, **k: None,
    )
    assert out["ok"] is True
    assert fired.exists()
    data = json.loads(fired.read_text())
    assert data["keys"]
    assert any(str(x).startswith("NIFTY|") for x in data["day_locks"])

    # Simulate process restart
    ale.reset_for_tests(fired_path=str(fired))
    out2 = ale.maybe_enter(
        pkt,
        symbol="NIFTY",
        oc_data=oc,
        trading_live=True,
        place_order=place_order,
        set_risk=lambda *a, **k: None,
    )
    assert out2["attempted"] is False
    assert out2["reason"] in ("already_fired", "day_locked")


def test_maybe_enter_skips_when_open(monkeypatch):
    monkeypatch.setenv("AUTO_LIVE_1LOT", "1")
    pkt = _buy_pkt(prob=0.70, setup=70, bar_time=1, side="CE", strike=23500)
    out = ale.maybe_enter(
        pkt,
        symbol="NIFTY",
        oc_data={},
        has_open_position=True,
        trading_live=True,
        place_order=lambda **k: {},
    )
    assert out["attempted"] is False
    assert out["reason"] == "already_open"


def test_should_auto_exit_on_target():
    assert ale.should_auto_exit_on_target({"auto_target_exit": True}) is True
    assert ale.should_auto_exit_on_target({"auto_target_exit": False}) is False
    assert ale.should_auto_exit_on_target({}) is False
    assert ale.should_auto_exit_on_target(None) is False
    # Target stamped, flag absent → default ON
    assert ale.should_auto_exit_on_target({"target": 120.0}) is True
    assert ale.should_auto_exit_on_target({"target": 120.0, "auto_target_exit": False}) is False


def test_resolve_prob_prefers_before_sl():
    pkt = {
        "best": {"p_target_before_sl_est": 0.62, "p_target_mid_est": 0.40},
        "cockpit": {"ticket": {"prob_target_pct": 40}},
    }
    assert ale.resolve_prob_pct(pkt) == pytest.approx(62.0)


def test_maybe_exit_open_reclaim_flatten(monkeypatch):
    monkeypatch.setenv("STRUCTURE_ABORT_AUTO", "1")
    out = ale.maybe_exit_open(
        {
            "reclaim_abort": True,
            "open_position": {"id": 9, "current_ltp": 88, "entry_ltp": 100},
        },
        has_open_position=True,
    )
    assert out["abort"] is True
    assert out["should_flatten"] is True
    assert out["reason"] == "reclaim_abort"


def test_maybe_exit_open_advisory_when_disabled(monkeypatch):
    monkeypatch.setenv("STRUCTURE_ABORT_AUTO", "0")
    out = ale.maybe_exit_open(
        {
            "bubble_chain": {"action": "STRUCTURE_ABORT", "reason": "swing_break"},
            "open_position": {"id": 3},
        },
        has_open_position=True,
    )
    assert out["abort"] is True
    assert out["should_flatten"] is False


def test_extract_buy_intent_uses_cpr_pricing_not_gann(monkeypatch):
    pkt = _buy_pkt(state="BUY", side="CE", strike=24500, entry=110.0, target=135.0, sl=95.0)
    pkt["square_scalp"] = {"ok": True, "side": "CE", "strike": 24900, "premium_plan": {
        "entry": 100, "target": 120, "sl": 90, "side": "CE", "strike": 24900, "ltp": 101,
    }}
    intent = ale.extract_buy_intent(pkt)
    assert intent is not None
    assert intent["source"] in ("cpr_fvg_lock", "cpr_pricing")
    assert intent["strike"] == 24500
    assert intent["ticket"]["entry"] == 110.0
    assert intent["ticket"]["target"] == 135.0
    assert intent["ticket"]["engine"] in ("cpr_fvg_lock", "cpr_pricing")
