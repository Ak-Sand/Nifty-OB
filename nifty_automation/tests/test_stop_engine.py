"""End-to-end behaviour of one stop-engine pass (webapp.app._evaluate_managed_positions)."""

from __future__ import annotations

import asyncio
import time

import pytest


@pytest.fixture
def engine(app_module, temp_db, monkeypatch):
    """Run the real engine with broker side effects captured instead of executed."""
    exits: list = []

    def _dispatch(row, ltp, pnl, outcome, message):
        exits.append({"id": int(row["id"]), "ltp": ltp, "pnl": pnl, "outcome": outcome})
        return True

    monkeypatch.setattr(app_module, "_dispatch_managed_exit", _dispatch)
    monkeypatch.setattr(app_module, "_TIME_EXIT_MINUTES", 0)

    def _run():
        asyncio.run(app_module._evaluate_managed_positions())
        return exits

    return _run


def test_stop_fires_on_a_fresh_tick(app_module, engine, open_position):
    pos_id = open_position(entry_ltp=100.0, security_id=7001, lot_size=75)
    app_module._POSITION_RISK[pos_id] = {"sl": 88.0, "trail_high": 100.0}
    app_module._record_option_tick("7001", 87.5)

    exits = engine()

    assert len(exits) == 1
    assert exits[0]["outcome"] == "SL_HIT"
    assert exits[0]["pnl"] == pytest.approx((87.5 - 100.0) * 75)


def test_stale_feed_freezes_the_stop_instead_of_exiting(app_module, engine, open_position):
    """A frozen stream must not exit on a price the market may have left long ago."""
    pos_id = open_position(entry_ltp=100.0, security_id=7002)
    app_module._POSITION_RISK[pos_id] = {"sl": 88.0, "trail_high": 100.0}
    app_module._record_option_tick("7002", 87.0)
    app_module.OPTION_TICK_TS["7002"] = time.monotonic() - 120   # stream died

    exits = engine()

    assert exits == []
    risk = app_module._POSITION_RISK[pos_id]
    assert risk["feed_stale"] is True
    assert risk["sl"] == 88.0                                   # unchanged


def test_stale_flag_clears_when_ticks_resume(app_module, engine, open_position):
    pos_id = open_position(entry_ltp=100.0, security_id=7003)
    app_module._POSITION_RISK[pos_id] = {"sl": 88.0, "trail_high": 100.0, "feed_stale": True}
    app_module._record_option_tick("7003", 105.0)

    engine()

    assert app_module._POSITION_RISK[pos_id]["feed_stale"] is False


def test_stale_db_price_alone_never_triggers_an_exit(app_module, engine, open_position):
    """The DB mirror can lag arbitrarily; only live ticks may move risk."""
    pos_id = open_position(entry_ltp=100.0, current_ltp=50.0, security_id=7004)
    app_module._POSITION_RISK[pos_id] = {"sl": 88.0, "trail_high": 100.0}

    assert engine() == []


def test_a_favourable_run_ratchets_the_stop_up_without_exiting(app_module, engine, open_position, monkeypatch):
    monkeypatch.setattr(app_module, "_TRAILING_SL_PCT", 0.25)
    pos_id = open_position(entry_ltp=100.0, security_id=7005)
    app_module._POSITION_RISK[pos_id] = {"sl": 88.0, "trail_high": 100.0}

    # Premium grinds from 100 to 140 and holds — no exit, stop climbs.
    for price in [105, 112, 120, 128, 135, 140, 140, 140, 140, 140]:
        app_module._record_option_tick("7005", float(price))
        assert engine() == []

    risk = app_module._POSITION_RISK[pos_id]
    assert risk["sl"] > 88.0
    assert risk["sl"] < 140.0 * 0.92 + 0.01      # still buffered under price
    assert risk["trail_armed"] is True


def test_the_first_trail_does_not_stop_out_a_normal_pullback(app_module, engine, open_position, monkeypatch):
    """The reported failure: price runs up, pulls back normally, must stay open."""
    monkeypatch.setattr(app_module, "_TRAILING_SL_PCT", 0.25)
    pos_id = open_position(entry_ltp=100.0, security_id=7006)
    app_module._POSITION_RISK[pos_id] = {"sl": 88.0, "trail_high": 100.0}

    for price in [110, 120, 130, 135, 140]:
        app_module._record_option_tick("7006", float(price))
        engine()

    # A ~15% give-back from the high is routine in weekly options.
    for price in [128, 122, 119]:
        app_module._record_option_tick("7006", float(price))
        assert engine() == [], f"stopped out at {price}"

    assert app_module._POSITION_RISK[pos_id]["sl"] < 119.0


