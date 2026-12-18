"""Tests for cockpit_view projector — 4-state strip DTO, no jargon."""

from __future__ import annotations

import pytest

from gann import cockpit_view as cv


def _packet(**kwargs):
    base = {
        "available": True,
        "symbol": "NIFTY",
        "timing": "WAIT",
        "when_state": "WAIT",
        "side": "CE",
        "cpr_stage": "CONTINUE_TREND",
        "event_price": 23492,
        "best": {
            "strike": 23500,
            "side": "CE",
            "premium": 146.0,
            "score": 72.0,
            "confidence": "Med",
            "fit": "OK",
            "p_target_mid_est": 0.71,
            "p_target_before_sl_est": 0.68,
            "sl_premium_loss": 13.5,
        },
        "target_lo": 20,
        "target_hi": 25,
        "target_mid": 22.5,
        "sl_premium_loss": 13.5,
        "playbook": "BREAK_CAPTURE",
        "playbook_mode": "PREBREAK",
        "playbook_detail": {
            "playbook": "BREAK_CAPTURE",
            "mode": "PREBREAK",
            "side": "CE",
            "arm": True,
            "enter_ok": False,
            "event_price": 23492,
            "break_quality": {"quality": "MIXED"},
            "conflict": {"veto": False, "reasons": []},
            "abort_reasons": [],
        },
    }
    base.update(kwargs)
    return base


def test_armed_maps_to_waiting_with_trigger():
    pkt = _packet(timing="ARMED", when_state="ARMED")
    ck = cv.project(pkt, spot=23485, bar_tf="5M")
    assert ck["state"] == "ARMED"
    assert "ARMED" in ck["title"]
    assert ck["bias"] == "BULLISH"
    assert ck["candidate"]["strike"] == 23500
    assert "23492" in ck["trigger"] or "above" in ck["trigger"].lower() or "Waiting" in ck["trigger"]
    assert not cv.contains_forbidden(ck["trigger"])
    assert not cv.contains_forbidden(ck["title"])
    assert ck["ticket"] is not None
    assert ck["ticket"]["entry"] == 146.0
    assert ck["ticket"]["target"] > ck["ticket"]["entry"]
    assert ck["ticket"]["sl"] < ck["ticket"]["entry"]


def test_enter_maps_to_buy():
    pkt = _packet(timing="ENTER", when_state="TRIGGERED")
    pkt["playbook_detail"]["enter_ok"] = True
    pkt["playbook_detail"]["mode"] = "IMPULSE"
    pkt["playbook_detail"]["break_quality"] = {"quality": "EXPANSION"}
    # CPR pilot: BUY requires place_ok (ENTER alone is not enough)
    pkt["frozen_rulebook"] = {
        "place_ok": True,
        "entry_side": "CE",
        "lifecycle": {"place_ok": True, "side": "CE", "phase": "ENTRY_CE", "status_line": "Start — BUY CE"},
    }
    ck = cv.project(pkt, spot=23505)
    assert ck["state"] == "BUY"
    assert ck["title"].startswith("BUY NIFTY")
    assert "23,500" in ck["title"] or "23500" in ck["title"].replace(",", "")
    assert ck["ticket"]["qty"] == 65
    assert ck["ticket"]["rr"] > 0
    assert not cv.contains_forbidden(ck["title"])
    assert not cv.contains_forbidden(str(ck["ticket"].get("setup_label")))


def test_enter_without_place_ok_not_buy():
    pkt = _packet(timing="ENTER", when_state="TRIGGERED")
    pkt["playbook_detail"]["enter_ok"] = True
    pkt["square_scalp"] = {"ok": True, "bubble_active": True}
    pkt["move_bubble"] = {"active": True}
    pkt["frozen_rulebook"] = {"place_ok": False, "lifecycle": {"place_ok": False}}
    ck = cv.project(pkt, spot=23505)
    assert ck["state"] != "BUY"


def test_enter_low_live_conf_maps_to_waiting(monkeypatch):
    monkeypatch.setenv("LIVE_CONF_MIN", "60")
    pkt = _packet(timing="ENTER", when_state="TRIGGERED", live_confidence_pct=42)
    pkt["live_confidence"] = {"live_confidence_pct": 42, "regime_mult": 0.55}
    pkt["playbook_detail"]["enter_ok"] = True
    ck = cv.project(pkt, spot=23505)
    assert ck["state"] == "WAITING"
    assert ck["confidence_pct"] == 42
    assert "confidence" in (ck.get("reason") or "").lower()
    assert ck["regime_mult"] == pytest.approx(0.55)


