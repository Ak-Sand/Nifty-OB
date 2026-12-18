"""Tests for square_scalp MoveBubble + ladder + A-Zone SL + 1m pullback."""

from __future__ import annotations

import math

import pytest

from gann import square_scalp as ss
from gann.trade_strategy import premium_center


@pytest.fixture(autouse=True)
def _reset():
    ss.clear_1m_cache()
    ss.set_1m_fetcher(None)
    yield
    ss.clear_1m_cache()
    ss.set_1m_fetcher(None)


def test_gann_sl_from_seed():
    seed = 150.0
    expected = round((math.sqrt(seed) - 1.0) ** 2, 2)
    assert ss.gann_sl_from_seed(seed) == pytest.approx(expected, abs=0.01)


def test_ladder_center_and_next():
    seed = 150.0
    ladder = ss.build_ladder(seed)
    center = premium_center(seed)
    assert ladder["center"] == pytest.approx(center, abs=0.01)
    assert ladder["t1"] == pytest.approx(ss.next_square(center, ladder), abs=0.01)
    assert ladder["gann_sl"] < ladder["center"] or ladder["gann_sl"] == ss.gann_sl_from_seed(seed)


def test_locate_and_next_prev():
    ladder = ss.build_ladder(150.0)
    e = ss.locate_square(130.0, ladder)
    assert e == ladder["center"]
    t = ss.next_square(e, ladder)
    assert t > e
    assert ss.prev_square(t, ladder) == e or ss.prev_square(t, ladder) < t


def test_bubble_opens_on_edge_touch_with_space():
    seed = 150.0
    ladder = ss.build_ladder(seed)
    e = ladder["center"]
    t = ladder["t1"]
    # need ~ (t-e)/0.5
    az = {
        "setup_valid": True,
        "side": "CE",
        "phase": "EDGE_TOUCH",
        "probs": {"favored_edge": "UPPER", "expected_index_pts": 60},
        "active_zone": {"low": 23400, "high": 23500, "height": 100, "eq_50": 23450},
        "phase_detail": {"phase": "EDGE_TOUCH", "fibs": {}},
    }
    bub = ss.build_move_bubble(
        az=az,
        spot=23440,
        delta=0.5,
        strike=23650,
        seed=seed,
        entry=e,
        target=t,
        now=1_700_000_000.0,
    )
    assert bub["active"] is True
    assert bub["status"] == "ACTIVE"
    assert bub["space_ok"] is True
    assert bub["room_pts"] >= bub["need_pts"]
    assert bub["validate_until"] == pytest.approx(1_700_000_000.0 + 30 * 60, abs=1)


def test_bubble_prepares_on_mid_range():
    az = {
        "setup_valid": True,
        "side": "CE",
        "phase": "IN_RANGE",
        "probs": {"favored_edge": "UPPER", "expected_index_pts": 60},
        "active_zone": {"low": 23400, "high": 23500, "height": 100},
    }
    bub = ss.build_move_bubble(az=az, spot=23450, delta=0.5, seed=150, now=1_700_000_000.0)
    assert bub["active"] is True
    assert bub["status"] == "PREPARE"
    assert bub["location"] == "MID"


def test_az_sl_fib_then_zone():
    az = {
        "phase_detail": {"fibs": {"fib_60": 23420}},
        "active_zone": {"low": 23400, "high": 23500, "eq_50": 23450},
    }
    sl_i, src = ss.resolve_az_sl_index(az, side="CE", spot=23480)
    assert src == "fib_60"
    assert sl_i == 23420
    out = ss.resolve_premium_sl(
        az=az, side="CE", spot=23480, entry=121, delta=0.5, seed=150,
        ladder=ss.build_ladder(150),
    )
    assert out["sl_source"] == "fib_60"
    assert out["sl"] < 121
    assert out["sl_pts"] == pytest.approx(30.0, abs=0.1)  # (23480-23420)*0.5


