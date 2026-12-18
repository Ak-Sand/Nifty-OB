"""FVG lock freezes Entry/Target/SL across polls."""

from __future__ import annotations

import time

import pytest

from gann import cpr_fvg_lock as fl
from gann import cockpit_view as cv
from gann import auto_live_entry as ale


def _life(*, place_ok=True, side="CE", entry=23400.0, target=23440.0, sl=23390.0, fvg_key="CE|100|120|1"):
    lo, hi, bt = fvg_key.split("|")[1:]
    return {
        "phase": f"ENTRY_{side}" if place_ok else "FORK_WATCH",
        "side": side,
        "path": "BREAK",
        "place_ok": place_ok,
        "leg": "TREND",
        "active": {"label": "CPR_R3", "price": 23395.0},
        "fvg": {"side": side, "gap_lo": float(lo), "gap_hi": float(hi), "bar_time": int(bt)},
        "fvg_reject": None,
        "ticket": {
            "ok": True,
            "entry_index": entry,
            "target_index": target,
            "sl_index": sl,
            "index_pts": abs(target - entry),
            "premium_target_pts": 20.0,
            "premium_sl_pts": 10.0,
            "delta": 0.5,
            "target_label": "R4",
        },
        "status_line": f"Start — BUY {side}" if place_ok else "Wait",
    }


def _packet(life, *, ltp=100.0, strike=23500.0):
    return {
        "available": True,
        "symbol": "NIFTY",
        "spot": 23420.0,
        "side": life.get("side"),
        "level_lifecycle": life,
        "frozen_rulebook": {"place_ok": life.get("place_ok"), "lifecycle": life, "index_ticket": life.get("ticket")},
        "pricing_ticket": {
            "available": True,
            "blocks_entry": False,
            "entry": ltp,
            "target": ltp + 20.0,
            "sl": ltp - 10.0,
            "mark": ltp,
            "strike": strike,
            "side": life.get("side"),
        },
        "best": {"strike": strike, "side": life.get("side"), "premium": ltp},
    }


def test_lock_acquires_without_fvg():
    """place_ok alone freezes E/T/SL — FVG not required (VWAP/CPR arm)."""
    sess: dict = {}
    life = _life(place_ok=True, side="CE")
    life["fvg"] = None
    life["vwap_ok"] = True
    life["session_geometry"] = {"mode": "band_cpr_pd", "tag": "HP R1≈PDH/S1≈PDL"}
    life["playbook"] = "Magnet"
    # Mandate room on index ticket
    life["ticket"]["index_pts"] = 40.0
    life["ticket"]["premium_target_pts"] = 20.0
    pkt = _packet(life, ltp=100.0)
    lock = fl.update_session_lock(sess, pkt)
    assert lock and lock.get("active")
    assert lock["premium_ticket"]["entry"] == 100.0
    assert lock["premium_ticket"]["target"] == 120.0
    assert (lock.get("fvg") or {}).get("synthetic") is True
    assert "vwap:" in str(lock.get("fvg_key") or "")


def test_lock_refuses_thin_premium():
    sess: dict = {}
    life = _life(place_ok=True, side="CE", entry=23400.0, target=23420.0, sl=23390.0)
    life["fvg"] = None
    life["ticket"]["index_pts"] = 20.0
    life["ticket"]["premium_target_pts"] = 12.0
    life["ticket"]["index_pts"] = 20.0
    pkt = _packet(life, ltp=100.0)
    # Snapshot uses index ticket premium_target_pts
    lock = fl.update_session_lock(sess, pkt)
    assert lock is None or not lock.get("active")
    assert fl.get_lock(sess) is None


