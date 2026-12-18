"""Level lifecycle — whitelist magnets, fork at L, target/SL, no AZ/BE/5m."""

from __future__ import annotations

import pytest

from gann import level_lifecycle as ll
from gann import frozen_rulebook as frb
from gann import cockpit_view as cv


def _cpr_rules():
    return {
        "cpr": {
            "pivot": 22520.0,
            "tc": 22540.0,
            "bc": 22500.0,
            "s1": 22480.0,
            "s2": 22450.0,
            "s3": 22420.0,
            "r1": 22560.0,
            "r2": 22590.0,
            "r3": 22620.0,
            "source_high": 22600.0,
            "source_low": 22380.0,
        },
        "weekly_cpr": {
            "pivot": 22573.0,
            "tc": 22590.0,
            "bc": 22497.0,
            "s1": 22470.0,
            "r1": 22610.0,
            "source_high": 22650.0,
            "source_low": 22350.0,
        },
    }


def test_whitelist_has_cpr_s3_r3_and_pd_no_az_be_oi():
    mags = ll.collect_whitelist_magnets(cpr_rules=_cpr_rules())
    labels = {m["label"] for m in mags}
    assert "CPR_S3" in labels
    assert "CPR_R3" in labels
    assert "PDH" in labels and "PDL" in labels
    assert "PWH" in labels and "PWL" in labels
    assert "W_BC" in labels and "W_P" in labels
    assert "AZ_HIGH" not in labels
    assert "BE_PLUS" not in labels
    assert not any(l.startswith("OI_") or l.startswith("OB_") for l in labels)


def test_collect_magnets_delegates_to_whitelist():
    from gann.m1_setup_engine import collect_magnets
    mags = collect_magnets(
        az={"active_zone": {"low": 100.0, "high": 200.0}},
        cpr_rules=_cpr_rules(),
        oi={"support": 22400.0},
        order_blocks=[{"zone_low": 22300, "zone_high": 22310, "type": "bullish"}],
    )
    labels = {m["label"] for m in mags}
    assert "AZ↓" not in labels and "AZ_HIGH" not in labels
    assert "OI_SUP" not in labels
    assert "W_BC" in labels


def test_pick_active_weekly_bc():
    mags = ll.collect_whitelist_magnets(cpr_rules=_cpr_rules())
    active = ll.pick_active_level(22497.0, mags, atr_1m=12.0)
    assert active is not None
    assert active["label"] == "W_BC"


def test_neighbors_up_down_from_bc():
    mags = ll.collect_whitelist_magnets(cpr_rules=_cpr_rules())
    active = {"label": "W_BC", "price": 22497.0}
    up, down = ll.neighbors(22497.0, mags, active=active)
    assert up is not None and _num(up["price"]) > 22497
    assert down is not None and _num(down["price"]) < 22497


def _num(v):
    return float(v)


def test_fork_hold_ce_at_bc():
    # 1m wick below BC, close back above → HOLD CE
    bars = [
        {"time": 1, "open": 22510, "high": 22520, "low": 22490, "close": 22505},
        {"time": 2, "open": 22505, "high": 22515, "low": 22485, "close": 22508},
    ]
    one = ll.classify_1m_at_level(bars, level=22497.0, atr_1m=10.0)
    assert one["decision"] == "HOLD"
    assert one["side"] == "CE"


def test_fork_break_pe_below_bc():
    bars = [
        {"time": 1, "open": 22510, "high": 22515, "low": 22495, "close": 22500},
        {"time": 2, "open": 22500, "high": 22502, "low": 22470, "close": 22475},
    ]
    one = ll.classify_1m_at_level(bars, level=22497.0, atr_1m=10.0)
    assert one["decision"] == "BREAK"
    assert one["side"] == "PE"


def test_fork_wait_chop():
    bars = [
        {"time": 1, "open": 22500, "high": 22505, "low": 22495, "close": 22499},
        {"time": 2, "open": 22499, "high": 22502, "low": 22496, "close": 22498},
    ]
    one = ll.classify_1m_at_level(bars, level=22497.0, atr_1m=10.0)
    assert one["decision"] == "WAIT"


