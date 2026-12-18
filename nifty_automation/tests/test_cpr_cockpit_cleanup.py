"""CPR cockpit cleanup — R3 magnets, lock advance, no Gann TRADE strip."""

from __future__ import annotations

from gann import cockpit_view as cv
from gann import level_lifecycle as ll
from gann import m1_setup_engine as m1


def _rules_with_r3():
    daily = {
        "pivot": 22646.0,
        "tc": 22658.0,
        "bc": 22634.0,
        "s1": 22535.0,
        "s2": 22447.0,
        "s3": 22336.0,
        "r1": 22734.0,
        "r2": 22845.0,
        "r3": 22933.0,
        "source_high": 22757.0,
        "source_low": 22558.0,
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
            "week": {"slope": "ASCENDING", "permission_side": "CE", "current": {}},
        },
        "structure": {
            "key_levels": {
                "R1": 22734.0,
                "R2": 22845.0,
                # R3 intentionally omitted — collect must still get it from mtf/cpr
            }
        },
    }


def test_magnets_include_r3_even_if_key_levels_omit():
    mags = ll.collect_whitelist_magnets(cpr_rules=_rules_with_r3())
    assert any(m["label"] == "CPR_R3" and abs(m["price"] - 22933.0) < 0.1 for m in mags)


def test_lock_stale_advances_r2_to_r3():
    mags = ll.collect_whitelist_magnets(cpr_rules=_rules_with_r3())
    locked = {"price": 22845.0, "label": "CPR_R2", "kind": "CPR", "until": 9e12}
    assert m1.lock_stale_vs_next(spot=22975.0, locked=locked, magnets=mags) is True
    mag, meta = m1.resolve_locked_magnet(
        spot=22975.0,
        magnets=mags,
        level_state_probe={"state": "HOLD_BEYOND"},
        sess_prev={"locked_magnet": locked},
        now_ts=1_000_000.0,
    )
    # Lock dropped → nearest / fresh lock should be R3 (or near spot)
    assert meta.get("label") in ("CPR_R3",) or (mag and mag.get("label") == "CPR_R3")
    assert abs(_num(mag.get("price")) - 22933.0) < 1.0 or abs(_num(mag.get("price")) - 22975) < 50


def _num(v):
    return float(v or 0)


def test_lifecycle_above_r3_not_no_nearby():
    rules = _rules_with_r3()
    life = ll.evaluate_lifecycle(
        spot=22975.0,
        candles_1m=[
            {"open": 22950, "high": 22980, "low": 22940, "close": 22975},
            {"open": 22970, "high": 22985, "low": 22960, "close": 22975},
        ],
        cpr_rules=rules,
        atr_1m=12.0,
        trend_15m="UP",
        m15={"trend": "UP", "ema5": 22940.0, "ema12": 22900.0, "target_level": 22900.0},
    )
    assert any(m["label"] == "CPR_R3" for m in (life.get("magnets") or []))
    assert life.get("active") is not None
    assert life["active"]["label"] == "CPR_R3"
    assert "no nearby" not in str(life.get("status_line") or "").lower()
    assert "no nearby" not in str(life.get("trigger") or "").lower()