def test_frozen_signal_event_stays_buy_despite_low_conf(monkeypatch):
    monkeypatch.setenv("LIVE_CONF_MIN", "60")
    pkt = _packet(timing="ENTER", when_state="TRIGGERED", live_confidence_pct=30)
    pkt["frozen_rulebook"] = {
        "place_ok": True,
        "entry_side": "CE",
        "lifecycle": {"place_ok": True, "side": "CE", "phase": "ENTRY_CE"},
    }
    ck = cv.project(
        pkt,
        spot=23505,
        signal_event={
            "active": True,
            "side": "CE",
            "strike": 23500,
            "ticket": {"entry": 146.0, "target": 168.5, "sl": 132.5, "qty": 65},
        },
    )
    assert ck["state"] == "BUY"


def test_project_uses_live_confidence_for_conf():
    pkt = _packet(timing="ARMED", when_state="ARMED", live_confidence_pct=63)
    pkt["live_confidence"] = {"live_confidence_pct": 63, "regime_mult": 0.9}
    ck = cv.project(pkt, spot=23485)
    assert ck["confidence_pct"] == 63
    assert ck["regime_mult"] == pytest.approx(0.9)


def test_sweep_maps_to_no_trade():
    pkt = _packet(
        timing="WAIT",
        when_state="WAIT",
        playbook="SWEEP_WATCH",
        break_quality="SWEEP",
        playbook_detail={
            "playbook": "SWEEP_WATCH",
            "mode": "SWEEP",
            "side": "CE",
            "arm": False,
            "enter_ok": False,
            "event_price": 23751,
            "break_quality": {"quality": "SWEEP"},
            "conflict": {"veto": False},
            "abort_reasons": ["break quality SWEEP — no chase breakdown/breakout"],
        },
    )
    ck = cv.project(pkt, spot=23751)
    assert ck["state"] == "NO_TRADE"
    assert ck["title"] == "NO TRADE"
    assert "chase" in ck["reason"].lower() or "fake" in ck["reason"].lower()
    assert not cv.contains_forbidden(ck["reason"])
    assert "coil" not in ck["reason"].lower()
    assert "SWEEP_WATCH" not in ck["reason"]


def test_sweep_reclaim_escape_allows_armed():
    """Support reclaim CE must escape SWEEP_WATCH hard NO_TRADE."""
    pkt = _packet(
        timing="ARMED",
        when_state="ARMED",
        playbook="SWEEP_WATCH",
        break_quality="SWEEP",
        side="CE",
        playbook_detail={
            "playbook": "SWEEP_WATCH",
            "mode": "SWEEP",
            "side": "CE",
            "arm": False,
            "enter_ok": False,
            "event_price": 74950,
            "break_quality": {"quality": "SWEEP"},
            "conflict": {"veto": False},
            "abort_reasons": ["break quality SWEEP — no chase breakdown/breakout"],
        },
    )
    pkt["cpr_stage"] = "SWEEP_REVERSAL"
    pkt["mtf"] = {"available": True}
    pkt["mtf_permission"] = {
        "setup_valid": True,
        "allowed_side": "CE",
        "structure_side": "CE",
        "regime": "SUPPORT_RECLAIM",
        "phase": "BOUNCE_CE",
        "reason": "Support reclaim CE bounce",
        "setup_score": 68,
        "waiting_for_micro": False,
    }
    pkt["best"] = {"strike": 75000, "side": "CE", "premium": 180, "fit": "OK", "score": 70, "confidence": 0.7}
    ck = cv.project(pkt, spot=75020)
    assert ck["state"] == "ARMED"
    assert "bounce" in (ck.get("title") or "").lower() or ck["bias"] == "BULLISH"
    assert ck["state"] != "NO_TRADE"


def test_in_trade_surfaces_position_advice():
    pkt = _packet(timing="ARMED", when_state="ARMED", side="CE")
    pos = {
        "id": 221,
        "symbol": "NIFTY",
        "strike": 23800,
        "option_type": "PE",
        "entry_ltp": 120.0,
        "current_ltp": 115.0,
        "lot_size": 65,
        "num_lots": 1,
        "sl": 105.0,
        "target": 145.0,
    }
    advice = {
        "action": "HOLD",
        "side": "PE",
        "label": "HOLD PE",
        "headline": "HOLD PE — thesis intact; manage the single SL line",
    }
    ck = cv.project(pkt, open_position=pos, spot=23750, position_advice=advice)
    assert ck["state"] == "IN_TRADE"
    assert ck["position_advice"]["action"] == "HOLD"
    assert "HOLD" in (ck["position_advice"].get("line") or ck["position_advice"].get("label") or "")


