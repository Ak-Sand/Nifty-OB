"""Trailing SL math stays on the same risk line (app-managed, no broker SL)."""

from __future__ import annotations


_TRAILING_SL_PCT = 0.50
_TRAIL_ARM_PCT = 0.10
_TRAIL_ARM_ABS = 1.0
_TRAIL_BUFFER_PCT = 0.005


def _ratchet_trailing_sl(entry: float, trail_high: float, base_sl: float, prior_trail: float, ltp: float) -> float | None:
    """Mirror of webapp.app._auto_sl_target_worker trailing update rules."""
    move = float(trail_high) - float(entry)
    arm_need = max(_TRAIL_ARM_ABS, float(entry) * _TRAIL_ARM_PCT)
    if move < arm_need or entry <= 0:
        return None
    locked = float(entry) + (move * _TRAILING_SL_PCT)
    max_trail = float(ltp) * (1.0 - _TRAIL_BUFFER_PCT)
    new_trailing_sl = min(locked, max_trail)
    floor = max(base_sl, float(prior_trail or 0.0))
    if new_trailing_sl > floor and new_trailing_sl < float(ltp):
        return round(new_trailing_sl, 2)
    return None


def test_trailing_does_not_arm_before_profit_threshold():
    # Entry 100, high 105 → move 5 < arm 10 → no trail
    assert _ratchet_trailing_sl(100, 105, base_sl=90, prior_trail=90, ltp=105) is None


def test_trailing_ratchets_same_line_after_arm():
    # Entry 100, high 120 → move 20 >= 10 → lock 110
    result = _ratchet_trailing_sl(100, 120, base_sl=90, prior_trail=90, ltp=120)
    assert result == 110.0


def test_trailing_never_decreases():
    result = _ratchet_trailing_sl(100, 130, base_sl=90, prior_trail=112, ltp=130)
    assert result == 115.0  # entry + 0.5 * 30
    # Prior trail already higher than candidate
    assert _ratchet_trailing_sl(100, 120, base_sl=90, prior_trail=112, ltp=120) is None


def test_active_stop_prefers_trailing_over_base():
    risk = {"sl": 90.0, "trailing_sl": 110.0}
    sl = risk.get("trailing_sl") or risk.get("sl")
    assert sl == 110.0
