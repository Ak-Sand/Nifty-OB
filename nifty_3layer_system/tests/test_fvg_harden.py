"""Hardened 1m FVG: unmitigated, break-linked, min height, B volume."""

from __future__ import annotations

from gann import level_lifecycle as ll


def _bar(o, h, l, c, vol=0.0, t=0):
    return {"open": o, "high": h, "low": l, "close": c, "volume": vol, "time": t}


def test_valid_bull_fvg_unfilled_break_linked():
    L = 23020.0
    # A below L, B through L with vol, C leaves gap above A.high
    bars = [
        _bar(23000, 23010, 22995, 23005, 1000, 1),
        _bar(23005, 23015, 23000, 23012, 1100, 2),
        _bar(23010, 23018, 23008, 23015, 1050, 3),
        # A
        _bar(23015, 23022, 23010, 23018, 1200, 4),
        # B impulse through L
        _bar(23018, 23045, 23016, 23040, 2500, 5),
        # C — low > A.high → bull FVG
        _bar(23040, 23050, 23028, 23048, 1300, 6),
    ]
    fvg, reject = ll.scan_fvg_zone(bars, direction="CE", near_level=L, atr_1m=10.0)
    assert reject == ""
    assert fvg is not None
    assert fvg["side"] == "CE"
    assert fvg["mitigated"] is False
    assert fvg["break_linked"] is True
    assert fvg["height"] >= 3.0
    assert fvg["gap_low"] == 23022.0  # A.high
    assert fvg["gap_high"] == 23028.0  # C.low


def test_filled_fvg_rejected():
    L = 23020.0
    bars = [
        _bar(23010, 23022, 23008, 23018, 1200, 1),  # A
        _bar(23018, 23045, 23016, 23040, 2500, 2),  # B
        _bar(23040, 23050, 23028, 23048, 1300, 3),  # C — FVG 23022-23028
        _bar(23030, 23035, 23020, 23022, 1400, 4),  # fills: low <= gap_lo
    ]
    fvg, reject = ll.scan_fvg_zone(bars, direction="CE", near_level=L, atr_1m=10.0)
    assert fvg is None
    assert reject == "filled"
    assert "filled" in ll.fvg_status_message(reject, lab="CPR_R4", side="CE").lower()


def test_not_on_break_rejected():
    L = 23020.0
    # Gap far above L but B never trades through L (entirely above L already)
    # Wait: gap_beyond = gap_lo >= L would pass. Need gap near L but B doesn't cross
    # and gap not beyond L — e.g. gap straddling below L somehow hard for bull.
    # Bull gap with gap_lo < L (gap partly below L) and B entirely below L:
    bars = [
        _bar(22990, 23000, 22985, 22995, 1200, 1),  # A high 23000
        _bar(22995, 23005, 22990, 23000, 2500, 2),  # B entirely below L=23020
        _bar(23000, 23010, 23006, 23008, 1300, 3),  # C low 23006 > A.high → gap 23000-23006
    ]
    # mid ~23003 within 80 of L; gap_lo 23000 < L so not gap_beyond; B doesn't cross L
    fvg, reject = ll.scan_fvg_zone(bars, direction="CE", near_level=L, atr_1m=10.0)
    assert fvg is None
    assert reject == "not_on_break"


def test_too_small_rejected():
    L = 23020.0
    bars = [
        _bar(23010, 23022, 23008, 23018, 1200, 1),  # A
        _bar(23018, 23040, 23016, 23035, 2500, 2),  # B through L
        _bar(23035, 23042, 23023, 23040, 1300, 3),  # C low 23023 → height 1 pt
    ]
    fvg, reject = ll.scan_fvg_zone(bars, direction="CE", near_level=L, atr_1m=20.0)
    # min height = max(3, 0.35*20)=7 → reject
    assert fvg is None
    assert reject == "too_small"


def test_needs_vol_when_impulse_thin():
    L = 23020.0
    bars = [
        _bar(23000, 23010, 22995, 23005, 2000, 1),
        _bar(23005, 23015, 23000, 23012, 2000, 2),
        _bar(23010, 23018, 23008, 23015, 2000, 3),
        _bar(23015, 23022, 23010, 23018, 2000, 4),  # A
        _bar(23018, 23045, 23016, 23040, 500, 5),   # B thin vs median 2000
        _bar(23040, 23050, 23028, 23048, 2000, 6),  # C
    ]
    fvg, reject = ll.scan_fvg_zone(bars, direction="CE", near_level=L, atr_1m=10.0)
    assert fvg is None
    assert reject == "needs_vol"


def test_vol_soft_pass_when_missing():
    L = 23020.0
    bars = [
        _bar(23015, 23022, 23010, 23018, 0, 1),  # A no vol
        _bar(23018, 23045, 23016, 23040, 0, 2),  # B
        _bar(23040, 23050, 23028, 23048, 0, 3),  # C
    ]
    fvg, reject = ll.scan_fvg_zone(bars, direction="CE", near_level=L, atr_1m=10.0)
    assert fvg is not None
    assert reject == ""
    assert fvg["vol_ok"] is True


def test_detect_fvg_zone_wrapper():
    L = 23020.0
    bars = [
        _bar(23015, 23022, 23010, 23018, 1200, 1),
        _bar(23018, 23045, 23016, 23040, 2500, 2),
        _bar(23040, 23050, 23028, 23048, 1300, 3),
    ]
    assert ll.detect_fvg_zone(bars, direction="CE", near_level=L, atr_1m=10.0) is not None
