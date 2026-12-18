"""CPR-only engine — place_ok at all levels; Gann cannot BUY; weekly damp; no Gann plan."""

from __future__ import annotations

from gann import cockpit_view as cv
from gann import cpr_manage
from gann import level_lifecycle as ll


def _daily():
    return {
        "pivot": 22646.0,
        "tc": 22658.0,
        "bc": 22634.0,
        "s1": 22535.0,
        "s2": 22447.0,
        "s3": 22336.0,
        "s4": 22220.0,
        "r1": 22734.0,
        "r2": 22845.0,
        "r3": 22933.0,
        "r4": 23050.0,
        "source_high": 22757.0,
        "source_low": 22558.0,
    }


def _rules(*, week_slope="ASCENDING", spot_vs="ABOVE_wTC", week_cpr=None):
    daily = _daily()
    wc = week_cpr or {
        "pivot": 22500.0,
        "tc": 22600.0,
        "bc": 22400.0,
        "r1": 22800.0,
        "s1": 22200.0,
    }
    return {
        "cpr": daily,
        "mtf": {
            "day": {
                "slope": "ASCENDING",
                "permission_side": "CE",
                "width": "NORMAL",
                "character": "MILD_DIRECTIONAL",
                "current": daily,
            },
            "week": {
                "slope": week_slope,
                "permission_side": "CE" if week_slope == "ASCENDING" else "PE",
                "spot_vs_week": spot_vs,
                "current": wc,
            },
        },
        "structure": {
            "key_levels": {
                "R1": daily["r1"],
                "R2": daily["r2"],
                "R3": daily["r3"],
                "R4": daily["r4"],
                "S1": daily["s1"],
                "S2": daily["s2"],
                "PDH": daily["source_high"],
                "PDL": daily["source_low"],
                "wR1": wc["r1"],
                "wTC": wc["tc"],
                "wBC": wc["bc"],
            }
        },
        "weekly": wc,
        "weekly_cpr": wc,
    }


def _fvg_ce_bars(L: float):
    """Minimal 1m path that yields HOLD/BREAK + CE FVG near L (hardened scanner)."""
    # Prior bars + impulse B that gaps above L
    return [
        {"open": L - 40, "high": L - 20, "low": L - 50, "close": L - 25, "volume": 1000},
        {"open": L - 25, "high": L - 10, "low": L - 30, "close": L - 12, "volume": 1100},
        {"open": L - 12, "high": L + 5, "low": L - 15, "close": L + 2, "volume": 2000},  # A
        {"open": L + 2, "high": L + 35, "low": L + 1, "close": L + 30, "volume": 5000},  # B break
        {"open": L + 30, "high": L + 40, "low": L + 28, "close": L + 38, "volume": 3000},  # C gap
        {"open": L + 38, "high": L + 42, "low": L + 35, "close": L + 40, "volume": 2500},
    ]


def test_magnets_include_all_whitelist_levels():
    mags = ll.collect_whitelist_magnets(cpr_rules=_rules())
    labels = {m["label"] for m in mags}
    for lab in ("CPR_R1", "CPR_S2", "PDH", "W_R1", "CPR_R4", "CPR_S4"):
        assert lab in labels, f"missing {lab} in {labels}"


def test_week_location_permission_and_line():
    rules = _rules(week_slope="DESCENDING", spot_vs="ABOVE_wTC")
    # Above wTC + DESC → no strong CE prefer from location; ASC+above prefers CE
    w = ll.week_location_permission(_rules(week_slope="ASCENDING", spot_vs="ABOVE_wTC"), spot=23000)
    assert w["spot_vs_week"] == "ABOVE_wTC"
    assert w["prefer_side"] == "CE"
    assert w["damp_continuation"] is False
    assert "Week ASC" in w["week_line"]

    inside = ll.week_location_permission(
        _rules(week_slope="ASCENDING", spot_vs="INSIDE_wCPR"),
        spot=22500,
    )
    assert inside["damp_continuation"] is True
    assert inside["spot_vs_week"] == "INSIDE_wCPR"


