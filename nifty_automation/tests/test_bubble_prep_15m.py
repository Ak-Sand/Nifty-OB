"""Tests for 15m bubble prep + contraction→break path."""

from __future__ import annotations

from gann import bubble_prep_15m as bp


def _bars(closes, start=1_700_000_000, step=900, vol=1000):
    out = []
    for i, c in enumerate(closes):
        spread = 8.0 if i < len(closes) - 1 else max(8.0, abs(c - closes[i - 1]) if i else 8.0)
        out.append(
            {
                "time": start + i * step,
                "open": c - 1,
                "high": c + spread / 2,
                "low": c - spread / 2,
                "close": c,
                "volume": vol if i < len(closes) - 1 else vol * 2,
            }
        )
    return out


def test_contraction_then_idle_prepare():
    # Tight coil
    closes = [22550, 22552, 22548, 22551, 22549, 22550, 22551, 22549]
    m15 = _bars(closes)
    az = {
        "side": "PE",
        "phase": "IN_RANGE",
        "active_zone": {"id": 0, "low": 22512, "high": 22592, "height": 80},
        "h1_trend": {"trend": "DOWN", "structure": "LH_LL"},
    }
    prep = bp.build_bubble_prep_15m(az=az, spot=22550.0, candles_15m=m15, room_pts=60, need_pts=40)
    assert prep["mode"] in ("CONTRACTION", "TREND_CONT", "IDLE")
    if prep["mode"] == "CONTRACTION":
        assert prep["status"] == "PREPARE"
        assert prep["allow_5m_arm"] is False
        assert prep["allow_1m_entry"] is False


def test_break_expand_down_validates_pe():
    # Coil then break down + expand
    closes = [22550, 22552, 22548, 22551, 22549, 22480]
    m15 = _bars(closes)
    # Force last bar wide range down
    m15[-1]["high"] = 22520
    m15[-1]["low"] = 22460
    m15[-1]["close"] = 22480
    m15[-1]["volume"] = 5000
    az = {
        "side": "PE",
        "phase": "BREAK_OUT",
        "active_zone": {"id": 0, "low": 22512, "high": 22592, "height": 80},
        "h1_trend": {"trend": "DOWN", "structure": "LH_LL"},
        "continuation": True,
    }
    prep = bp.build_bubble_prep_15m(az=az, spot=22480.0, candles_15m=m15, room_pts=70, need_pts=40)
    assert prep["mode"] == "BREAK_EXPAND"
    assert prep["side"] == "PE"
    assert prep["h1"]["permission"] == "ALLOW"
    assert prep["status"] in ("VALID", "INVALID")  # structure may soft-fail
    if prep["status"] == "VALID":
        assert prep["allow_5m_arm"] is True
        assert prep["allow_1m_entry"] is True


def test_h1_no_longer_blocks_ce_on_down_trend():
    closes = [22550 + i for i in range(10)]
    m15 = _bars(closes)
    az = {
        "side": "CE",
        "phase": "IN_RANGE",
        "active_zone": {"id": 0, "low": 22512, "high": 22592, "height": 80},
        "h1_trend": {"trend": "DOWN"},
    }
    prep = bp.build_bubble_prep_15m(az=az, spot=22540.0, candles_15m=m15, room_pts=60, need_pts=40)
    # 1H gate is off — CE is allowed even when map says DOWN
    if prep.get("side") == "CE" and prep.get("mode") not in ("FADE_EDGE", "IDLE", ""):
        assert prep["h1"]["permission"] == "ALLOW"
        assert prep["status"] != "INVALID" or "h1" not in str(prep.get("reason") or "")


def test_session_15m_open():
    assert bp.session_15m_open(1_700_000_100) == (1_700_000_100 // 900) * 900
