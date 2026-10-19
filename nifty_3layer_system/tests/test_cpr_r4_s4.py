"""CPR floor-extension R4/S4 — calc, magnets, chase past R3."""

from __future__ import annotations

from gann.cpr import calculate_cpr, ensure_r4_s4
from gann import level_lifecycle as ll
from gann import m1_setup_engine as m1
from gann.cpr_rule_engine import build_levels, structure_snapshot


def test_calculate_cpr_emits_r4_s4():
    # Prior day matching live NIFTY source approx
    high, low, close = 22757.95, 22558.95, 22622.7
    cpr = calculate_cpr(high, low, close)
    assert abs(cpr["r3"] - (high + 2.0 * (cpr["pivot"] - low))) < 0.02
    assert abs(cpr["r4"] - (high + 3.0 * (cpr["pivot"] - low))) < 0.02
    assert abs(cpr["s4"] - (low - 3.0 * (high - cpr["pivot"]))) < 0.02
    assert cpr["r4"] > cpr["r3"] > cpr["r2"]
    assert cpr["s4"] < cpr["s3"] < cpr["s2"]
    # Tape check: R4 ≈ 23020
    assert abs(cpr["r4"] - 23020.69) < 1.0


def test_ensure_r4_s4_fills_missing():
    raw = {
        "pivot": 22646.53,
        "source_high": 22757.95,
        "source_low": 22558.95,
        "r3": 22933.12,
    }
    filled = ensure_r4_s4(raw)
    assert filled["r4"] > filled["r3"]
    assert filled["s4"] < filled["source_low"]


def test_structure_and_collect_include_r4():
    daily = calculate_cpr(22757.95, 22558.95, 22622.7)
    levels = build_levels(spot=23018.0, daily_cpr=daily, weekly_cpr={})
    snap = structure_snapshot(23018.0, levels)
    assert "R4" in snap["key_levels"]
    assert "S4" in snap["key_levels"]

    rules = {
        "cpr": {k: v for k, v in daily.items() if k != "r4"},  # omit r4 — ensure fills
        "mtf": {
            "day": {
                "slope": "ASCENDING",
                "permission_side": "CE",
                "current": {k: v for k, v in daily.items() if k != "r4"},
            }
        },
        "structure": {"key_levels": {"R3": daily["r3"], "R2": daily["r2"]}},
    }
    mags = ll.collect_whitelist_magnets(cpr_rules=rules)
    r4 = next((m for m in mags if m["label"] == "CPR_R4"), None)
    assert r4 is not None
    assert abs(r4["price"] - daily["r4"]) < 0.1


def test_spot_at_r4_active_not_r3():
    daily = calculate_cpr(22757.95, 22558.95, 22622.7)
    rules = {
        "cpr": daily,
        "mtf": {
            "day": {
                "slope": "ASCENDING",
                "permission_side": "CE",
                "width": "NORMAL",
                "current": daily,
            }
        },
    }
    mags = ll.collect_whitelist_magnets(cpr_rules=rules)
    spot = 23018.0
    active = ll.pick_active_level(spot, mags, atr_1m=12.0)
    if active is None:
        active = ll.pick_chase_level(spot, mags, side="CE", atr_1m=12.0)
    assert active is not None
    assert active["label"] == "CPR_R4"
    assert abs(active["price"] - daily["r4"]) < 1.0

    life = ll.evaluate_lifecycle(
        spot=spot,
        candles_1m=[
            {"open": 23000, "high": 23025, "low": 22990, "close": spot},
            {"open": 23010, "high": 23030, "low": 23000, "close": spot},
        ],
        cpr_rules=rules,
        atr_1m=12.0,
        trend_15m="UP",
        m15={"trend": "UP", "ema5": 22980.0, "ema12": 22940.0, "target_level": 22940.0},
    )
    assert life.get("active") is not None
    assert life["active"]["label"] == "CPR_R4"
    assert "CPR_R3" not in str(life.get("status_line") or "") or "CPR_R4" in str(
        life.get("status_line") or ""
    )
    assert "no nearby" not in str(life.get("status_line") or "").lower()


def test_lock_r3_stale_at_r4():
    daily = calculate_cpr(22757.95, 22558.95, 22622.7)
    mags = ll.collect_whitelist_magnets(cpr_rules={"cpr": daily})
    locked = {"price": daily["r3"], "label": "CPR_R3", "kind": "CPR", "until": 9e12}
    assert m1.lock_stale_vs_next(spot=23018.0, locked=locked, magnets=mags) is True
    mag, meta = m1.resolve_locked_magnet(
        spot=23018.0,
        magnets=mags,
        level_state_probe={"state": "HOLD_BEYOND"},
        sess_prev={"locked_magnet": locked},
        now_ts=1_000_000.0,
    )
    assert mag is not None
    assert mag.get("label") == "CPR_R4" or abs(float(mag.get("price") or 0) - daily["r4"]) < 2.0
