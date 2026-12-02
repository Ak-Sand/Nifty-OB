from datetime import datetime, timezone

from quant.session_schedule import active_session_slot, in_blackout_window, next_session_trigger_ist


def test_0930_ist_trigger_fires_once_per_slot():
    # 09:30 IST == 04:00 UTC
    t_0932_ist = datetime(2026, 11, 29, 4, 2, tzinfo=timezone.utc)
    ok, slot_key, label = active_session_slot(t_0932_ist, ["09:30", "13:30", "19:00"], window_minutes=15)
    assert ok is True
    assert slot_key == "2026-11-29@09:30_IST"
    assert label == "session_09:30_IST"

    # Re-checking same slot with last_slot_key blocks duplicate fire
    ok2, _, _ = active_session_slot(
        t_0932_ist,
        ["09:30", "13:30", "19:00"],
        window_minutes=15,
        last_slot_key=slot_key,
    )
    assert ok2 is False


def test_outside_trigger_window():
    # 10:15 IST == 04:45 UTC (outside 15m window after 09:30)
    t_1015_ist = datetime(2026, 11, 29, 4, 45, tzinfo=timezone.utc)
    ok, slot_key, _ = active_session_slot(t_1015_ist, ["09:30", "13:30", "19:00"], window_minutes=15)
    assert ok is False
    assert slot_key == ""
    nxt = next_session_trigger_ist(t_1015_ist, ["09:30", "13:30", "19:00"])
    assert nxt is not None and "13:30:00+05:30" in nxt


def test_blackout_windows():
    # US cash open block 13:30-14:00 UTC
    us_open = datetime(2026, 11, 29, 13, 40, tzinfo=timezone.utc)
    blocked, reason = in_blackout_window(us_open, ("13:30", "14:00"), funding_block_minutes=30)
    assert blocked is True
    assert "us_cash_open" in reason

    # Funding block around 16:00 UTC (+/- 15m)
    funding_t = datetime(2026, 11, 29, 16, 5, tzinfo=timezone.utc)
    blocked_f, reason_f = in_blackout_window(funding_t, ("13:30", "14:00"), funding_block_minutes=30)
    assert blocked_f is True
    assert "funding" in reason_f

    # Clear time 10:00 UTC
    clear_t = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
    blocked_c, _ = in_blackout_window(clear_t, ("13:30", "14:00"), funding_block_minutes=30)
    assert blocked_c is False
