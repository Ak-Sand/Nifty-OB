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


def test_hourly_strategist_slot_and_quiet_stand_aside(tmp_path):
    import asyncio
    from config.settings import Settings
    from main import _should_send_stand_aside_tg
    from quant.session_schedule import effective_next_trigger_ist, hourly_strategist_slot, next_hourly_trigger_ist, resolve_strategist_slot
    from storage.database import Database

    # 18:06 IST == 12:36 UTC -> inside 18:05..18:20 IST hourly window
    t_1806_ist = datetime(2026, 12, 9, 12, 36, tzinfo=timezone.utc)
    ok, key, lbl = hourly_strategist_slot(t_1806_ist, minute_ist=5, window_minutes=15)
    assert ok is True
    assert key == "2026-12-09@18:05_IST"
    assert lbl == "hourly_18:05_IST"

    # Re-checking same hour blocks duplicate trigger
    ok_dup, _, _ = hourly_strategist_slot(t_1806_ist, minute_ist=5, window_minutes=15, last_slot_key=key)
    assert ok_dup is False

    # Next hourly trigger after 18:06 IST is 19:05 IST
    nxt = next_hourly_trigger_ist(t_1806_ist, minute_ist=5)
    assert "19:05:00+05:30" in nxt

    s = Settings(hourly_strategist=True, hourly_strategist_minute_ist=5, trigger_window_minutes=15)
    r_ok, r_key, _ = resolve_strategist_slot(t_1806_ist, s)
    assert r_ok is True and r_key == "2026-12-09@18:05_IST"
    eff = effective_next_trigger_ist(t_1806_ist, s)
    assert eff is not None and "19:05:00+05:30" in eff

    async def _check_quiet():
        db = Database(tmp_path / "atm.db")
        await db.connect()
        assert await _should_send_stand_aside_tg(db, "LOW_IV|vol_not_rich", quiet_mode=True, force_notify=False) is True
        # Identical signature suppressed
        assert await _should_send_stand_aside_tg(db, "LOW_IV|vol_not_rich", quiet_mode=True, force_notify=False) is False
        # Changed signature or explicit /scan sends
        assert await _should_send_stand_aside_tg(db, "RANGE|no_liq", quiet_mode=True, force_notify=False) is True
        assert await _should_send_stand_aside_tg(db, "RANGE|no_liq", quiet_mode=True, force_notify=True) is True
        await db.close()

    asyncio.run(_check_quiet())