def test_pullback_and_ob_then_evaluate_ok():
    seed = 150.0
    center = premium_center(seed)
    # 1m bars: trade above center, then pullback touch with volume
    bars = []
    base = 1_700_000_000
    for i in range(20):
        bars.append({
            "time": base + i * 60,
            "open": center + 10,
            "high": center + 20,
            "low": center + 5,
            "close": center + 12,
            "volume": 100,
        })
    # impulse OB bar
    bars.append({
        "time": base + 20 * 60,
        "open": center - 2,
        "high": center + 25,
        "low": center - 3,
        "close": center + 22,
        "volume": 400,
    })
    # pullback to center
    bars.append({
        "time": base + 21 * 60,
        "open": center + 8,
        "high": center + 10,
        "low": center - 1,
        "close": center + 1,
        "volume": 300,
    })
    az = {
        "setup_valid": True,
        "side": "CE",
        "phase": "PULLBACK_OK",
        "probs": {"favored_edge": "UPPER", "expected_index_pts": 80},
        "active_zone": {"low": 23400, "high": 23500, "height": 100, "eq_50": 23450},
        "phase_detail": {
            "phase": "PULLBACK_OK",
            "start_premium": True,
            "fibs": {"fib_60": 23420},
        },
        "ticket": {"ltp": center + 1},
    }
    out = ss.evaluate(
        az=az,
        side="CE",
        seed=seed,
        ltp=center + 1,
        strike=23650,
        delta=0.5,
        spot=23480,
        candles_1m=bars,
        now=1_700_000_000.0,
    )
    assert out["move_bubble"]["active"] is True
    assert out["entry"] == pytest.approx(center, abs=0.01)
    assert out["target"] == ss.next_square(center, out["ladder"])
    assert out["pullback"] is True
    assert out["ok"] is True
    assert out["premium_plan"]["strike"] == 23650


def test_no_entry_without_bubble():
    seed = 150.0
    center = premium_center(seed)
    az = {
        "setup_valid": False,
        "side": "",
        "phase": "IN_RANGE",
        "probs": {},
        "active_zone": {"low": 23400, "high": 23500, "height": 100},
    }
    out = ss.evaluate(
        az=az,
        side="CE",
        seed=seed,
        ltp=center,
        strike=23650,
        delta=0.5,
        spot=23450,
        candles_1m=[],
        now=1_700_000_000.0,
    )
    assert out["ok"] is False
    assert out["bubble_active"] is False


def test_chart_gann_step_gann2_to_gann3():
    """Screenshot case: LTP between gann2 and gann3 → enter gann2 target gann3."""
    # Build a seed whose center is 100 → 121 → 144 → 169
    # premium_center(seed)=100 ⇒ floor(sqrt(seed))-1 = 10 ⇒ sqrt(seed) in [11,12)
    seed = 130.0
    ladder = ss.build_ladder(seed)
    assert ladder["gann1"] == pytest.approx(100.0, abs=0.01)
    assert ladder["gann2"] == pytest.approx(121.0, abs=0.01)
    assert ladder["gann3"] == pytest.approx(144.0, abs=0.01)
    step = ss.resolve_gann_step(130.0, ladder)
    assert step["step"] == 2
    assert step["entry"] == pytest.approx(121.0, abs=0.01)
    assert step["target"] == pytest.approx(144.0, abs=0.01)
    assert ss.gann_step_label("PE", 2) == "pe_gann2"
    tag = f"{ss.gann_step_label('PE', 2)}→{ss.gann_step_label('PE', 3)}"
    assert tag == "pe_gann2→pe_gann3"