def test_break_already_through():
    assert ll.break_already_through(22558.0, 22500.0, "CE", atr_1m=10.0) is True
    assert ll.break_already_through(22450.0, 22500.0, "PE", atr_1m=10.0) is True
    assert ll.break_already_through(22502.0, 22500.0, "CE", atr_1m=10.0) is False


def test_target_sl_ce_hold_caps_at_40():
    active = {"label": "W_BC", "price": 22497.0}
    up = {"label": "W_P", "price": 22573.0}  # ~76 pts away
    down = {"label": "CPR_TC", "price": 22380.0}
    ticket = ll.size_target_sl(
        side="CE", entry_index=22500.0, active=active, up=up, down=down, path="HOLD",
        delta=0.5,
    )
    assert ticket["ok"]
    assert ticket["target_index"] == 22540.0  # entry + 40
    assert ticket["sl_index"] < 22497.0
    assert ticket["index_pts"] == 40.0
    assert ticket["premium_target_pts"] == pytest.approx(20.0)  # 40 × 0.5
    assert ticket["premium_sl_pts"] > 0


def test_premium_from_delta_clamped_to_band():
    active = {"label": "CPR_BC", "price": 22500.0}
    up = {"label": "CPR_TC", "price": 22540.0}
    down = {"label": "CPR_S1", "price": 22480.0}
    # 40 × 0.4 = 16 → clamp to mandate floor 20
    ticket = ll.size_target_sl(
        side="CE", entry_index=22500.0, active=active, up=up, down=down, path="HOLD",
        delta=0.4,
    )
    assert ticket["ok"]
    assert ticket["index_pts"] == 40.0
    assert ticket["premium_target_pts"] == pytest.approx(20.0)
    # 45 × 0.5 = 22.5 stays in [20,25]
    up2 = {"label": "CPR_R1", "price": 22545.0}
    t2 = ll.size_target_sl(
        side="CE", entry_index=22500.0, active=active, up=up2, down=down, path="HOLD",
        delta=0.5,
    )
    assert t2["ok"]
    assert t2["premium_target_pts"] == pytest.approx(22.5)


def test_short_neighbor_no_index_room():
    active = {"label": "CPR_S2", "price": 22400.0}
    up = {"label": "CPR_S1", "price": 22420.0}  # only 20 pts — too thin
    down = {"label": "CPR_S3", "price": 22350.0}
    ticket = ll.size_target_sl(
        side="CE", entry_index=22400.0, active=active, up=up, down=down, path="HOLD",
        delta=0.5,
    )
    assert ticket["ok"] is False
    assert "no_index_room" in str(ticket.get("reason") or "")


def test_flow_thin_blocks():
    ok, det = ll.flow_supports_side(side="PE", oi={}, order_flow={}, volume=None)
    assert ok is False
    assert "thin" in det.lower() or "need" in det.lower()


def test_fifteen_blocks_counter_trend_hold_ce():
    # 1m HOLD CE wick at BC but 15m DOWN → no place_ok
    bars = [
        {"time": 1_700_000_000, "open": 22510, "high": 22520, "low": 22490, "close": 22505},
        {"time": 1_700_000_060, "open": 22505, "high": 22515, "low": 22485, "close": 22510},
    ]
    life = ll.evaluate_lifecycle(
        spot=22510.0,
        candles_1m=bars,
        cpr_rules=_cpr_rules(),
        atr_1m=10.0,
        oi={"dominant": "CE"},
        order_flow={"bias": "BULLISH"},
        trend_15m="DOWN",
    )
    assert life.get("place_ok") is not True
    assert life.get("side") in ("", None) or life.get("base_side") == "PE"


