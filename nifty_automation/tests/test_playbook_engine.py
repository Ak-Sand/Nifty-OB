"""Tests for BREAK_CAPTURE / FAILED_RECLAIM playbook engine."""

from __future__ import annotations

from gann.playbook_engine import (
    classify_break_quality,
    conflict_veto,
    detect_prebreak_coil,
    resolve_playbook,
)
from gann.when_state_machine import step


def test_conflict_veto_blocks_pe_when_ce_leads():
    v = conflict_veto("PE", {"confirm": {"premium_lead": "CE", "order_flow": "CE"}})
    assert v["veto"] is True
    assert v["reasons"]


def test_expansion_vs_sweep_candle():
    level = 23800.0
    # Impulsive red close near lows below level
    exp = classify_break_quality(
        candles=[
            {"open": 23820, "high": 23825, "low": 23770, "close": 23775},
        ],
        event={"event_side": "DOWNSIDE_BREAK", "event_price": level, "bars_ago": 0},
        path={"path": "HELD"},
        cpr_rules={"confirm": {"premium_lead": "PE", "order_flow": "PE"}},
    )
    assert exp["quality"] in ("EXPANSION", "MIXED")
    assert exp["impulse_alive"] is True

    # Long lower wick + CE lead = sweep risk
    swp = classify_break_quality(
        candles=[
            {"open": 23810, "high": 23815, "low": 23760, "close": 23805},
        ],
        event={"event_side": "DOWNSIDE_BREAK", "event_price": level, "bars_ago": 0},
        path={"path": "RECLAIM"},
        cpr_rules={"confirm": {"premium_lead": "CE", "order_flow": "CE"}},
    )
    assert swp["quality"] == "SWEEP"


def test_prebreak_coil_near_wl():
    cpr = {
        "location": "BELOW_BC",
        "confirm": {"premium_lead": "NONE", "order_flow": "NONE"},
        "structure": {
            "key_levels": {"WL": 23787, "PDL": 23896, "S3": 23750},
            "holding_supports": [{"name": "WL", "price": 23787, "dist": 8}],
            "nearest_support": {"name": "WL", "price": 23787, "dist": 8},
        },
    }
    coil = detect_prebreak_coil(spot=23795, cpr_rules=cpr, side_hint="PE")
    assert coil["coiling"] is True
    assert coil["level"]["name"] in ("WL", "S3", "PDL")


def test_stale_continue_is_not_break_capture_enter():
    pb = resolve_playbook(
        spot=23760,
        cpr_rules={
            "stage": "CONTINUE_TREND",
            "bias": "PE",
            "path": "HELD",
            "event_level": "WL",
            "event_side": "DOWNSIDE_BREAK",
            "event_price": 23787,
            "bars_ago": 5,
            "confirm": {"premium_lead": "PE", "order_flow": "PE", "reclaim_or_reject": "HELD"},
            "structure": {"key_levels": {"WL": 23787}},
        },
        candles=[{"open": 23780, "high": 23785, "low": 23750, "close": 23755}],
    )
    assert pb["playbook"] in ("BREAK_CAPTURE", "FAILED_RECLAIM")
    # Dead impulse — must not ENTER chase
    if pb["mode"] == "IMPULSE":
        assert pb["enter_ok"] is False
    assert any("impulse" in a.lower() or "expired" in a.lower() or "quality" in a.lower() for a in (pb.get("abort_reasons") or [""])) or pb["enter_ok"] is False


def test_expansion_fresh_allows_enter():
    candles = [
        {"open": 23820, "high": 23830, "low": 23790, "close": 23800},
        {"open": 23800, "high": 23805, "low": 23740, "close": 23745},  # break candle bars_ago=0
    ]
    pb = resolve_playbook(
        spot=23745,
        cpr_rules={
            "stage": "CONTINUE_TREND",
            "bias": "PE",
            "path": "HELD",
            "event_level": "WL",
            "event_side": "DOWNSIDE_BREAK",
            "event_price": 23787,
            "bars_ago": 0,
            "confirm": {"premium_lead": "PE", "order_flow": "PE", "reclaim_or_reject": "HELD"},
            "structure": {"key_levels": {"WL": 23787}},
        },
        candles=candles,
    )
    assert pb["playbook"] == "BREAK_CAPTURE"
    assert pb["mode"] == "IMPULSE"
    assert pb["enter_ok"] is True


def test_when_blocks_enter_on_conflict():
    best = {"strike": 23800, "side": "PE", "premium": 70, "fit": "Easy"}
    pb = {
        "playbook": "BREAK_CAPTURE",
        "playbook_label": "Break capture",
        "mode": "IMPULSE",
        "side": "PE",
        "arm": True,
        "enter_ok": True,
        "conflict": {"veto": True, "reasons": ["CE premium leading against PE"]},
        "abort_reasons": ["CE premium leading against PE"],
        "break_quality": {"quality": "EXPANSION"},
    }
    out = step(
        "ARMED",
        snapshot={
            "bar_closed": True,
            "bias": "PE",
            "cpr_rules": {"stage": "CONTINUE_TREND", "bias": "PE"},
            "playbook": pb,
        },
        best=best,
    )
    assert out["state"] == "ARMED"
    assert out["signal"] is None


def test_when_prebreak_arms_without_enter():
    best = {"strike": 23800, "side": "PE", "premium": 55, "fit": "Easy"}
    pb = {
        "playbook": "BREAK_CAPTURE",
        "playbook_label": "Break capture",
        "mode": "PREBREAK",
        "side": "PE",
        "arm": True,
        "enter_ok": False,
        "arm_reason": "coiling into WL",
        "conflict": {"veto": False, "reasons": []},
        "abort_reasons": [],
        "break_quality": {"quality": "MIXED"},
    }
    out = step(
        "WAIT",
        snapshot={"bar_closed": True, "bias": "PE", "cpr_rules": {"stage": "SCAN_LEVEL"}, "playbook": pb},
        best=best,
    )
    assert out["state"] == "ARMED"
    assert out["ui_timing"] == "ARMED"
    assert "Pre-break" in out["ui_action"] or "wait" in out["ui_action"].lower()
