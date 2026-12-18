"""Trailing stop behaviour for Indian index options.

These tests call the production helper (webapp.app.compute_trailed_sl) directly —
no mirrored copy of the maths — so a tuning change here is a real behaviour change.
"""

from __future__ import annotations

import pytest


ENTRY = 100.0
BASE_SL = 88.0


@pytest.fixture
def trail(app_module):
    """Exercise the ratchet maths at the designed 25% lock, even if live auto-trail is off."""

    def _call(**kwargs):
        kwargs.setdefault("lock_pct", 0.25)
        return app_module.compute_trailed_sl(**kwargs)

    return _call


def _state(**overrides):
    base = {
        "entry": ENTRY,
        "current_sl": BASE_SL,
        "trail_high": ENTRY,
        "pending_high": 0.0,
        "high_streak": 0,
        "first_step_done": False,
    }
    base.update(overrides)
    return base


def test_does_not_arm_before_profit_threshold(trail):
    # +10 on a 100 premium is below the 15% arm requirement.
    out = trail(ltp=110.0, **_state(trail_high=110.0))
    assert out["sl"] is None


def test_single_tick_spike_cannot_move_the_stop(trail):
    """A lone 140 print must not lift the stop (this caused instant exits)."""
    out = trail(ltp=140.0, **_state(trail_high=100.0))
    assert out["sl"] is None
    assert out["trail_high"] == 100.0      # high not confirmed yet
    assert out["high_streak"] == 1

    # Price gives the spike straight back: only the level that held (101) can be
    # confirmed, so the spike tip never becomes the trail reference.
    state = _state(trail_high=100.0, pending_high=out["pending_high"], high_streak=out["high_streak"])
    for _ in range(2):
        out = trail(ltp=101.0, **state)
        state.update(
            trail_high=out["trail_high"],
            pending_high=out["pending_high"],
            high_streak=out["high_streak"],
        )
    assert out["sl"] is None
    assert out["trail_high"] == 101.0
    assert out["trail_high"] < 140.0


def test_pullback_below_confirmed_high_resets_the_streak(trail):
    out = trail(ltp=140.0, **_state(trail_high=100.0))
    assert out["high_streak"] == 1
    out2 = trail(
        ltp=99.0,
        **_state(trail_high=100.0, pending_high=out["pending_high"], high_streak=out["high_streak"]),
    )
    assert out2["high_streak"] == 0
    assert out2["pending_high"] == 0.0
    assert out2["trail_high"] == 100.0


def test_high_confirms_after_three_consecutive_ticks(trail):
    state = _state(trail_high=100.0)
    out = None
    for _ in range(3):
        out = trail(ltp=130.0, **state)
        state.update(
            trail_high=out["trail_high"],
            pending_high=out["pending_high"],
            high_streak=out["high_streak"],
        )
    assert out["trail_high"] == 130.0
    assert out["high_streak"] == 0


def test_first_raise_stays_well_below_price(trail):
    """The armed stop must sit far under the last print, not on top of it."""
    out = trail(ltp=130.0, **_state(trail_high=130.0))
    assert out["sl"] is not None
    assert out["sl"] < 130.0 * 0.92 + 0.01     # respects the live-price buffer
    assert out["sl"] < 130.0 - 10              # real breathing room in rupees
    assert out["sl"] > BASE_SL                 # but it did tighten


def test_stop_eases_upward_over_ticks_and_never_falls(trail):
    """Repeated ticks at the same high walk the stop up gradually and monotonically."""
    sl = BASE_SL
    seen = []
    for _ in range(8):
        out = trail(ltp=130.0, current_sl=sl, entry=ENTRY, trail_high=130.0, first_step_done=True)
        if out["sl"] is None:
            break
        assert out["sl"] > sl
        sl = out["sl"]
        seen.append(sl)
    assert len(seen) >= 2
    assert seen == sorted(seen)
    # Converges to the locked level (entry + 25% of the 30 point move), never above.
    assert sl <= ENTRY + 0.25 * 30 + 0.01


def test_stop_never_moves_down_on_pullback(trail):
    locked = 107.0
    out = trail(ltp=112.0, entry=ENTRY, current_sl=locked, trail_high=130.0, first_step_done=True)
    assert out["sl"] is None or out["sl"] >= locked


def test_stop_is_capped_under_price_when_price_collapses(trail):
    """With price barely above a locked stop, no raise may cross it."""
    out = trail(ltp=108.0, entry=ENTRY, current_sl=107.0, trail_high=130.0, first_step_done=True)
    assert out["sl"] is None or out["sl"] < 108.0


def test_profit_lock_above_entry_is_reachable(trail):
    """A sustained rally must be able to push the stop above entry (break-even+)."""
    sl = BASE_SL
    for _ in range(30):
        out = trail(ltp=200.0, entry=ENTRY, current_sl=sl, trail_high=200.0, first_step_done=True)
        if out["sl"] is None:
            break
        sl = out["sl"]
    assert sl > ENTRY


def test_zero_or_missing_price_is_a_no_op(trail):
    assert trail(ltp=0.0, **_state())["sl"] is None
    assert trail(ltp=130.0, **_state(entry=0.0))["sl"] is None