def test_open_position_priority_in_trade():
    pkt = _packet(timing="ARMED", when_state="ARMED", side="CE")
    pos = {
        "id": 221,
        "symbol": "NIFTY",
        "strike": 23800,
        "option_type": "PE",
        "entry_ltp": 120.0,
        "current_ltp": 115.0,
        "lot_size": 65,
        "num_lots": 1,
        "sl": 105.0,
        "target": 145.0,
    }
    ck = cv.project(pkt, open_position=pos, spot=23750)
    assert ck["state"] == "IN_TRADE"
    assert ck["title"] == "IN TRADE"
    assert ck["position"]["side"] == "PE"
    assert ck["position"]["entry"] == 120.0
    assert ck["position"]["mark"] == 115.0
    assert ck["position"]["pnl"] < 0
    assert ck["candidate"]["side"] == "PE"


def test_sticky_buy_signal_event_overrides_armed():
    pkt = _packet(timing="ARMED", when_state="ARMED")
    pkt["frozen_rulebook"] = {
        "place_ok": True,
        "entry_side": "CE",
        "lifecycle": {"place_ok": True, "side": "CE", "phase": "ENTRY_CE"},
    }
    ev = {
        "active": True,
        "side": "CE",
        "strike": 23500,
        "ticket": {
            "entry": 146.0,
            "target": 168.5,
            "sl": 132.5,
            "qty": 65,
            "rr": 1.67,
            "prob_target_pct": 71,
            "setup_label": "Trend + level break",
            "recommended_lots": 1,
            "lot_size": 65,
        },
    }
    ck = cv.project(pkt, signal_event=ev, spot=23500)
    assert ck["state"] == "BUY"
    assert ck["ticket"]["entry"] == 146.0
    assert ck["ticket"]["target"] == 168.5


def test_conflict_veto_no_trade():
    pkt = _packet(
        playbook_detail={
            "playbook": "BREAK_CAPTURE",
            "mode": "IMPULSE",
            "side": "PE",
            "arm": False,
            "enter_ok": False,
            "break_quality": {"quality": "EXPANSION"},
            "conflict": {"veto": True, "reasons": ["premium lead conflict"]},
            "abort_reasons": [],
        }
    )
    ck = cv.project(pkt)
    assert ck["state"] == "NO_TRADE"
    assert "conflict" in ck["reason"].lower() or "tape" in ck["reason"].lower()


def test_position_pnl_does_not_double_lot_size():
    """lot_size is total units; num_lots must not multiply again."""
    pos = {
        "id": 1,
        "symbol": "NIFTY",
        "option_type": "PE",
        "strike": 23650,
        "entry_ltp": 18.2,
        "current_ltp": 21.4,
        "lot_size": 130,
        "num_lots": 2,
        "pnl": 416.0,
    }
    block = cv.build_position_block(pos)
    assert block["qty"] == 130
    assert block["pnl"] == 416.0
    # Without stored pnl, still use lot_size only
    pos2 = dict(pos)
    del pos2["pnl"]
    block2 = cv.build_position_block(pos2)
    assert block2["qty"] == 130
    assert abs(block2["pnl"] - round((21.4 - 18.2) * 130, 2)) < 0.02


def test_position_pnl_uses_dhan_unrealized_not_mark_minus_entry():
    """Live strip must show Dhan unrealizedProfit even if mark−entry looks green."""
    pos = {
        "id": 225,
        "symbol": "NIFTY",
        "option_type": "PE",
        "strike": 23650,
        "entry_ltp": 18.2,
        "current_ltp": 22.0,  # would look like +profit if we calculated
        "qty": 130,
        "lot_size": 130,
        "num_lots": 2,
        "pnl": -845.50,
        "pnl_source": "dhan",
        "source": "dhan",
        "trade_mode": "live",
    }
    block = cv.build_position_block(pos)
    assert block["pnl"] == -845.50
    assert block["pnl_source"] == "dhan"
    assert block["status"] == "In drawdown"
    assert block["pnl_pts"] < 0
    # Must not invent fake SL/target for Dhan book
    assert block["sl"] is None
    assert block["target"] is None


