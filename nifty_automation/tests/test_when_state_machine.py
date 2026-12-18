"""Tests for WHEN state machine."""

from __future__ import annotations

from gann.when_state_machine import setup_aligned, step, trigger_confirmed


def _best():
    return {"strike": 25000, "side": "PE", "premium": 120, "fit": "Easy"}


def _snap(stage="CONTINUE_TREND", path="REJECT", bar_closed=True, trigger_ok=False):
    return {
        "symbol": "SENSEX",
        "bar_closed": bar_closed,
        "bias": "PE",
        "cpr_rules": {
            "bias": "PE",
            "stage": stage,
            "path": path,
            "confirm": {"reclaim_or_reject": path, "scores": {"continue": 4, "sweep": 0}},
        },
        "trigger_ok": trigger_ok,
    }


def test_wait_when_no_best():
    out = step("WAIT", snapshot=_snap(), best=None)
    assert out["state"] == "WAIT"


def test_arm_on_setup():
    out = step(
        "WAIT",
        snapshot=_snap(stage="RANGE_EDGE", path="", trigger_ok=False),
        best=_best(),
    )
    assert out["state"] == "ARMED"
    assert out["signal"] is None


def test_trigger_from_armed():
    out = step("ARMED", snapshot=_snap(trigger_ok=True), best=_best())
    assert out["state"] == "TRIGGERED"
    assert out["signal"]["action"] == "BUY"
    assert out["signal"]["strike"] == 25000
    assert out["ui_timing"] == "ENTER"


def test_advisory_release_from_triggered_without_position():
    out = step("TRIGGERED", snapshot=_snap(), best=_best(), has_open_position=False)
    assert out["state"] in ("ARMED", "WAIT")
    assert out["signal_lock"] is False


def test_in_trade_with_position():
    out = step("ARMED", snapshot=_snap(), best=_best(), has_open_position=True)
    assert out["state"] == "IN_TRADE"
    assert out["signal_lock"] is True


def test_cooldown_counts_down():
    out = step("COOLDOWN", snapshot=_snap(), best=_best(), cooldown_bars_left=2)
    assert out["state"] == "COOLDOWN"
    assert out["cooldown_bars_left"] == 1


def test_setup_aligned_rejects_watch():
    snap = _snap(stage="WATCH_BREAK")
    assert setup_aligned(snap, _best()) is False


def test_trigger_needs_confirmation():
    snap = _snap(stage="CONTINUE_TREND", path="UNKNOWN", trigger_ok=False)
    # Without playbook enter_ok / REJECT path, score alone must not fire
    assert trigger_confirmed(snap, _best()) is False
    snap["playbook"] = {
        "playbook": "BREAK_CAPTURE",
        "side": "PE",
        "arm": True,
        "enter_ok": True,
        "conflict": {"veto": False},
    }
    assert trigger_confirmed(snap, _best()) is True