def test_chase_keeps_already_through_magnet():
    """Spot past CPR_R2 (~100 pts) with 15m UP must not IDLE — chase active L."""
    mags = ll.collect_whitelist_magnets(cpr_rules=_cpr_rules())
    # Force an R2-like magnet near 22845 style: use CPR_R2 from rules (~22590 in fixture)
    # Use spot well above W_P / R levels so touch-band pick fails then chase recovers
    r2 = next((m for m in mags if m["label"] == "CPR_R2"), None)
    assert r2 is not None
    L = float(r2["price"])
    spot = L + 80.0  # past touch band, within chase window
    assert ll.pick_active_level(spot, mags, atr_1m=10.0) is None
    chased = ll.pick_chase_level(spot, mags, side="CE", atr_1m=10.0)
    assert chased is not None
    assert chased.get("chase") is True
    assert float(chased["price"]) <= spot

    bars = [
        {"time": 1, "open": L + 70, "high": L + 85, "low": L + 65, "close": spot},
        {"time": 2, "open": spot - 2, "high": spot + 5, "low": spot - 5, "close": spot},
    ]
    life = ll.evaluate_lifecycle(
        spot=spot,
        candles_1m=bars,
        cpr_rules=_cpr_rules(),
        atr_1m=10.0,
        oi={"dominant": "CE"},
        order_flow={"bias": "BULLISH"},
        volume={"spike": True, "ratio": 1.5, "side": "CE"},
        trend_15m="UP",
    )
    assert life.get("phase") != "IDLE"
    assert life.get("active") is not None
    assert life.get("chase") is True or life.get("path") == "BREAK"
    assert life.get("base_side") == "CE"
    assert "no nearby" not in str(life.get("trigger") or "").lower()


def test_target_sl_pe_break_toward_down():
    active = {"label": "W_BC", "price": 22497.0}
    up = {"label": "W_P", "price": 22573.0}
    down = {"label": "CPR_S2", "price": 22450.0}
    ticket = ll.size_target_sl(
        side="PE", entry_index=22490.0, active=active, up=up, down=down, path="BREAK",
    )
    assert ticket["ok"]
    assert ticket["target_index"] <= 22490.0
    assert ticket["sl_index"] > 22497.0


def test_lifecycle_fork_watch_message():
    # Flat chop well inside band but no wick reclaim / break body
    bars = [
        {"time": 1_700_000_000, "open": 22498, "high": 22499, "low": 22497, "close": 22498},
        {"time": 1_700_000_060, "open": 22498, "high": 22499.5, "low": 22497.5, "close": 22498.2},
    ]
    life = ll.evaluate_lifecycle(
        spot=22498.0,
        candles_1m=bars,
        cpr_rules=_cpr_rules(),
        atr_1m=10.0,
        oi={"dominant": "neutral"},
        trend_15m="UP",
    )
    assert life["decision"] == "WAIT" or life["phase"] in ("FORK_WATCH", "APPROACH", "IDLE")
    assert life.get("place_ok") is not True
    assert "5M" not in str(life.get("trigger") or "")
    assert "5m" not in str(life.get("trigger") or "").lower()


def test_lifecycle_hold_ce_with_flow():
    bars = [
        {"time": 1_700_000_000, "open": 22510, "high": 22520, "low": 22490, "close": 22505},
        {"time": 1_700_000_060, "open": 22505, "high": 22515, "low": 22485, "close": 22510},
    ]
    life = ll.evaluate_lifecycle(
        spot=22510.0,
        candles_1m=bars,
        cpr_rules=_cpr_rules(),
        atr_1m=10.0,
        oi={"dominant": "PE", "pe_oi_change": 100, "ce_oi_change": 10},
        order_flow={"bias": "BULLISH"},
        trend_15m="UP",
    )
    # Near W_BC / CPR_BC cluster
    if life.get("active"):
        assert "5M" not in str(life.get("trigger") or "")