def test_lock_mark_ignores_mismatched_best_strike():
    """Mark must not follow a flipped best PE when lock is CE strike."""
    sess: dict = {}
    life = _life(place_ok=True, side="CE")
    life["fvg"] = None
    life["ticket"]["index_pts"] = 40.0
    life["ticket"]["premium_target_pts"] = 20.0
    pkt = _packet(life, ltp=100.0, strike=23500.0)
    lock = fl.update_session_lock(sess, pkt)
    assert lock and lock.get("active")
    assert lock["premium_ticket"]["strike"] == 23500.0
    # Next poll: best flips to PE 22800 @ 68.8 — must NOT become mark
    life2 = _life(place_ok=True, side="CE")
    life2["fvg"] = None
    life2["ticket"]["index_pts"] = 40.0
    life2["ticket"]["premium_target_pts"] = 20.0
    pkt2 = _packet(life2, ltp=105.0, strike=23500.0)
    pkt2["best"] = {"strike": 22800.0, "side": "PE", "premium": 68.8}
    pkt2["candidate"] = {"strike": 22800.0, "side": "PE", "premium": 68.8}
    pkt2["pricing_ticket"] = {
        "available": True,
        "entry": 100.0,
        "target": 120.0,
        "sl": 90.0,
        "mark": 105.0,
        "strike": 23500.0,
        "side": "CE",
    }
    lock2 = fl.update_session_lock(sess, pkt2)
    assert lock2 and lock2.get("active")
    assert lock2["premium_ticket"]["entry"] == 100.0
    assert lock2["premium_ticket"]["target"] == 120.0
    mark = float(lock2["premium_ticket"].get("mark") or 0)
    assert mark == pytest.approx(105.0)
    assert mark != pytest.approx(68.8)


def test_lock_freezes_levels_across_ltp_move():
    sess: dict = {}
    life = _life(entry=23400.0, target=23440.0, sl=23390.0)
    pkt1 = _packet(life, ltp=100.0)
    lock = fl.update_session_lock(sess, pkt1)
    assert lock and lock.get("active")
    assert lock["premium_ticket"]["entry"] == 100.0
    assert lock["premium_ticket"]["target"] == 120.0
    assert lock["index_ticket"]["entry"] == 23400.0

    # Second poll: LTP moved — frozen entry/target must not chase
    life2 = _life(entry=23450.0, target=23490.0, sl=23440.0)  # would-be new ticket
    pkt2 = _packet(life2, ltp=130.0)
    lock2 = fl.update_session_lock(sess, pkt2)
    assert lock2 and lock2.get("active")
    assert lock2["premium_ticket"]["entry"] == 100.0
    assert lock2["premium_ticket"]["target"] == 120.0
    assert lock2["premium_ticket"]["mark"] == 130.0  # mark refreshes
    assert pkt2["pricing_ticket"]["entry"] == 100.0
    assert pkt2["pricing_ticket"]["target"] == 120.0
    assert pkt2["pricing_ticket"].get("fvg_lock") is True
    assert pkt2["level_lifecycle"]["ticket"]["entry_index"] == 23400.0


def test_unlock_on_fvg_invalid():
    sess: dict = {}
    life = _life()
    fl.update_session_lock(sess, _packet(life, ltp=90.0))
    assert fl.get_lock(sess)

    dead = _life(place_ok=False)
    dead["fvg"] = None
    pkt = _packet(dead, ltp=90.0)
    out = fl.update_session_lock(sess, pkt)
    assert out is None
    assert fl.get_lock(sess) is None
    assert pkt.get("cpr_fvg_lock", {}).get("active") is False


def test_unlock_on_timeout():
    sess: dict = {}
    life = _life()
    now = time.time()
    fl.update_session_lock(sess, _packet(life, ltp=80.0), now=now)
    lock = fl.get_lock(sess)
    assert lock
    lock["until"] = now - 1
    sess["cpr_fvg_lock"] = lock
    out = fl.update_session_lock(sess, _packet(life, ltp=80.0), now=now)
    assert out is None


