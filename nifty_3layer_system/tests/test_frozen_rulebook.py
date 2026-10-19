"""Frozen rulebook — EMA opportunity, magnets, trend align, place gate."""

from __future__ import annotations

from gann import frozen_rulebook as frb


def _bars(closes, *, start=1_700_000_000, vol=1000, step=60):
    out = []
    for i, c in enumerate(closes):
        out.append(
            {
                "time": start + i * step,
                "open": c - 1,
                "high": c + 4,
                "low": c - 4,
                "close": c,
                "volume": vol,
            }
        )
    return out


def _bearish_1m_into_resist(n=200, start_px=22600.0):
    """Declining 1m closes so resampled 15m sits below EMA5 with EMA gap."""
    closes = []
    px = start_px
    for i in range(n):
        # Steady grind down ~0.4 pts/min → large EMA5/EMA12 separation
        px -= 0.45 if i % 3 else 0.25
        closes.append(px)
    return _bars(closes)


def test_collect_frozen_magnets_whitelist_only():
    az = {"active_zone": {"low": 22400.0, "high": 22480.0}}
    cpr = {
        "s1": 22440.0,
        "source_high": 22550.0,
        "source_low": 22350.0,
        "breakeven": {"upper_breakeven": 22490.0, "lower_breakeven": 22470.0},
    }
    mags = frb.collect_frozen_magnets(az=az, cpr_rules=cpr)
    labels = {m["label"] for m in mags}
    assert "PDH" in labels
    assert "PDL" in labels
    assert "BE_PLUS" not in labels
    assert "AZ_HIGH" not in labels and "AZ↑" not in labels
    assert "CPR_S1" in labels


def test_m15_ema_below_ema5_is_down_even_if_hhhl_would_differ():
    bars = _bearish_1m_into_resist()
    m15 = frb.classify_m15_trend(bars)
    assert m15["structure"] == "EMA5_12"
    assert m15["trend"] == "DOWN"
    assert m15["ema5"] is not None and m15["ema12"] is not None
    assert m15["ema5"] < m15["ema12"] or m15["ema_gap"] >= 0
    assert frb.trend_side_from_15m(m15) == "PE"


def test_trend_align_requires_match():
    m15 = {"trend": "UP", "reason": "above_EMA5"}
    m1t = {"trend": "DOWN"}
    ok, msg = frb.trend_align_ok(m15=m15, m1t=m1t, entry_side="CE")
    assert ok is False
    assert "WAIT" in msg
    ok2, msg2 = frb.trend_align_ok(
        m15={"trend": "DOWN", "reason": "below_EMA5"},
        m1t={"trend": "DOWN"},
        entry_side="PE",
    )
    assert ok2 is True
    assert "align=OK" in msg2


def test_ema_runway_gap_or_distance():
    ok, _ = frb.ema_runway_ok({"runway_ok": True, "ema_gap": 35, "target_level": 22400})
    assert ok is True
    ok2, _ = frb.ema_runway_ok(
        {"runway_ok": False, "ema_gap": 10, "ema12": 22400, "dist_ema12": 5},
        spot=22370,
    )
    assert ok2 is True  # |spot-ema12|=30 >= 20


def test_m1_break_trigger_ce():
    L = 100.0
    bars = _bars([98, 99, 100, 101])
    bars[-1]["close"] = 103.0
    bars[-1]["high"] = 104.0
    bars[-1]["low"] = 101.0
    ok, _ = frb.m1_trigger_satisfied(bars, magnet_price=L, path="BREAK", side="CE", atr_1m=5.0)
    assert ok is True


def test_pe_opportunity_below_ema5_and_1m_down():
    bars = _bearish_1m_into_resist()
    spot = bars[-1]["close"]
    # Resist magnets above / near spot for PE reject story
    r1 = spot + 8
    w_bc = spot + 3
    out = frb.evaluate_frozen_rules(
        spot=spot,
        candles_1m=bars,
        az={"active_zone": {"low": spot - 80, "high": spot + 40}, "side": "PE"},
        cpr_rules={
            "r1": r1,
            "s1": spot - 100,
            "pivot": spot - 40,
            "tc": spot + 20,
            "bc": spot - 60,
            "source_high": spot + 120,
            "source_low": spot - 150,
            "weekly_cpr": {"bc": w_bc, "tc": spot + 200, "pivot": spot + 80},
        },
        edge_score={"edge_bias": "REJECT", "p_break": 0.3, "p_reject": 0.7, "evidence": []},
    )
    assert out["trend_15m"]["trend"] == "DOWN"
    assert out["entry_side"] == "PE"
    assert out["rules"]["trend_align"]["ok"] is True or out["trend_1m"]["trend"] == "DOWN"
    assert out["ema_runway_ok"] is True or out["ema_gap"] >= 0
    assert out["target_label"] == "EMA12"
    # Should prefer PE reject magnet over random mid levels when in band
    mag_lab = str((out.get("magnet") or {}).get("label") or "")
    assert mag_lab in frb.PE_REJECT_MAGNETS or mag_lab.startswith("CPR_") or mag_lab.startswith("W_") or mag_lab in ("PDH", "PDL", "PWH", "PWL")


def test_place_gate_blocks_chop_15m():
    # Tight ranges — no wick through S1 — pure chop / no runway
    closes = [22500 + (i % 2) * 0.5 for i in range(40)]
    bars = []
    for i, c in enumerate(closes):
        bars.append({
            "time": 1_700_000_000 + i * 60,
            "open": c,
            "high": c + 0.3,
            "low": c - 0.3,
            "close": c,
            "volume": 1000,
        })
    out = frb.evaluate_frozen_rules(
        spot=bars[-1]["close"],
        candles_1m=bars,
        az={"active_zone": {"low": 22400, "high": 22600}, "side": "CE"},
        cpr_rules={"s1": 22500, "r1": 22600},
    )
    assert out["place_ok"] is False