def test_weekly_inside_damps_ce_chase():
    """INSIDE_wCPR + chase BREAK must not place_ok for TREND continuation."""
    rules = _rules(week_slope="ASCENDING", spot_vs="INSIDE_wCPR")
    # Spot well above R3 → chase toward higher magnet
    life = ll.evaluate_lifecycle(
        spot=22980.0,
        candles_1m=_fvg_ce_bars(22933.0),
        cpr_rules=rules,
        atr_1m=12.0,
        trend_15m="UP",
        m15={"trend": "UP", "ema5": 22940.0, "ema12": 22900.0},
        oi={"bias": "CE", "ok": True},
        order_flow={"side": "CE", "ok": True},
        volume={"spike": True, "ok": True},
    )
    assert life.get("damp_continuation") is True or life.get("regime", {}).get("damp_continuation")
    # If it would have been a chase BREAK TREND, place_ok must be False
    if life.get("chase") and life.get("path") == "BREAK" and life.get("leg") == "TREND":
        assert life.get("place_ok") is False
        assert "damp" in str(life.get("trigger") or "").lower() or "INSIDE" in str(life.get("trigger") or "")
        # Wait status is intraday — never dump week_line into status_line
        st = str(life.get("status_line") or "")
        assert "Week ASC" not in st and "Week DESC" not in st
        assert "ABOVE_w" not in st and "INSIDE_w" not in st
        assert "damp" in st.lower() or "wait" in st.lower()


def test_weekly_active_tagged():
    rules = _rules()
    mags = ll.collect_whitelist_magnets(cpr_rules=rules)
    w = next(m for m in mags if m["label"] == "W_R1")
    life = ll.evaluate_lifecycle(
        spot=w["price"],
        candles_1m=_fvg_ce_bars(w["price"]),
        cpr_rules=rules,
        atr_1m=12.0,
        magnets=[w],
        trend_15m="UP",
        m15={"trend": "UP", "ema5": w["price"] - 20, "ema12": w["price"] - 40},
    )
    act = life.get("active") or {}
    assert act.get("tag") == "WEEKLY" or act.get("kind") == "WEEKLY"
    assert life.get("week_line")
    assert "L=" in str(life.get("week_line") or "")


def test_gann_packet_cannot_force_buy():
    """square_scalp ARMED/ENTER must not yield BUY without lifecycle place_ok."""
    packet = {
        "symbol": "NIFTY",
        "spot": 22975.0,
        "timing": "ENTER",
        "when": "TRIGGERED",
        "active_engine": "gann_square",
        "square_scalp": {
            "ok": True,
            "side": "CE",
            "strike": 23000,
            "entry": 144,
            "target": 169,
            "premium_plan": {
                "engine": "gann_square",
                "entry": 144,
                "target": 169,
                "step_tag": "pe_gann2→pe_gann3",
            },
        },
        "move_bubble": {"status": "ARMED", "active": True},
        "m1_setup": {
            "frozen_rulebook": {
                "place_ok": False,
                "entry_side": "CE",
                "lifecycle": {
                    "place_ok": False,
                    "active": {"label": "CPR_R3", "price": 22933.0},
                    "side": "CE",
                    "phase": "FORK_WATCH",
                },
            }
        },
        "best": {"side": "CE", "strike": 23000, "premium": 144},
    }
    state = cv.resolve_state(packet, open_position=False)
    assert state != "BUY"


def test_place_ok_lifecycle_only_in_resolve():
    packet = {
        "symbol": "NIFTY",
        "spot": 22975.0,
        "timing": "WAIT",
        "m1_setup": {
            "frozen_rulebook": {
                "place_ok": True,
                "entry_side": "CE",
                "lifecycle": {
                    "place_ok": True,
                    "side": "CE",
                    "active": {"label": "CPR_R1", "price": 22734.0},
                    "phase": "ENTRY_CE",
                },
            }
        },
    }
    assert cv.resolve_state(packet, open_position=False) == "BUY"