def test_cockpit_overlay_respects_fvg_lock():
    life = _life()
    pkt = _packet(life, ltp=100.0)
    sess: dict = {}
    fl.update_session_lock(sess, pkt)
    # Simulate live pricing that would chase higher
    pkt["pricing_ticket"] = dict(pkt["pricing_ticket"])
    # apply already froze; project with lock flag
    pkt["active_engine"] = "pricing_native"
    pkt["timing"] = "ARMED"
    pkt["when_state"] = "ARMED"
    ck = cv.project(pkt, spot=23420.0, bar_tf="1M")
    assert ck.get("cpr_fvg_lock", {}).get("active") is True
    assert ck["ticket"]["entry"] == 100.0
    assert ck["ticket"]["target"] == 120.0
    assert ck["ticket"].get("fvg_lock") or ck["ticket"].get("engine") == "cpr_fvg_lock"


def test_entry_hit_gate():
    lock = {
        "active": True,
        "premium_ticket": {"entry": 100.0, "target": 120.0, "sl": 90.0},
    }
    assert fl.entry_hit(lock, 100.0) is True
    assert fl.entry_hit(lock, 99.0) is True
    assert fl.entry_hit(lock, 100.5) is True  # within 1%
    assert fl.entry_hit(lock, 115.0) is False


def test_auto_entry_uses_locked_entry_and_hit():
    ale.reset_for_tests()
    life = _life(side="PE")
    sess: dict = {}
    pkt = _packet(life, ltp=50.0, strike=23400.0)
    pkt["side"] = "PE"
    fl.update_session_lock(sess, pkt)
    # Attach lock shape auto_entry reads + cockpit
    pkt["cockpit"] = {
        "state": "BUY",
        "symbol": "NIFTY",
        "spot": 23420.0,
        "cpr_fvg_lock": pkt.get("cpr_fvg_lock"),
        "level_lifecycle": pkt["level_lifecycle"],
        "frozen_rulebook": pkt["frozen_rulebook"],
        "candidate": {"strike": 23400.0, "side": "PE", "premium": 50.0},
    }
    # Mark above entry → no fire
    pkt["pricing_ticket"]["mark"] = 60.0
    pkt["cpr_fvg_lock"]["mark"] = 60.0
    # Reconstruct full lock for entry_hit via sess-shaped premium on packet
    pkt["cpr_fvg_lock"] = {
        "active": True,
        "side": "PE",
        "entry": 50.0,
        "target": 70.0,
        "sl": 40.0,
        "strike": 23400.0,
        "mark": 60.0,
        "premium_ticket": {
            "entry": 50.0,
            "target": 70.0,
            "sl": 40.0,
            "strike": 23400.0,
            "mark": 60.0,
            "side": "PE",
        },
    }
    assert ale.extract_buy_intent(pkt) is None

    pkt["cpr_fvg_lock"]["premium_ticket"]["mark"] = 49.0
    pkt["cpr_fvg_lock"]["mark"] = 49.0
    pkt["pricing_ticket"]["mark"] = 49.0
    pkt["cockpit"]["candidate"]["premium"] = 49.0
    intent = ale.extract_buy_intent(pkt)
    assert intent is not None
    assert intent["ticket"]["entry"] == 50.0
    assert intent["ticket"]["target"] == 70.0
    assert intent.get("fvg_lock") is True
    assert intent["source"] == "cpr_fvg_lock"