def test_plain_trigger_no_5m_and_already_through():
    pkt = {
        "side": "CE",
        "spot": 22558.0,
        "playbook_detail": {
            "playbook": "BREAK_CAPTURE",
            "mode": "PREBREAK",
            "enter_ok": False,
            "side": "CE",
            "event_level": "CPR_BC",
        },
        "event_price": 22500.0,
    }
    # Attach event price via cpr path used by _event_level — set directly
    trig = cv.plain_trigger(packet=pkt, playbook=pkt["playbook_detail"], bar_tf="5M")
    assert "5M" not in trig
    assert "Break through" in trig or "1M" in trig or "1m" in trig.lower() or "entry open" in trig


def test_m1_trigger_already_through():
    ok, det = frb.m1_trigger_satisfied(
        [{"open": 22550, "high": 22560, "low": 22540, "close": 22555}],
        magnet_price=22500.0,
        path="BREAK",
        side="CE",
        atr_1m=10.0,
        spot=22558.0,
    )
    assert ok is True
    assert "already through" in det.lower()


def test_frozen_magnets_no_be():
    mags = frb.collect_frozen_magnets(cpr_rules=_cpr_rules(), breakeven={"be_up": 22600, "be_dn": 22300})
    labels = {m["label"] for m in mags}
    assert "BE_PLUS" not in labels
    assert "BE_MINUS" not in labels


def test_collect_r3_from_mtf_when_key_levels_omit_r3():
    """Live bug: structure.key_levels had R1/R2 only; mtf.day.current still has r3."""
    rules = {
        "structure": {
            "key_levels": {
                "R1": 22734.12,
                "R2": 22845.53,
                "S1": 22535.12,
                "PDH": 22757.95,
                "PDL": 22558.95,
            }
        },
        "mtf": {
            "day": {
                "slope": "ASCENDING",
                "width": "NORMAL",
                "permission_side": "CE",
                "character": "MILD_DIRECTIONAL",
                "current": {
                    "pivot": 22646.53,
                    "bc": 22634.62,
                    "tc": 22658.45,
                    "s1": 22535.12,
                    "s2": 22447.53,
                    "s3": 22336.12,
                    "r1": 22734.12,
                    "r2": 22845.53,
                    "r3": 22933.12,
                    "source_high": 22757.95,
                    "source_low": 22558.95,
                },
            },
            "week": {
                "slope": "DESCENDING",
                "permission_side": "PE",
                "current": {
                    "pivot": 22520.18,
                    "bc": 22468.93,
                    "tc": 22571.44,
                    "r1": 22860.47,
                    "r2": 23098.23,
                    "r3": 23438.52,
                    "source_high": 22757.95,
                    "source_low": 22179.9,
                },
            },
        },
    }
    mags = ll.collect_whitelist_magnets(cpr_rules=rules)
    labels = {m["label"]: m["price"] for m in mags}
    assert "CPR_R3" in labels
    assert abs(labels["CPR_R3"] - 22933.12) < 0.1
    spot = 22975.0
    active = ll.pick_active_level(spot, mags, atr_1m=12.0)
    if active is None:
        chased = ll.pick_chase_level(spot, mags, side="CE", atr_1m=12.0)
        assert chased is not None
        assert chased["label"] == "CPR_R3"
    else:
        assert active["label"] in ("CPR_R3", "CPR_R2")


def test_regime_sides_flip_with_day_slope():
    bull = {
        "mtf": {
            "day": {"slope": "ASCENDING", "width": "NARROW", "permission_side": "CE", "character": "DIRECTIONAL"},
            "week": {"slope": "ASCENDING", "permission_side": "CE"},
        }
    }
    bear = {
        "mtf": {
            "day": {"slope": "DESCENDING", "width": "NARROW", "permission_side": "PE", "character": "DIRECTIONAL"},
            "week": {"slope": "DESCENDING", "permission_side": "PE"},
        }
    }
    b = ll.allocate_regime_sides(bull)
    assert b["trend_side"] == "CE" and b["mean_reversion_side"] == "PE"
    e = ll.allocate_regime_sides(bear)
    assert e["trend_side"] == "PE" and e["mean_reversion_side"] == "CE"