def test_a_single_spike_and_immediate_reversal_does_not_stop_out(app_module, engine, open_position):
    pos_id = open_position(entry_ltp=100.0, security_id=7007)
    app_module._POSITION_RISK[pos_id] = {"sl": 88.0, "trail_high": 100.0}

    for price in [101, 175, 102, 101]:      # one bad print in a flat market
        app_module._record_option_tick("7007", float(price))
        assert engine() == []

    assert app_module._POSITION_RISK[pos_id]["sl"] == 88.0


def test_target_hit_auto_exits_when_armed(app_module, engine, open_position):
    """First Target line hit → MARKET exit when auto_target_exit is on (default)."""
    pos_id = open_position(entry_ltp=100.0, security_id=7008, lot_size=75)
    app_module._POSITION_RISK[pos_id] = {
        "sl": 88.0, "target": 150.0, "trail_high": 100.0, "auto_target_exit": True,
    }
    app_module._record_option_tick("7008", 151.0)

    exits = engine()

    assert len(exits) == 1
    assert exits[0]["outcome"] == "TARGET_HIT"
    assert exits[0]["pnl"] == pytest.approx((151.0 - 100.0) * 75)


def test_target_hit_advisory_when_explicitly_disabled(app_module, engine, open_position):
    pos_id = open_position(entry_ltp=100.0, security_id=7012)
    app_module._POSITION_RISK[pos_id] = {
        "sl": 88.0, "target": 150.0, "trail_high": 100.0, "auto_target_exit": False,
    }
    app_module._record_option_tick("7012", 151.0)

    exits = engine()

    assert exits == []
    assert app_module._POSITION_RISK[pos_id]["exit_advisory"] == "TARGET_HIT"


def test_target_hit_defaults_on_when_flag_missing(app_module, engine, open_position):
    """Stamped target without flag → still auto-exit (cockpit mandate)."""
    pos_id = open_position(entry_ltp=100.0, security_id=7013, lot_size=65)
    app_module._POSITION_RISK[pos_id] = {"sl": 88.0, "target": 140.0, "trail_high": 100.0}
    app_module._record_option_tick("7013", 141.0)

    exits = engine()

    assert len(exits) == 1
    assert exits[0]["outcome"] == "TARGET_HIT"


def test_position_with_an_exit_in_flight_is_skipped(app_module, engine, open_position):
    pos_id = open_position(entry_ltp=100.0, security_id=7009)
    app_module._POSITION_RISK[pos_id] = {"sl": 88.0, "trail_high": 100.0}
    app_module._record_option_tick("7009", 80.0)
    assert app_module._claim_exit(pos_id) is True

    try:
        assert engine() == []
    finally:
        app_module._release_exit(pos_id)


def test_stale_exit_claim_is_released_so_sl_can_fire(app_module, engine, open_position, monkeypatch):
    """Hung managed exit must not mute SL forever (pos 304 regression)."""
    monkeypatch.setattr(app_module, "_EXIT_CLAIM_MAX_SEC", 1.0)
    pos_id = open_position(entry_ltp=100.0, security_id=7011, lot_size=65)
    app_module._POSITION_RISK[pos_id] = {"sl": 88.0, "trail_high": 100.0}
    app_module._record_option_tick("7011", 80.0)
    assert app_module._claim_exit(pos_id) is True
    # Pretend claim has been held for a long time
    app_module._EXIT_CLAIM_TS[pos_id] = time.monotonic() - 120.0

    exits = engine()

    assert len(exits) == 1
    assert exits[0]["outcome"] == "SL_HIT"
    assert app_module._exit_in_flight(pos_id) is False


def test_manual_profit_lock_is_honoured_as_the_active_stop(app_module, engine, open_position):
    """A stop dragged above entry must exit there — that is the point of one line."""
    pos_id = open_position(entry_ltp=100.0, security_id=7010, lot_size=75)
    app_module._POSITION_RISK[pos_id] = {
        "sl": 118.0, "trail_high": 130.0, "sl_manual": True, "first_step_done": False,
    }
    app_module._record_option_tick("7010", 117.5)

    exits = engine()

    assert len(exits) == 1
    assert exits[0]["outcome"] == "SL_HIT"
    assert exits[0]["pnl"] > 0                      # exited in profit, as intended