def test_acquire_via_m1_setup_lifecycle_only():
    """Live CPR puts lifecycle under m1_setup — lock must still acquire."""
    sess: dict = {}
    life = _life(entry=23400.0, target=23440.0, sl=23390.0)
    pkt = {
        "available": True,
        "symbol": "NIFTY",
        "spot": 23420.0,
        "side": "CE",
        # No top-level level_lifecycle / frozen_rulebook (prod shape)
        "m1_setup": {
            "engine": "m1_setup",
            "frozen_rulebook": {
                "place_ok": True,
                "lifecycle": life,
                "index_ticket": life.get("ticket"),
            },
        },
        "pricing_ticket": {
            "available": True,
            "blocks_entry": False,
            "entry": 100.0,
            "target": 120.0,
            "sl": 90.0,
            "mark": 100.0,
            "strike": 23500.0,
            "side": "CE",
        },
        "best": {"strike": 23500.0, "side": "CE", "premium": 100.0},
    }
    lock = fl.update_session_lock(sess, pkt)
    assert lock and lock.get("active")
    assert lock["premium_ticket"]["entry"] == 100.0
    assert lock["premium_ticket"]["target"] == 120.0
    assert pkt["pricing_ticket"].get("fvg_lock") is True
    # m1 lifecycle ticket pinned
    m1_life = pkt["m1_setup"]["frozen_rulebook"]["lifecycle"]
    assert m1_life.get("fvg_lock") is True
    assert m1_life["ticket"]["entry_index"] == 23400.0

    # Second poll: LTP moved, only m1 path again — levels stay frozen
    life2 = _life(entry=23450.0, target=23490.0, sl=23440.0)
    pkt2 = {
        "available": True,
        "symbol": "NIFTY",
        "spot": 23450.0,
        "side": "CE",
        "m1_setup": {
            "engine": "m1_setup",
            "frozen_rulebook": {"place_ok": True, "lifecycle": life2},
        },
        "pricing_ticket": {
            "available": True,
            "blocks_entry": False,
            "entry": 130.0,
            "target": 155.0,
            "sl": 115.0,
            "mark": 130.0,
            "strike": 23500.0,
            "side": "CE",
        },
        "best": {"strike": 23500.0, "side": "CE", "premium": 130.0},
    }
    lock2 = fl.update_session_lock(sess, pkt2)
    assert lock2 and lock2.get("active")
    assert pkt2["pricing_ticket"]["entry"] == 100.0
    assert pkt2["pricing_ticket"]["target"] == 120.0
    assert pkt2["pricing_ticket"]["sl"] == 90.0
    assert pkt2["pricing_ticket"]["mark"] == 130.0


def test_empty_lifecycle_keeps_active_lock():
    """Missing lifecycle on a poll must not clear lock as fvg_invalid."""
    sess: dict = {}
    life = _life()
    fl.update_session_lock(sess, _packet(life, ltp=90.0))
    assert fl.get_lock(sess)

    empty_pkt = {
        "available": True,
        "symbol": "NIFTY",
        "spot": 23420.0,
        "pricing_ticket": {
            "available": True,
            "entry": 110.0,
            "target": 140.0,
            "sl": 95.0,
            "mark": 110.0,
            "strike": 23500.0,
            "side": "CE",
        },
        "best": {"strike": 23500.0, "side": "CE", "premium": 110.0},
    }
    out = fl.update_session_lock(sess, empty_pkt)
    assert out and out.get("active")
    assert empty_pkt["pricing_ticket"]["entry"] == 90.0
    assert empty_pkt["pricing_ticket"]["target"] == 110.0
    assert empty_pkt["pricing_ticket"].get("fvg_lock") is True


def test_premium_plan_stays_frozen_when_locked():
    life = _life()
    pkt = _packet(life, ltp=100.0)
    sess: dict = {}
    fl.update_session_lock(sess, pkt)
    pkt["active_engine"] = "pricing_native"
    pkt["timing"] = "ARMED"
    pkt["when_state"] = "ARMED"
    # Simulate next stamp that would chase — apply lock again then project
    pkt["pricing_ticket"] = {
        "available": True,
        "blocks_entry": False,
        "entry": 140.0,
        "target": 170.0,
        "sl": 120.0,
        "mark": 140.0,
        "strike": 23500.0,
        "side": "CE",
    }
    fl.update_session_lock(sess, pkt)
    ck = cv.project(pkt, spot=23420.0, bar_tf="1M")
    plan = ck.get("premium_plan") or {}
    assert plan.get("fvg_lock") is True or plan.get("engine") == "cpr_fvg_lock"
    assert plan.get("entry") == 100.0
    assert plan.get("target") == 120.0
    assert plan.get("sl") == 90.0
    assert plan.get("step_tag") == "fvg_lock"