def test_structure_snapshot_includes_r3():
    from gann.cpr_rule_engine import build_levels, structure_snapshot

    daily = {
        "bc": 22634.0, "tc": 22658.0, "pivot": 22646.0,
        "s1": 22535.0, "s2": 22447.0, "s3": 22336.0,
        "r1": 22734.0, "r2": 22845.0, "r3": 22933.0,
        "source_high": 22757.0, "source_low": 22558.0,
    }
    levels = build_levels(spot=22975.0, daily_cpr=daily, weekly_cpr={})
    snap = structure_snapshot(22975.0, levels)
    assert snap["key_levels"].get("R3") == 22933.0


def _bull_fvg_bars_near(level: float):
    """3-candle bullish FVG just above level + HOLD CE wick reclaim."""
    L = float(level)
    return [
        {"time": 1, "open": L - 5, "high": L + 2, "low": L - 8, "close": L - 1},
        {"time": 2, "open": L + 5, "high": L + 40, "low": L + 4, "close": L + 35},
        {"time": 3, "open": L + 36, "high": L + 42, "low": L + 10, "close": L + 12},
        # reclaim / hold at L
        {"time": 4, "open": L + 5, "high": L + 15, "low": L - 6, "close": L + 8},
    ]


def test_vwap_confirms_side_helper():
    ok, _ = ll.vwap_confirms_side(side="CE", vwap_side="CE")
    assert ok is True
    bad, det = ll.vwap_confirms_side(side="CE", vwap_side="PE")
    assert bad is False
    assert "against" in det.lower()
    ok2, _ = ll.vwap_confirms_side(side="PE", spot=99.0, vwap=100.0)
    assert ok2 is True
    na_ok, na_det = ll.vwap_confirms_side(side="CE", spot=0, vwap=0)
    assert na_ok is False
    assert "n/a" in na_det.lower()


def test_geometry_hp_confluence_and_narrow_neighbors():
    mags = ll.collect_whitelist_magnets(cpr_rules=_cpr_rules())
    # Force R1 near PDH for confluence (PDH=22600, set synthetic)
    for m in mags:
        if m["label"] == "CPR_R1":
            m["price"] = 22595.0
        if m["label"] == "PDH":
            m["price"] = 22600.0
    geo = ll.score_session_geometry(
        mags, width_class="NARROW", atr_phase="Contraction", atr_15m=20.0,
    )
    assert geo["mode"] == "narrow_ext"
    assert geo["hp_r1_pdh"] is True
    boosted = ll.apply_geometry_priority(mags, geo)
    r1 = next(m for m in boosted if m["label"] == "CPR_R1")
    assert int(r1["priority"]) >= 75 + 25
    up, down = ll.prefer_geometry_neighbors(
        None, None, boosted, geo, entry=22520.0,
    )
    assert up is not None and up["label"] == "CPR_R2"
    assert down is not None and down["label"] == "CPR_S2"


def test_place_ok_vwap_not_fvg():
    """Magnet arms on 1m HOLD/BREAK + VWAP agree — FVG not required."""
    rules = _cpr_rules()
    rules["vwap"] = 22490.0  # spot above VWAP → CE
    rules["mtf"] = {
        "day": {
            "slope": "ASCENDING",
            "width": "NORMAL",
            "permission_side": "CE",
            "character": "MILD_DIRECTIONAL",
            "current": rules["cpr"],
        },
        "week": {"slope": "ASCENDING", "permission_side": "CE", "current": rules["weekly_cpr"]},
    }
    L = 22500.0  # CPR_BC
    # HOLD CE at BC without needing FVG shape
    bars = [
        {"time": 1, "open": L + 2, "high": L + 8, "low": L - 5, "close": L + 4},
    ]
    m15 = {
        "trend": "UP",
        "ema5": L - 5,
        "ema12": L + 25,
        "ema_gap": 30,
        "runway_ok": True,
        "target_level": L + 25,
        "target_label": "EMA12",
    }
    life = ll.evaluate_lifecycle(
        spot=L + 4,
        candles_1m=bars,
        cpr_rules=rules,
        atr_1m=10.0,
        oi={"dominant": "CE"},
        order_flow={"bias": "BULLISH"},
        volume={"spike": True, "ratio": 1.5, "side": "CE"},
        trend_15m="UP",
        m15=m15,
    )
    assert life.get("active") is not None
    assert life.get("session_geometry") is not None
    # Must not wait on FVG
    blob = f"{life.get('status_line')} {life.get('trigger')}".lower()
    assert "fvg" not in blob
    # Either place_ok or waiting on VWAP/flow/path — never FVG
    if life.get("vwap_ok") is False:
        assert "vwap" in blob
    elif life.get("path") in ("HOLD", "BREAK") and life.get("side") == "CE":
        assert life.get("fvg") is None


