"""Fixed IST global BTC session trigger and macro blackout schedule helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional, Tuple
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def _parse_hhmm(hhmm: str) -> Optional[Tuple[int, int]]:
    try:
        parts = hhmm.strip().split(":")
        if len(parts) != 2:
            return None
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except ValueError:
        return None
    return None


def active_session_slot(
    now_utc: Optional[datetime],
    trigger_times_ist: Iterable[str],
    window_minutes: int = 15,
    last_slot_key: Optional[str] = None,
) -> Tuple[bool, str, str]:
    """Return (should_trigger, slot_key, session_label) for fixed IST triggers.

    A trigger fires once per date+HH:MM slot whenever current IST time falls
    within [slot_time, slot_time + window_minutes).
    """
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_ist = now.astimezone(IST)
    today = now_ist.date()

    for raw in trigger_times_ist:
        hm = _parse_hhmm(raw)
        if not hm:
            continue
        slot_dt = datetime(today.year, today.month, today.day, hm[0], hm[1], tzinfo=IST)
        window_end = slot_dt + timedelta(minutes=max(1, window_minutes))
        if slot_dt <= now_ist < window_end:
            slot_key = f"{today.isoformat()}@{hm[0]:02d}:{hm[1]:02d}_IST"
            if last_slot_key == slot_key:
                return False, slot_key, f"already_triggered_{slot_key}"
            return True, slot_key, f"session_{hm[0]:02d}:{hm[1]:02d}_IST"

    return False, "", "outside_trigger_window"


def next_session_trigger_ist(
    now_utc: Optional[datetime],
    trigger_times_ist: Iterable[str],
) -> Optional[str]:
    """Return the next upcoming IST trigger timestamp ISO string for UI/logging."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_ist = now.astimezone(IST)
    today = now_ist.date()

    candidates: list[datetime] = []
    for raw in trigger_times_ist:
        hm = _parse_hhmm(raw)
        if not hm:
            continue
        dt_today = datetime(today.year, today.month, today.day, hm[0], hm[1], tzinfo=IST)
        candidates.append(dt_today if dt_today > now_ist else dt_today + timedelta(days=1))
    if not candidates:
        return None
    return min(candidates).isoformat()


def in_blackout_window(
    now_utc: Optional[datetime],
    us_cash_open_block_utc: Tuple[str, str] = ("13:30", "14:00"),
    funding_block_minutes: int = 30,
) -> Tuple[bool, str]:
    """Return (blocked, reason) for US equity cash open and 8h UTC funding windows."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_utc_dt = now.astimezone(timezone.utc)

    # 1. US cash open block
    if len(us_cash_open_block_utc) == 2:
        start_hm = _parse_hhmm(us_cash_open_block_utc[0])
        end_hm = _parse_hhmm(us_cash_open_block_utc[1])
        if start_hm and end_hm:
            cur_min = now_utc_dt.hour * 60 + now_utc_dt.minute
            start_min = start_hm[0] * 60 + start_hm[1]
            end_min = end_hm[0] * 60 + end_hm[1]
            if start_min <= cur_min < end_min:
                return True, f"us_cash_open_blackout_{us_cash_open_block_utc[0]}_{us_cash_open_block_utc[1]}_UTC"

    # 2. Delta BTC 8-hour funding times: 00:00, 08:00, 16:00 UTC (+/- half window)
    if funding_block_minutes > 0:
        half = funding_block_minutes / 2.0
        for fh in (0, 8, 16):
            anchor = now_utc_dt.replace(hour=fh, minute=0, second=0, microsecond=0)
            diff_min = abs((now_utc_dt - anchor).total_seconds()) / 60.0
            # Handle midnight wrap (23:xx vs 00:00)
            wrap_diff = abs((now_utc_dt - (anchor + timedelta(days=1))).total_seconds()) / 60.0
            if min(diff_min, wrap_diff) <= half:
                return True, f"funding_window_blackout_{fh:02d}:00_UTC"

    return False, ""


def hourly_strategist_slot(
    now_utc: Optional[datetime],
    *,
    minute_ist: int = 5,
    window_minutes: int = 15,
    last_slot_key: Optional[str] = None,
) -> Tuple[bool, str, str]:
    """Trigger once per IST hour after candle close ([HH:minute_ist, HH:minute_ist + window))."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_ist = now.astimezone(IST)
    m = max(0, min(59, int(minute_ist)))
    slot_dt = now_ist.replace(minute=m, second=0, microsecond=0)
    window_end = slot_dt + timedelta(minutes=max(1, window_minutes))
    if slot_dt <= now_ist < window_end:
        slot_key = f"{now_ist.date().isoformat()}@{now_ist.hour:02d}:{m:02d}_IST"
        if last_slot_key == slot_key:
            return False, slot_key, f"already_triggered_{slot_key}"
        return True, slot_key, f"hourly_{now_ist.hour:02d}:{m:02d}_IST"
    return False, "", "outside_hourly_window"


def next_hourly_trigger_ist(
    now_utc: Optional[datetime],
    *,
    minute_ist: int = 5,
) -> str:
    """Return the next upcoming hourly :MM IST boundary ISO string."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_ist = now.astimezone(IST)
    m = max(0, min(59, int(minute_ist)))
    cand = now_ist.replace(minute=m, second=0, microsecond=0)
    if cand <= now_ist:
        cand = cand + timedelta(hours=1)
    return cand.isoformat()


def resolve_strategist_slot(
    now_utc: Optional[datetime],
    settings,
    last_slot_key: Optional[str] = None,
) -> Tuple[bool, str, str]:
    """Check fixed IST slots first, then hourly post-1h-close strategist slots when enabled."""
    should, key, label = active_session_slot(
        now_utc,
        settings.trigger_times_ist,
        window_minutes=settings.trigger_window_minutes,
        last_slot_key=last_slot_key,
    )
    if should or not getattr(settings, "hourly_strategist", False):
        return should, key, label
    return hourly_strategist_slot(
        now_utc,
        minute_ist=int(getattr(settings, "hourly_strategist_minute_ist", 5) or 5),
        window_minutes=settings.trigger_window_minutes,
        last_slot_key=last_slot_key,
    )


def effective_next_trigger_ist(now_utc: Optional[datetime], settings) -> Optional[str]:
    """Return soonest upcoming trigger timestamp across fixed and hourly strategist schedules."""
    fixed = next_session_trigger_ist(now_utc, settings.trigger_times_ist)
    if not getattr(settings, "hourly_strategist", False):
        return fixed
    hourly = next_hourly_trigger_ist(
        now_utc,
        minute_ist=int(getattr(settings, "hourly_strategist_minute_ist", 5) or 5),
    )
    if not fixed:
        return hourly
    return min(fixed, hourly)
