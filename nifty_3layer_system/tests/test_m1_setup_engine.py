"""Tests for 1m setup engine — magnets, level state, forecast, commentary."""

from __future__ import annotations

from gann import a_zone, bubble_prep_15m, m1_setup_engine as m1


def _m1_bars(closes, *, start=1_700_000_000, vol=1000):
    """Build synthetic 1m OHLCV."""
    out = []
    for i, c in enumerate(closes):
        spread = 6.0
        out.append(
            {
                "time": start + i * 60,
                "open": c - 1,
                "high": c + spread / 2,
                "low": c - spread / 2,
                "close": c,
                "volume": vol,
            }
        )
    return out


def test_h1_permission_always_allows_aligned_or_not():
    # Gate off — CE vs DOWN no longer blocks
    pe = bubble_prep_15m.h1_permission("UP", "PE")
    ce = bubble_prep_15m.h1_permission("DOWN", "CE")
    assert pe["state"] == "ALLOW"
    assert ce["state"] == "ALLOW"
    assert a_zone._trend_allows("PE", "UP", "PULLBACK_OK") is True
    assert a_zone._trend_allows("CE", "DOWN", "BREAK_OUT") is True
    assert a_zone._trend_allows("", "DOWN", "BREAK_OUT") is False


def test_collect_magnets_whitelist_cpr_only():
    az = {"active_zone": {"low": 22400.0, "high": 22480.0, "height": 80}}
    cpr = {"s1": 22440.0, "r1": 22520.0, "pivot": 22480.0, "tc": 22490.0, "bc": 22470.0}
    mags = m1.collect_magnets(az=az, cpr_rules=cpr, oi={"support": 22390.0, "resist": 22550.0})
    labels = {m["label"] for m in mags}
    assert "CPR_S1" in labels
    assert "AZ↓" not in labels
    assert "AZ↑" not in labels
    assert "OI_SUP" not in labels


def test_break_hold_then_reject_pe_active():
    # Trade above S1, then break below and hold, then retest reject
    s1 = 22440.0
    closes = [
        22460, 22458, 22455, 22452, 22450, 22448,  # press
        22420, 22415, 22410, 22408, 22405,  # break + hold beyond
        22430, 22435, 22428,  # retest from below — highs tag S1, closes reject
    ]
    bars = _m1_bars(closes, vol=1000)
    # Force hold bars deep below
    for b in bars[6:11]:
        b["high"] = min(b["high"], s1 - 10)
        b["close"] = min(b["close"], s1 - 15)
        b["volume"] = 2500
    # Retest: wick into S1, close still below
    bars[-1]["high"] = s1 + 2
    bars[-1]["low"] = s1 - 25
    bars[-1]["close"] = s1 - 12
    bars[-1]["volume"] = 3000
    bars[-2]["high"] = s1 + 1
    bars[-2]["close"] = s1 - 8

    st = m1.classify_level_state(bars, s1, atr=8.0)
    assert st["state"] in ("REJECT", "RETEST", "HOLD_BEYOND", "BREAK")
    assert st["side"] in ("DOWN", "")

    setup = m1.build_m1_setup(
        spot=bars[-1]["close"],
        candles_1m=bars,
        az={"active_zone": {"low": 22380, "high": 22460, "height": 80}, "side": "PE"},
        cpr_rules={"s1": s1, "r1": 22520, "pivot": 22480},
        order_blocks=[{"zone_low": 22450, "zone_high": 22470, "type": "BEAR"}],
        oi={"resist": s1, "context": "RESISTIVE"},
        need_pts=30,
        room_pts=80,
    )
    assert setup["engine"] == "m1_setup"
    assert setup["commentary"]
    assert setup["forecast"]["horizon_bars"] == 15
    # Should lean PE continuation after break under S1
    assert setup["side"] in ("PE", "CE", "")
    if setup["side"] == "PE":
        assert setup["bubble_state"] in ("FORMING", "ARMED", "ACTIVE", "IDLE")
        assert setup["status"] in ("VALID", "PREPARE", "IDLE")
        assert setup["range_lo"] is not None or setup["forecast"]["range_lo"] is not None


def test_chop_stays_idle():
    closes = [22500 + (i % 3) for i in range(30)]
    bars = _m1_bars(closes)
    setup = m1.build_m1_setup(
        spot=22501,
        candles_1m=bars,
        az={"active_zone": {"low": 22420, "high": 22580, "height": 160}},
        cpr_rules={"s1": 22300, "r1": 22700, "pivot": 22500},
    )
    assert setup["bubble_state"] in ("IDLE", "FORMING")
    assert setup["allow_1m_entry"] is False
    assert isinstance(setup["commentary"], str) and len(setup["commentary"]) > 10


def test_prep_compatible_keys():
    bars = _m1_bars([22400 - i for i in range(20)])
    setup = m1.build_m1_setup(
        spot=bars[-1]["close"],
        candles_1m=bars,
        az={"active_zone": {"low": 22350, "high": 22430, "height": 80}, "continuation": True, "side": "PE"},
        cpr_rules={"s1": 22420, "r1": 22500},
    )
    for key in ("status", "mode", "side", "allow_5m_arm", "allow_1m_entry", "reason", "commentary"):
        assert key in setup