def test_place_ok_blocked_when_vwap_fights():
    rules = _cpr_rules()
    rules["vwap"] = 22600.0  # spot below VWAP while trying CE
    rules["mtf"] = {
        "day": {
            "slope": "ASCENDING",
            "width": "NORMAL",
            "permission_side": "CE",
            "current": rules["cpr"],
        },
        "week": {"slope": "ASCENDING", "permission_side": "CE", "current": rules["weekly_cpr"]},
    }
    L = 22500.0
    bars = [
        {"time": 1, "open": L + 2, "high": L + 8, "low": L - 5, "close": L + 4},
    ]
    life = ll.evaluate_lifecycle(
        spot=L + 4,
        candles_1m=bars,
        cpr_rules=rules,
        atr_1m=10.0,
        oi={"dominant": "CE"},
        order_flow={"bias": "BULLISH"},
        volume={"spike": True, "ratio": 1.5, "side": "CE"},
        trend_15m="UP",
        m15={"trend": "UP", "ema5": L - 5, "ema12": L + 25},
    )
    if life.get("path") in ("HOLD", "BREAK") and life.get("side") == "CE":
        assert life.get("place_ok") is not True
        assert life.get("vwap_ok") is False or "vwap" in str(life.get("status_line") or "").lower()


def test_chase_past_r3_not_idle():
    rules = {
        "cpr": {
            "pivot": 22646.0, "tc": 22658.0, "bc": 22634.0,
            "s1": 22535.0, "s2": 22447.0, "s3": 22336.0,
            "r1": 22734.0, "r2": 22845.0, "r3": 22933.0,
            "source_high": 22757.0, "source_low": 22558.0,
        },
        "mtf": {
            "day": {
                "slope": "ASCENDING",
                "permission_side": "CE",
                "width": "NORMAL",
                "current": {
                    "pivot": 22646.0, "tc": 22658.0, "bc": 22634.0,
                    "r1": 22734.0, "r2": 22845.0, "r3": 22933.0,
                    "s1": 22535.0, "s2": 22447.0, "s3": 22336.0,
                    "source_high": 22757.0, "source_low": 22558.0,
                },
            }
        },
    }
    mags = ll.collect_whitelist_magnets(cpr_rules=rules)
    assert any(m["label"] == "CPR_R3" for m in mags)
    spot = 22975.0
    life = ll.evaluate_lifecycle(
        spot=spot,
        candles_1m=[
            {"time": 1, "open": 22950, "high": 22980, "low": 22940, "close": 22975},
            {"time": 2, "open": 22970, "high": 22985, "low": 22960, "close": 22975},
        ],
        cpr_rules=rules,
        atr_1m=12.0,
        trend_15m="UP",
        m15={"trend": "UP", "ema5": 22940.0, "ema12": 22900.0, "target_level": 22900.0, "target_label": "EMA12"},
    )
    assert life.get("phase") != "IDLE" or life.get("active") is not None
    assert "no nearby" not in str(life.get("status_line") or "").lower()
    assert "no nearby" not in str(life.get("trigger") or "").lower()
    assert any(m["label"] == "CPR_R3" for m in (life.get("magnets") or []))