def test_reject_pullback_keeps_bubble():
    az_reject = {
        "setup_valid": True,
        "side": "PE",
        "phase": "EDGE_REJECT",
        "probs": {"favored_edge": "UPPER", "expected_index_pts": 60},
        "active_zone": {"low": 22600, "high": 22700, "height": 100, "eq_50": 22650},
        "phase_detail": {"edge": "UPPER", "fibs": {}},
    }
    first = ss.build_move_bubble(
        az=az_reject, spot=22695, delta=0.5, seed=130, strike=22700, now=1_700_000_000.0,
    )
    assert first["active"] is True
    assert first["status"] == "ACTIVE"
    # Slight pullback → IN_RANGE mid; must NOT kill
    az_mid = dict(az_reject)
    az_mid["phase"] = "IN_RANGE"
    kept = ss.build_move_bubble(
        az=az_mid,
        spot=22670,
        delta=0.5,
        seed=130,
        strike=22700,
        now=1_700_000_000.0 + 120,
        sess_bubble={
            "id": first["id"],
            "side": "PE",
            "status": "ACTIVE",
            "phase": "EDGE_REJECT",
            "opened_at": first["opened_at"],
            "validate_until": first["validate_until"],
        },
    )
    assert kept["active"] is True
    assert kept["status"] == "ACTIVE"
    assert kept["reason"] == "reject_pullback_keep"


def test_evaluate_pe_gann2_plan_tag():
    seed = 130.0
    ladder = ss.build_ladder(seed)
    e = ladder["gann2"]
    bars = []
    base = 1_700_000_000
    for i in range(20):
        bars.append({
            "time": base + i * 60,
            "open": e + 10, "high": e + 20, "low": e + 5, "close": e + 12, "volume": 100,
        })
    bars.append({
        "time": base + 20 * 60,
        "open": e - 2, "high": e + 25, "low": e - 3, "close": e + 22, "volume": 400,
    })
    bars.append({
        "time": base + 21 * 60,
        "open": e + 8, "high": e + 10, "low": e - 1, "close": e + 1, "volume": 300,
    })
    az = {
        "setup_valid": True,
        "side": "PE",
        "phase": "EDGE_REJECT",
        "probs": {"favored_edge": "UPPER", "expected_index_pts": 80},
        "active_zone": {"low": 22600, "high": 22700, "height": 100, "eq_50": 22650},
        "phase_detail": {"edge": "UPPER", "fibs": {"fib_60": 22680}},
    }
    out = ss.evaluate(
        az=az, side="PE", seed=seed, ltp=e + 1, strike=22700, delta=0.5,
        spot=22690, candles_1m=bars, now=1_700_000_000.0,
    )
    assert out["gann_step"] == 2
    assert out["step_tag"] == "pe_gann2→pe_gann3"
    assert out["entry"] == pytest.approx(ladder["gann2"], abs=0.01)
    assert out["target"] == pytest.approx(ladder["gann3"], abs=0.01)
    assert out["ok"] is True


def test_chase_past_gann_blocks_ok():
    """LTP already above planned E without pullback → ok=False chase_past_gann."""
    seed = 100.0
    ladder = ss.build_ladder(seed)
    e = ladder["center"]
    bars = []
    base = 1_700_000_000
    for i in range(12):
        bars.append({
            "time": base + i * 60,
            "open": e + 8,
            "high": e + 15,
            "low": e + 6,
            "close": e + 10,
            "volume": 100,
        })
    az = {
        "setup_valid": True,
        "side": "PE",
        "phase": "EDGE_TOUCH",
        "probs": {"favored_edge": "LOWER", "expected_index_pts": 80},
        "active_zone": {"low": 22500, "high": 22600, "height": 100, "eq_50": 22550},
        "phase_detail": {"edge": "LOWER", "fibs": {}},
    }
    out = ss.evaluate(
        az=az,
        side="PE",
        seed=seed,
        ltp=e + 10,
        strike=22500,
        delta=0.5,
        spot=22520,
        candles_1m=bars,
        now=1_700_000_000.0,
        sess_bubble={
            "status": "ACTIVE",
            "side": "PE",
            "opened_at": 1_700_000_000.0 - 60,
            "validate_until": 1_700_000_000.0 + 1800,
            "entry_plan": e,
            "target_plan": ladder["t1"],
            "phase": "EDGE_TOUCH",
        },
    )
    assert out["ok"] is False
    assert out["reason"] == "chase_past_gann"
    assert out["chased"] is True
    assert out["entry"] == pytest.approx(e, abs=0.01)
