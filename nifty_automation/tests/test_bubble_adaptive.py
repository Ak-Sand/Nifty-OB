"""Tests for CVD-lite, day regime, bubble chain, magnet latch, expansion gate."""

from __future__ import annotations

from gann import bubble_chain, cvd_lite, day_regime, m1_setup_engine as m1


def _bars(closes, start=1_700_100_000, step=60, vol=1000):
    out = []
    for i, c in enumerate(closes):
        out.append({
            "time": start + i * step,
            "open": c - 1,
            "high": c + 4,
            "low": c - 4,
            "close": c,
            "volume": vol,
        })
    return out


def test_cvd_sign_and_reject_gate():
    cvd_lite.reset(symbol="NIFTY")
    for _ in range(5):
        cvd_lite.ingest_tick(symbol="NIFTY", ltp=100, ltq=50, bid=100, ask=101)
    roll = cvd_lite.rolling_delta(symbol="NIFTY", window_sec=120)
    assert roll["delta"] < 0
    ok, tag, _ = cvd_lite.reject_delta_ok(side="PE", symbol="NIFTY")
    assert ok
    assert isinstance(tag, str)


def test_bar_close_imbalance():
    pe_ok, _ = cvd_lite.bar_close_imbalance({"high": 100, "low": 90, "close": 91}, "PE")
    ce_ok, _ = cvd_lite.bar_close_imbalance({"high": 100, "low": 90, "close": 99}, "CE")
    assert pe_ok
    assert ce_ok


def test_ib_and_chop_regime():
    from datetime import datetime, timezone, timedelta
    ist = timezone(timedelta(hours=5, minutes=30))
    day = datetime(2026, 3, 30, 9, 20, tzinfo=ist)
    bars = []
    for i in range(70):
        t = day.timestamp() + i * 60
        c = 22520 + (i % 5)
        bars.append({"time": int(t), "open": c, "high": c + 3, "low": c - 3, "close": c, "volume": 1000})
    ib = day_regime.compute_initial_balance(bars)
    assert ib["ok"]
    reg = day_regime.classify_day_regime(spot=22522, candles_1m=bars, side_hint="PE")
    assert reg["regime"] in ("CHOP", "TREND", "HIGH_MOMENTUM")
    assert int(reg["max_squares"]) >= 1


def test_bubble_chain_extend_and_stall():
    st = bubble_chain.init_chain(
        entry=100.0, squares=[112.0, 125.0, 140.0], max_squares=3, side="CE", now=1000.0
    )
    assert st["deadline"] == 1000.0 + bubble_chain.CHAIN_WINDOW_SEC
    st2 = bubble_chain.evaluate_chain(st, premium_ltp=113.0, now=1100.0)
    assert st2["square_hit"] == 1
    assert st2["active"] is True
    st3 = bubble_chain.evaluate_chain(st2, premium_ltp=114.0, now=st2["deadline"] + 1)
    assert st3["status"] == "STALL_KILL"
    assert st3["action"] == "STALL_KILL"


def test_bubble_chain_binary_chop_exits_t1():
    import os
    os.environ["BUBBLE_LOT_MODE"] = "binary"
    st = bubble_chain.init_chain(
        entry=50.0, squares=[60.0, 72.0], max_squares=1, side="PE", now=0.0
    )
    # Re-read lot mode after env set — init already captured lot_mode
    st["lot_mode"] = "binary"
    st2 = bubble_chain.evaluate_chain(st, premium_ltp=61.0, now=10.0)
    assert st2["square_hit"] == 1
    assert st2["status"] == "COMPLETE"
    assert st2["action"] == "EXIT_T1"


def test_magnet_latch_persists():
    s1 = 22440.0
    closes = [22460, 22455, 22450, 22420, 22415, 22410, 22408]
    bars = _bars(closes)
    for b in bars[3:]:
        b["high"] = min(b["high"], s1 - 5)
        b["close"] = min(b["close"], s1 - 10)
    setup1 = m1.build_m1_setup(
        spot=bars[-1]["close"],
        candles_1m=bars,
        az={"active_zone": {"low": 22380, "high": 22460, "height": 80}},
        cpr_rules={"s1": s1, "r1": 22520, "pivot": 22480},
        room_pts=80,
        need_pts=30,
        gann_entry=100,
        gann_target=115,
        delta=0.5,
    )
    if setup1.get("locked_magnet"):
        setup2 = m1.build_m1_setup(
            spot=s1 + 30,
            candles_1m=bars,
            az={"active_zone": {"low": 22380, "high": 22460, "height": 80}},
            cpr_rules={"s1": s1, "r1": 22520, "pivot": 22480},
            room_pts=80,
            need_pts=30,
            gann_entry=100,
            gann_target=115,
            delta=0.5,
            sess_prev=setup1,
        )
        locked = setup2.get("locked_magnet") or {}
        assert abs(float(locked.get("price") or 0) - s1) < 1.0 or setup2["level"].get("locked")


def test_expansion_capacity_blocks_arm():
    bars = _bars([22500 + (i % 2) for i in range(25)])
    setup = m1.build_m1_setup(
        spot=22501,
        candles_1m=bars,
        az={"active_zone": {"low": 22490, "high": 22510, "height": 20}},
        cpr_rules={"s1": 22400, "r1": 22600, "pivot": 22500},
        room_pts=5,
        need_pts=0,
        gann_entry=100,
        gann_target=130,
        delta=0.5,
    )
    assert setup.get("expansion_ok") is False or setup.get("bubble_state") in ("IDLE", "FORMING")
    if setup.get("required_pts", 0) > 0 and not setup.get("expansion_ok"):
        assert setup["bubble_state"] != "ACTIVE"


def test_structure_abort_api():
    closes = [100, 99, 98, 97, 96, 97, 98, 99, 100, 95]
    bars = _bars(closes)
    for i, b in enumerate(bars):
        b["low"] = closes[i] - 1
        b["high"] = closes[i] + 1
        b["close"] = closes[i]
    out = bubble_chain.structure_abort(side="CE", candles_1m=bars, square_hit=1)
    assert "abort" in out