def test_cockpit_slim_has_fvg_reject_and_no_gann_engine():
    packet = {
        "symbol": "NIFTY",
        "spot": 22975.0,
        "active_engine": "gann_square",
        "ltp_ce": 110.0,
        "atm_strike": 23000.0,
        "square_scalp": {
            "ok": True,
            "premium_plan": {"engine": "gann_square", "entry": 144, "target": 169, "step_tag": "x"},
        },
        "candidate": {"strike": 23000.0, "side": "CE", "premium": 110.0, "delta": 0.45},
        "m1_setup": {
            "frozen_rulebook": {
                "place_ok": False,
                "entry_side": "CE",
                "lifecycle": {
                    "phase": "FORK_WATCH",
                    "active": {"label": "CPR_R4", "price": 23050.0, "kind": "CPR"},
                    "side": "CE",
                    "place_ok": False,
                    "fvg": None,
                    "fvg_reject": "mitigated",
                    "regime": {
                        "trend_side": "CE",
                        "week_slope": "DESCENDING",
                        "spot_vs_week": "ABOVE_wTC",
                        "week_line": "Week DESC · ABOVE_wTC",
                    },
                    "week_line": "Week DESC · ABOVE_wTC · L=CPR_R4",
                    "up_magnet": {"label": "CPR_R4", "price": 23050.0},
                    "down_magnet": {"label": "CPR_R3", "price": 22933.0},
                    "status_line": "Wait — FVG mitigated",
                    "trigger": "At CPR_R4 — FVG mitigated",
                    "magnets": [
                        {"label": "CPR_R4", "price": 23050.0},
                        {"label": "CPR_R3", "price": 22933.0},
                    ],
                },
                "rules": {},
            }
        },
    }
    # enrich_cockpit path via build_cockpit if available
    life = packet["m1_setup"]["frozen_rulebook"]["lifecycle"]
    plan = cv._cpr_pilot_premium_plan(
        packet=packet, candidate=packet["candidate"], side="CE", life=life, spot=22975.0,
    )
    assert plan["engine"] == "cpr_pilot"
    assert plan.get("gann2") is None
    enriched = cv._enrich_cpr_status(life, 22975.0)
    # Week CPR must not appear in status (muted Week meta only)
    assert "Week" not in enriched
    assert "ABOVE_w" not in enriched
    assert "CPR_R4" in enriched or "mitigated" in enriched.lower() or "FVG" in enriched
    assert "mitigated" in enriched.lower() or "FVG" in enriched


def test_cpr_manage_magnet_fail_and_trail():
    entry = {"label": "CPR_R2", "price": 22845.0, "kind": "CPR"}
    prior = {"label": "CPR_R1", "price": 22734.0, "kind": "CPR"}
    tgt = {"label": "CPR_R3", "price": 22933.0, "kind": "CPR"}
    fail = cpr_manage.evaluate_cpr_manage(
        side="CE",
        spot=22800.0,  # back below R2
        entry_index=22850.0,
        entry_premium=100.0,
        premium_ltp=90.0,
        entry_magnet=entry,
        target_magnet=tgt,
        magnets=[prior, entry, tgt],
        atr_1m=10.0,
    )
    # Magnet fail is advisory — never steals the SL exit claim
    assert fail["should_flatten"] is False
    assert fail.get("advisory") is True
    assert "magnet_fail" in str(fail["reason"])

    # Without stamped entry magnet, never false-fire on live PDH
    no_stamp = cpr_manage.evaluate_cpr_manage(
        side="PE",
        spot=23050.0,
        entry_premium=53.0,
        premium_ltp=51.0,
        entry_magnet=None,
        atr_1m=10.0,
    )
    assert no_stamp["should_flatten"] is False
    assert "magnet_fail" not in str(no_stamp.get("reason") or "")

    trail = cpr_manage.evaluate_cpr_manage(
        side="CE",
        spot=22900.0,  # progressed, not at target yet
        entry_index=22850.0,
        entry_premium=100.0,
        premium_ltp=120.0,
        delta=0.5,
        entry_magnet=entry,
        target_magnet=tgt,
        magnets=[prior, entry, tgt],
        current_sl=95.0,
        atr_1m=10.0,
    )
    assert trail.get("trail_sl") is not None
    assert trail["action"] in ("TRAIL_CPR", "HOLD", "TRAIL_BE_FVG")
    if trail["action"] == "TRAIL_CPR":
        assert trail["trail_sl"] >= 95.0


def test_maybe_exit_open_cpr_never_flattens_on_live_active():
    """Regression: PE fill + live active PDH must not MAGNET_FAIL-flatten."""
    from gann import auto_live_entry as ale

    out = ale.maybe_exit_open(
        {
            "spot": 23050.0,
            "open_position": {
                "id": 304,
                "option_type": "PE",
                "entry_ltp": 53.15,
                "current_ltp": 51.25,
                "sl": 46.77,
            },
            "cockpit": {
                "level_lifecycle": {
                    "active": {"label": "PDH", "price": 22757.0, "kind": "DAY"},
                    "side": "PE",
                    "fvg": {"gap_lo": 1, "gap_hi": 2},
                }
            },
        },
        has_open_position=True,
    )
    assert out.get("should_flatten") is not True
    assert out.get("abort") is not True or "MAGNET" not in str(out.get("reason") or "").upper()