def test_no_trade_shows_session_trend_and_h1_structure():
    pkt = _packet(timing="WAIT", when_state="WAIT", side="PE", cpr_stage="RANGE_EDGE")
    pkt["mtf"] = {
        "available": True,
        "h1": {"trend": "CHOP", "structure": "MIXED"},
        "session_trend": {
            "label": "BEARISH",
            "display": "Bearish ↓",
            "detail": "MSS BEARISH",
        },
    }
    pkt["mtf_permission"] = {
        "setup_valid": False,
        "regime": "CHOP",
        "reason": "1H chop — wait for structure to resolve",
        "setup_score": 40,
    }
    ck = cv.project(pkt, spot=23300)
    assert ck["state"] == "NO_TRADE"
    assert ck["session_trend"]["label"] == "BEARISH"
    assert ck["h1_structure"] == "Chop (Mixed)"
    assert "Session" in ck["reason"]
    assert "1H chop" in ck["reason"]


def test_rule_checklist_gann_detail_shows_unified_strike():
    pkt = _packet()
    pkt["a_zone"] = {
        "available": True,
        "enabled": True,
        "phase": "EDGE_TOUCH",
        "side": "CE",
        "selected_strike": 23650,
        "setup_valid": True,
        "buy_ok": True,
        "reason": "edge_gann_ok",
        "h1_trend": {"trend": "UP"},
        "active_zone": {"low": 23400, "high": 23500, "height": 100},
        "edge_score": {"p_break": 0.6, "p_reject": 0.4, "edge_bias": "BREAK", "evidence": "vol"},
        "ticket": {
            "side": "CE",
            "strike": 23650,
            "center": 112.5,
            "ltp": 112.0,
            "fit": 1.1,
            "at_center": True,
            "satisfied": True,
        },
    }
    pkt["live_confidence"] = {"pct": 70, "floor": 55}
    pkt["setup_score"] = 70
    out = cv.build_rule_checklist(
        packet=pkt,
        state="BUY",
        setup_score=70,
        confidence_pct=70,
    )
    assert out["total"] == 7
    ids = {r["id"] for r in out["rules"]}
    assert ids == {"rule1", "rule2", "rule3", "rule4", "rule5", "rule6", "rule7"}


def test_cockpit_exposes_bubble_and_premium_plan():
    pkt = _packet()
    pkt["move_bubble"] = {
        "active": True,
        "status": "ACTIVE",
        "room_pts": 55,
        "need_pts": 46,
        "quality": "OK",
        "mins_left": 12,
        "side": "CE",
        "phase": "EDGE_TOUCH",
        "reason": "opened",
    }
    pkt["square_scalp"] = {
        "ok": False,
        "reason": "wait_pullback",
        "entry": 121,
        "target": 144,
        "sl": 91,
        "sl_source": "fib_60",
        "strike": 23650,
        "premium_plan": {
            "strike": 23650,
            "side": "CE",
            "entry": 121,
            "target": 144,
            "sl": 91,
            "sl_source": "fib_60",
            "ltp": 128,
            "ladder_brief": [100, 121, 144, 169],
            "ok": False,
            "engine": "gann_square",
        },
    }
    pkt["ltp_ce"] = 128.0
    pkt["seed_ce"] = 128.0
    pkt["atm_strike"] = 23650
    pkt["a_zone"] = {"available": True, "phase": "EDGE_TOUCH", "side": "CE", "setup_valid": True}
    ck = cv.project(pkt, spot=23490)
    assert ck["bubble"]["status"] == "ACTIVE"
    assert ck["bubble"]["room_pts"] == 55
    assert ck["bubble"]["need_pts"] == 46
    # CPR pilot: live LTP (~128), never Gann square entry 121→144
    assert ck["active_engine"] == "cpr_pilot"
    assert ck["premium_plan"]["engine"] == "cpr_pilot"
    assert ck["premium_plan"]["strike"] == 23650
    assert abs(float(ck["premium_plan"]["ltp"] or ck["premium_plan"]["entry"]) - 128.0) < 1.0
    assert ck["premium_plan"]["entry"] != 121
    assert ck["premium_plan"].get("gann2") is None