def test_cockpit_premium_plan_not_gann_squares():
    """Even when packet has gann_square active + 144→169 plan, cockpit uses live LTP."""
    packet = {
        "symbol": "NIFTY",
        "spot": 22975.0,
        "active_engine": "gann_square",
        "ltp_ce": 110.0,
        "seed_ce": 110.0,
        "atm_strike": 23000.0,
        "square_scalp": {
            "ok": False,
            "side": "PE",
            "strike": 23000.0,
            "entry": 144.0,
            "target": 169.0,
            "premium_plan": {
                "strike": 23000.0,
                "side": "PE",
                "entry": 144.0,
                "target": 169.0,
                "ltp": 150.0,
                "engine": "gann_square",
                "step_tag": "pe_gann2→pe_gann3",
                "gann2": 144.0,
                "gann3": 169.0,
            },
            "ladder": {"gann2": 144.0, "gann3": 169.0, "tradeable": [121, 144, 169]},
        },
        "candidate": {"strike": 23000.0, "side": "CE", "premium": 110.0, "delta": 0.45},
        "m1_setup": {
            "frozen_rulebook": {
                "place_ok": False,
                "entry_side": "CE",
                "lifecycle": {
                    "phase": "FORK_WATCH",
                    "active": {"label": "CPR_R3", "price": 22933.0},
                    "side": "CE",
                    "base_side": "CE",
                    "status_line": "Wait — CPR_R3 retest needs 1m FVG for CE",
                    "trigger": "At CPR_R3 — CE BREAK waiting 1m FVG (TREND)",
                    "place_ok": False,
                    "magnets": [{"label": "CPR_R3", "price": 22933.0}],
                    "regime": {"trend_side": "CE", "mean_reversion_side": "PE"},
                    "ticket": {"index_pts": 40.0, "delta": 0.45},
                },
                "rules": {},
            }
        },
    }
    # Inject frozen via build path used by project — call helper directly too
    plan = cv._cpr_pilot_premium_plan(
        packet=packet,
        candidate=packet["candidate"],
        side="CE",
        life=packet["m1_setup"]["frozen_rulebook"]["lifecycle"],
        spot=22975.0,
    )
    assert plan is not None
    assert plan["engine"] == "cpr_pilot"
    assert plan["side"] == "CE"
    assert abs(plan["ltp"] - 110.0) < 0.1 or abs(plan["entry"] - 110.0) < 5.0
    assert plan.get("entry") != 144.0
    assert plan.get("target") != 169.0
    assert plan.get("gann2") is None


def test_enrich_status_above_r3():
    life = {
        "status_line": "Wait — no nearby CPR/PD level",
        "trigger": "No nearby CPR/PD level",
        "active": {"label": "CPR_R3", "price": 22933.0},
        "regime": {"trend_side": "CE", "mean_reversion_side": "PE"},
        "place_ok": False,
        "path": "BREAK",
    }
    s = cv._enrich_cpr_status(life, 22975.0)
    assert "no nearby" not in s.lower()
    assert "CPR_R3" in s
    assert "CE" in s


def test_enrich_status_never_includes_week():
    """WAITING status must stay intraday — week CPR is muted Week meta only."""
    life = {
        "status_line": "Wait — FVG mitigated",
        "trigger": "At CPR_R4 — FVG mitigated",
        "active": {"label": "CPR_R4", "price": 23050.0},
        "week_line": "Week DESC · ABOVE_wTC · L=CPR_R4",
        "regime": {
            "trend_side": "CE",
            "mean_reversion_side": "PE",
            "week_line": "Week DESC · ABOVE_wTC",
            "spot_vs_week": "ABOVE_wTC",
        },
        "fvg_reject": "mitigated",
        "place_ok": False,
        "path": "BREAK",
    }
    s = cv._enrich_cpr_status(life, 22975.0)
    assert "Week" not in s
    assert "ABOVE_w" not in s
    assert "BELOW_w" not in s
    assert "mitigated" in s.lower() or "FVG" in s


def test_enrich_drops_week_only_wait_status():
    """Legacy Wait — Week … status must fall back to trigger, not week location."""
    life = {
        "status_line": "Wait — Week DESC · ABOVE_wTC",
        "trigger": "At CPR_R3 — CE BREAK waiting 1m FVG (TREND; none)",
        "active": {"label": "CPR_R3", "price": 22933.0},
        "week_line": "Week DESC · ABOVE_wTC",
        "regime": {"trend_side": "CE"},
        "place_ok": False,
        "fvg": None,
    }
    s = cv._enrich_cpr_status(life, 22975.0)
    assert "Week" not in s
    assert "ABOVE_w" not in s
    assert "FVG" in s.upper() or "CPR_R3" in s