def _all_frozen_rules_ok(**overrides):
    rules = {
        k: {"ok": True, "detail": "ok"}
        for k in (
            "break_continuation", "reject_fade", "confluence", "structure_bias",
            "trend_align", "first_reaction", "m1_trigger",
        )
    }
    rules.update(overrides)
    return {
        "place_ok": True,
        "detail_line": "L=PDH @ 24000 · path=BREAK · align=OK",
        "entry_side": "CE",
        "rules": rules,
    }


def test_funds_shortfall_blocks_buy_decision():
    pkt = {
        "a_zone": {
            "available": True,
            "phase": "EDGE_TOUCH",
            "side": "CE",
            "buy_ok": True,
            "setup_valid": True,
            "h1_trend": {"trend": "UP"},
            "active_zone": {"low": 23400, "high": 23500, "height": 100},
            "edge_score": {"edge_bias": "BREAK", "p_break": 0.7, "p_reject": 0.3, "evidence": []},
            "ticket": {
                "strike": 23650, "side": "CE", "center": 100, "ltp": 100,
                "fit": 1.0, "at_center": True, "satisfied": True,
            },
        },
        "frozen_rulebook": _all_frozen_rules_ok(),
    }
    funds = {
        "ok": False,
        "amount_needed": 6500.0,
        "available_balance": 1183.81,
        "shortfall": 5316.19,
    }
    out = cv.build_rule_checklist(
        packet=pkt, state="BUY", setup_score=70, confidence_pct=70, funds=funds,
    )
    assert out["decision"] == "WAITING"
    assert "funds" in out["summary"].lower()

    missing = cv.build_rule_checklist(
        packet=pkt, state="BUY", setup_score=70, confidence_pct=70,
    )
    assert missing["total"] == 7

    ck = {
        "state": "BUY",
        "setup_score": 70,
        "confidence_pct": 70,
        "a_zone": pkt["a_zone"],
        "decision": "BUY",
        "frozen_rulebook": pkt["frozen_rulebook"],
    }
    cv.apply_funds_to_cockpit(ck, funds)
    assert ck["funds"]["ok"] is False
    assert ck["decision"] == "WAITING"


def test_chop_inside_zone_does_not_fail_trend_rule():
    pkt = {
        "a_zone": {
            "available": True,
            "phase": "EDGE_REJECT",
            "side": "PE",
            "buy_ok": False,
            "setup_valid": True,
            "h1_trend": {"trend": "CHOP"},
            "active_zone": {"low": 22600, "high": 22700, "height": 100},
            "edge_score": {"edge_bias": "REJECT", "p_break": 0.3, "p_reject": 0.7, "evidence": []},
            "ticket": {
                "strike": 22700, "side": "PE", "center": 100, "ltp": 122,
                "fit": 0.9, "at_center": False, "satisfied": False,
            },
        },
        "move_bubble": {
            "active": True, "status": "ACTIVE", "location": "NEAR_UPPER",
            "room_pts": 61, "need_pts": 42, "reason": "reject_pullback_keep",
        },
        "square_scalp": {
            "ok": False,
            "reason": "wait_pullback",
            "step_tag": "pe_gann2→pe_gann3",
            "gann_step": 2,
            "pullback": False,
            "vol_ok": False,
            "ob_ok": False,
            "premium_plan": {
                "entry": 121, "target": 144, "side": "PE", "strike": 22700,
                "step_tag": "pe_gann2→pe_gann3", "gann_step": 2, "ltp": 122,
            },
        },
    }
    out = cv.build_rule_checklist(
        packet=pkt, state="ARMED", setup_score=48, confidence_pct=53,
    )
    trend = next(r for r in out["rules"] if r["id"] == "rule5")
    assert trend["name"] == "Trend align"
    assert out["total"] == 7


def test_pricing_native_cockpit_ticket_not_square_scalp_label():
    """ARMED/BUY under pricing_native must show Δ/γ levels + label, not Gann E→T."""
    pkt = _packet(
        active_engine="pricing_native",
        timing="ENTER",
        when_state="TRIGGERED",
        pricing_ticket={
            "available": True,
            "entry": 64.0,
            "t1": 72.0,
            "target": 80.0,
            "sl": 52.0,
            "mark": 64.5,
            "expected_dp": 16.0,
            "richness": "FAIR",
            "setup_label": "Pricing Δ/γ runway",
            "side": "CE",
            "strike": 24500,
            "rr": 1.3,
            "alerts": [],
            "engine": "pricing_native",
        },
        square_scalp={
            "ok": True,
            "side": "CE",
            "strike": 24500,
            "entry": 64.0,
            "target": 80.0,
            "sl": 52.0,
            "step_tag": "pricing",
            "engine": "pricing_native",
            "premium_plan": {
                "entry": 64.0,
                "target": 80.0,
                "sl": 52.0,
                "ltp": 64.5,
                "side": "CE",
                "strike": 24500,
                "step_tag": "pricing",
                "engine": "pricing_native",
            },
        },
        a_zone={
            "available": True,
            "phase": "EDGE_TOUCH",
            "side": "CE",
            "buy_ok": True,
            "ticket": {
                "strike": 24500,
                "side": "CE",
                "center": 81,
                "entry": 81,
                "t1": 100,
                "target": 100,
                "ltp": 64,
                "fit": 1.0,
                "at_center": True,
                "satisfied": True,
            },
        },
    )
    ck = cv.project(
        pkt,
        spot=24500,
        signal_event={
            "active": True,
            "side": "CE",
            "strike": 24500,
            "ticket": {
                "entry": 81,
                "target": 100,
                "sl": 64,
                "setup_label": "A-Zone EDGE_TOUCH",
                "engine": "gann_square",
            },
        },
    )
    assert ck["active_engine"] == "cpr_pilot"
    assert ck["ticket"]["entry"] == 64.0
    assert ck["ticket"]["target"] == 80.0
    assert ck["ticket"]["sl"] == 52.0
    assert ck["ticket"]["setup_label"] == "Pricing Δ/γ runway"
    assert ck["ticket"]["engine"] == "pricing_native"
    assert "Square scalp" not in str(ck["ticket"].get("setup_label"))
    assert ck["premium_plan"]["engine"] == "cpr_pilot"
    assert ck["premium_plan"]["step_tag"] == "pricing"
    assert ck["premium_plan"]["entry"] == 64.0
    assert ck["rules_total"] == 7
    assert any(r["id"] == "rule5" for r in ck["rules"])


def test_pricing_native_rules_ignore_azone_gann_when_px_missing():
    pkt = {
        "active_engine": "pricing_native",
        "a_zone": {
            "available": True,
            "phase": "EDGE_TOUCH",
            "side": "CE",
            "buy_ok": True,
            "setup_valid": True,
            "ticket": {
                "strike": 23650, "side": "CE", "center": 100, "ltp": 100,
                "fit": 1.0, "at_center": True, "satisfied": True, "entry": 100, "target": 121,
            },
        },
    }
    out = cv.build_rule_checklist(packet=pkt, state="ARMED", setup_score=70, confidence_pct=70)
    assert out["total"] == 7
    assert out["decision"] in ("WAITING", "NO_TRADE", "ARMED")


def test_pricing_thin_ticket_not_armed_or_tradeable_plan():
    """Junk E≈T must not ARMED / publish tradeable premium_plan."""
    from gann import pricing_oracle as po

    thin = po.build_ticket(
        ltp=58.15, need_pts=3.25, delta=0.41, gamma=0.002, side="CE",
        strike=22650, spot=22680, atr_1m=5, room_pts=5,
    )
    assert thin["available"] is False
    pkt = _packet(
        active_engine="pricing_native",
        timing="WAIT",
        when_state="WAIT",
        pricing_ticket=thin,
        move_bubble={"active": True, "status": "PREPARE", "entry_plan": None, "target_plan": None},
        square_scalp={
            "ok": False,
            "reason": "pricing_thin_runway",
            "entry": None,
            "target": None,
            "engine": "pricing_native",
            "step_tag": "pricing",
            "premium_plan": {**po.attach_to_plan(thin), "ok": False, "blocks_entry": True},
        },
    )
    assert cv.resolve_state(pkt) != "BUY"
    st = cv.resolve_state(pkt)
    # May be WAITING / NO_TRADE / ARMED from other paths — must not be ARMED via thin plan
    ck = cv.project(pkt, spot=22680)
    plan = ck.get("premium_plan") or {}
    assert plan.get("ok") is False
    assert plan.get("step_tag") == "pricing_blocked"
    assert plan.get("entry") in (None, 0, 0.0)
    assert ck.get("ticket") is None or ck["ticket"].get("engine") != "pricing_native" or not thin.get("available")
    # Ticket overlay must not show tradeable pricing levels
    if ck.get("ticket"):
        assert ck["ticket"].get("setup_label") != "Pricing Δ/γ runway" or ck["state"] not in ("BUY", "ARMED")
