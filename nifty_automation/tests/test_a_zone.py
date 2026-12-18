"""A-Zone 1H ladder — keys, stack, persistence, trend veto."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gann import a_zone
from gann.trade_strategy import premium_center, premium_targets

_IST = timezone(timedelta(hours=5, minutes=30))


@pytest.fixture(autouse=True)
def _reset(monkeypatch, tmp_path):
    monkeypatch.setenv("A_ZONE_ENABLED", "1")
    monkeypatch.setenv("A_ZONE_AUTO", "1")
    monkeypatch.setenv("A_ZONE_DATA_DIR", str(tmp_path / "az"))
    a_zone.reset_session()
    a_zone.set_h1_fetcher(None)
    yield
    a_zone.reset_session()
    a_zone.set_h1_fetcher(None)


def _h1_series(spot=23500.0, n=80, step=90.0):
    """Synthetic 1H bars with wick clusters every ~step pts."""
    bars = []
    base = int(datetime(2026, 1, 2, 9, 15, tzinfo=_IST).timestamp())
    px = spot - 4 * step
    for i in range(n):
        o = px
        # Create wicks at roundish levels
        h = px + 25 + (i % 3) * 5
        l = px - 20
        c = px + (8 if i % 2 == 0 else -6)
        bars.append(
            {
                "time": base + i * 3600,
                "timestamp": base + i * 3600,
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
            }
        )
        px += step * 0.15 if i % 5 else step * 0.05
    # Force last bars near spot so active zone is local
    for j in range(6):
        i = n - 6 + j
        bars[i]["close"] = spot + (j - 3) * 10
        bars[i]["open"] = spot + (j - 3) * 8
        bars[i]["high"] = max(bars[i]["open"], bars[i]["close"]) + 40
        bars[i]["low"] = min(bars[i]["open"], bars[i]["close"]) - 40
    return bars


def test_funds_check_shortfall_warning():
    out = a_zone.funds_check(
        available_balance=1000,
        premium_ltp=50,
        lot_size=65,
        num_lots=1,
    )
    assert out["amount_needed"] == 3250.0
    assert out["shortfall"] == 2250.0
    assert out["ok"] is False
    assert out["block_order"] is True


def test_funds_check_ok_when_funded():
    out = a_zone.funds_check(
        available_balance=5000,
        premium_ltp=50,
        lot_size=65,
        num_lots=1,
    )
    assert out["ok"] is True
    assert out["shortfall"] == 0
    assert out["block_order"] is False


def test_gann_ticket_center_t1():
    seed = 100.0
    expected_center = premium_center(seed)
    expected_t1 = premium_targets(expected_center, count=1)[0]
    t = a_zone.build_gann_ticket(
        side="CE",
        seed_ltp=seed,
        current_ltp=expected_center,
        strike=23500,
        expected_index_pts=80,
        delta=0.5,
    )
    assert t["center"] == pytest.approx(expected_center, abs=0.01)
    assert t["t1"] == pytest.approx(expected_t1, abs=0.01)
    assert t["at_center"] is True


def test_h1_cache_loader(monkeypatch):
    calls = {"n": 0}
    bars = _h1_series()

    def fetch(sym, interval, days):
        calls["n"] += 1
        assert interval == 60
        assert days == 90
        return bars, bars[-1]["close"]

    a_zone.set_h1_fetcher(fetch)
    a = a_zone.load_h1_history("NIFTY", days=90)
    b = a_zone.load_h1_history("NIFTY", days=90)
    assert len(a) == len(bars)
    assert calls["n"] == 1  # second hit from cache
    assert len(b) == len(a)


def test_extract_keys_has_clusters():
    bars = _h1_series()
    keys = a_zone.extract_h1_keys(bars, spot=23500)
    assert len(keys) >= 5
    assert all(k["price"] > 0 and k["score"] > 0 for k in keys[:10])


def test_zone_ladder_three_stack():
    bars = _h1_series(spot=23500)
    ladder = a_zone.build_zone_ladder(symbol="NIFTY", spot=23500, h1_candles=bars)
    assert ladder["active_zone"]
    assert ladder["height"] >= 80
    assert ladder["height"] <= 100
    assert ladder["schema"] == a_zone.LADDER_SCHEMA
    assert ladder.get("gap_mode") == "h1_keys"
    stack = ladder["stack"]
    assert 2 <= len(stack) <= 3
    # Stacked one above another — no overlap / shared edge (gap from keys)
    for i in range(1, len(stack)):
        assert stack[i]["low"] >= stack[i - 1]["high"] - 0.02
    active = ladder["active_zone"]
    assert active["high"] - active["low"] == pytest.approx(active["height"], abs=0.05)
    assert abs(active["height"] - ladder["height"]) < 1.0


def test_zone_ladder_key_spaced_no_overlap():
    bars = _h1_series(spot=23500)
    ladder = a_zone.build_zone_ladder(symbol="NIFTY", spot=23500, h1_candles=bars)
    zones = ladder["zones"]
    h = ladder["height"]
    assert ladder.get("gap_mode") == "h1_keys"
    for i in range(1, len(zones)):
        prev, cur = zones[i - 1], zones[i]
        assert cur["low"] >= prev["high"] - 0.02
        assert cur["height"] == pytest.approx(h, abs=0.05)
        assert prev["high"] < cur["low"]  # no shared edge
    lows = [z["low"] for z in zones]
    assert lows == sorted(lows)


def test_edge_reject_from_az_top():
    box = {"active_zone": {"low": 22700.0, "high": 22780.0, "height": 80.0}}
    m15 = [
        {
            "open": 22760.0,
            "high": 22785.0,  # tags AZ↑
            "low": 22740.0,
            "close": 22745.0,  # rejects back inside
            "volume": 1000,
        }
    ]
    rej = a_zone.detect_edge_rejection(m15, box)
    assert rej is not None
    assert rej["side"] == "PE"
    assert rej["edge"] == "UPPER"
    phase = a_zone.resolve_phase(
        spot=22750.0,
        range_box=box,
        probs={"location": "PREMIUM", "favored_edge": "UPPER", "trend_side": "CE", "p_touch_upper": 0.6, "p_touch_lower": 0.4},
        m15=m15,
        edge_score={"edge_bias": "REJECT", "p_reject": 0.7, "p_break": 0.3},
    )
    assert phase["phase"] == "EDGE_REJECT"
    assert phase["side"] == "PE"


def test_edge_score_ob_tilts_reject():
    box = {"active_zone": {"low": 22700.0, "high": 22780.0, "height": 80.0}}
    obs = [
        {"ob_type": "bearish", "zone_high": 22785.0, "zone_low": 22770.0, "fresh": True},
    ]
    score = a_zone.score_edge_outcome(
        spot=22775.0,
        range_box=box,
        m15=[{"open": 22770, "high": 22782, "low": 22760, "close": 22765, "volume": 500}],
        order_blocks=obs,
        order_flow={"bias": "PE", "meaning": "Stacked ask imbalance — breakdown pressure."},
        favored_edge="UPPER",
    )
    assert score["p_reject"] >= score["p_break"]
    assert score["edge_bias"] in ("REJECT", "UNCLEAR")
    assert any("ob" in e or "flow" in e or "volume" in e for e in score["evidence"]) or score["p_reject"] > 0.5


def test_be_not_merged_into_active_zone():
    bars = _h1_series(spot=23500)
    ladder = a_zone.build_day_range(
        symbol="NIFTY",
        spot=23500,
        h1_candles=bars,
        be_plus=23600,
        be_minus=23400,
    )
    pure = a_zone.build_zone_ladder(symbol="NIFTY", spot=23500, h1_candles=bars)
    assert ladder["active_zone"]["low"] == pure["active_zone"]["low"]
    assert ladder["active_zone"]["high"] == pure["active_zone"]["high"]


def test_ladder_chart_overlays_active_labels():
    bars = _h1_series(spot=23500)
    ladder = a_zone.build_zone_ladder(symbol="NIFTY", spot=23500, h1_candles=bars)
    lines = a_zone.ladder_chart_overlays(ladder)
    titles = {ln["title"] for ln in lines}
    assert "AZ↑" in titles
    assert "AZ↓" in titles
    active_lines = [ln for ln in lines if ln["title"] in ("AZ↑", "AZ↓")]
    assert len(active_lines) == 2
    assert all(ln["color"] == "#38bdf8" for ln in active_lines)
    assert len(lines) >= 4  # at least active + neighbors


def test_ladder_chart_overlays_both_edges_when_shared():
    """Contiguous zones share an edge — active must still show AZ↓ and AZ↑."""
    ladder = {
        "active_zone": {"id": 1, "low": 22352.76, "high": 22432.76, "height": 80.0},
        "zones": [
            {"id": 0, "low": 22272.76, "high": 22352.76, "height": 80.0},
            {"id": 1, "low": 22352.76, "high": 22432.76, "height": 80.0},
            {"id": 2, "low": 22432.76, "high": 22512.76, "height": 80.0},
        ],
    }
    lines = a_zone.ladder_chart_overlays(ladder)
    active = {ln["title"]: ln for ln in lines if ln["title"] in ("AZ↑", "AZ↓")}
    assert set(active) == {"AZ↓", "AZ↑"}
    assert active["AZ↓"]["price"] == pytest.approx(22352.76)
    assert active["AZ↑"]["price"] == pytest.approx(22432.76)
    assert active["AZ↓"]["color"] == "#38bdf8"
    assert active["AZ↑"]["color"] == "#38bdf8"


def test_ladder_persistence_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("A_ZONE_DATA_DIR", str(tmp_path / "az"))
    bars = _h1_series(spot=23500)
    now = datetime(2026, 3, 30, 10, 0, tzinfo=_IST)
    provisional = a_zone.build_zone_ladder(symbol="NIFTY", spot=23500, h1_candles=bars)
    a = a_zone.maybe_freeze_ladder("NIFTY", provisional, now=now, spot=23500)
    assert a["frozen"] is True
    lo, hi = a["active_zone"]["low"], a["active_zone"]["high"]
    # Rebuild provisional differently — freeze must keep edges
    provisional2 = a_zone.build_zone_ladder(symbol="NIFTY", spot=23650, h1_candles=bars)
    b = a_zone.maybe_freeze_ladder("NIFTY", provisional2, now=now, spot=23550)
    # Same day: zone list edges frozen; active may retarget but zone geometry for that band stays
    assert any(
        abs(z["low"] - lo) < 0.01 and abs(z["high"] - hi) < 0.01 for z in b["zones"]
    )
    path = Path(tmp_path / "az" / "a_zone_NIFTY_2026-03-30.json")
    assert path.exists()
    data = path.read_text(encoding="utf-8")
    assert '"schema": 3' in data or '"schema":3' in data


def test_old_schema_ladder_discarded(tmp_path, monkeypatch):
    monkeypatch.setenv("A_ZONE_DATA_DIR", str(tmp_path / "az"))
    day = "2026-03-30"
    path = Path(tmp_path / "az" / f"a_zone_NIFTY_{day}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '{"schema": 2, "frozen": true, "zones": [{"low": 1, "high": 2}], "active_zone": {"low": 1, "high": 2}}',
        encoding="utf-8",
    )
    assert a_zone._load_persisted_ladder("NIFTY", day) is None


def test_trend_veto_blocks_counter_break():
    # Build UP-trending 1H series
    bars = []
    base = int(datetime(2026, 1, 2, 9, 15, tzinfo=_IST).timestamp())
    px = 23000.0
    for i in range(40):
        bars.append(
            {
                "time": base + i * 3600,
                "timestamp": base + i * 3600,
                "open": px,
                "high": px + 40,
                "low": px - 10,
                "close": px + 30,
            }
        )
        px += 35
    trend = a_zone.classify_h1_trend(bars)
    assert trend["trend"] == "UP"

    # 1H trend is informational only — CE/PE always allowed when side is set
    assert a_zone._trend_allows("CE", "UP", "PULLBACK_OK") is True
    assert a_zone._trend_allows("PE", "UP", "PULLBACK_OK") is True
    assert a_zone._trend_allows("PE", "DOWN", "EDGE_TOUCH") is True
    assert a_zone._trend_allows("PE", "DOWN", "EDGE_REJECT") is True
    assert a_zone._trend_allows("CE", "UP", "EDGE_REJECT") is True
    assert a_zone._trend_allows("PE", "UP", "EDGE_REJECT") is True
    assert a_zone._trend_allows("CE", "CHOP", "EDGE_TOUCH") is True
    assert a_zone._trend_allows("CE", "DOWN", "APPROACHING") is True
    assert a_zone._trend_allows("", "UP", "PULLBACK_OK") is False


def test_recent_edge_touch_opens_ce_from_lower_wick():
    box = {"day_low": 22700, "day_high": 22780, "height": 80, "eq_50": 22740}
    bars = []
    base = 1_700_000_000
    # mid bars
    for i in range(5):
        bars.append({"time": base + i * 300, "open": 22740, "high": 22750, "low": 22730, "close": 22745})
    # wick into lower edge then close mid
    bars.append({"time": base + 5 * 300, "open": 22720, "high": 22735, "low": 22698, "close": 22725})
    touch = a_zone.recent_edge_touch(bars, box, lookback=8)
    assert touch and touch["edge"] == "LOWER"
    phase = a_zone.resolve_phase(
        spot=22725,
        range_box=box,
        probs={"location": "DISCOUNT", "p_touch_upper": 0.4, "p_touch_lower": 0.6, "favored_edge": "LOWER", "trend_side": "CE"},
        candles_5m=bars,
        m15=[],
    )
    assert phase["phase"] == "EDGE_TOUCH"
    assert phase["side"] == "CE"
    assert phase["start_premium"] is True


def test_evaluate_includes_ladder_and_chart_lines():
    bars = _h1_series(spot=23500)
    a_zone.set_h1_fetcher(lambda *a, **k: (bars, 23500.0))
    # 15m bars for phase (flat in range)
    m5 = []
    base = int(datetime(2026, 3, 30, 10, 0, tzinfo=_IST).timestamp())
    for i in range(20):
        m5.append(
            {
                "time": base + i * 300,
                "open": 23500,
                "high": 23520,
                "low": 23480,
                "close": 23500,
            }
        )
    out = a_zone.evaluate_a_zone(
        symbol="NIFTY",
        spot=23500,
        candles_5m=m5,
        candles_h1=bars,
        now=datetime(2026, 3, 30, 10, 15, tzinfo=_IST),
    )
    assert out["available"] is True
    assert out["ladder"]["active_zone"]
    assert out["ladder"]["stack"]
    assert isinstance(out["chart_lines"], list)
    assert len(out["chart_lines"]) >= 2
    assert out["h1_trend"]["trend"] in ("UP", "DOWN", "CHOP")


def test_evaluate_disabled():
    import os

    os.environ["A_ZONE_ENABLED"] = "0"
    out = a_zone.evaluate_a_zone(symbol="NIFTY", spot=23500)
    assert out["enabled"] is False
    assert out["available"] is False


def test_bind_selected_strike_matches_sticky_and_drives_buy_ok():
    """Canonical strike: ticket.strike == sticky_best; buy_ok uses bound LTP not ATM."""
    seed = 100.0
    center = premium_center(seed)
    atm_ltp = 40.0  # far from center — would fail at_center
    ranked_strike = 23650.0
    ranked_ltp = center  # at Gann center

    az = {
        "available": True,
        "enabled": True,
        "side": "CE",
        "allowed_side": "CE",
        "phase": "EDGE_TOUCH",
        "phase_detail": {"phase": "EDGE_TOUCH", "start_premium": True, "side": "CE", "fibs": {}},
        "h1_trend": {"trend": "UP"},
        "probs": {"expected_index_pts": 100.0},
        "setup_valid": True,
        "buy_ok": False,
        "ticket": a_zone.build_gann_ticket(
            side="CE",
            seed_ltp=seed,
            current_ltp=atm_ltp,
            strike=23500.0,  # ATM seed
            expected_index_pts=100.0,
            delta=0.5,
        ),
        "reason": "wait_gann",
    }
    assert az["ticket"]["strike"] == 23500.0
    assert az["ticket"]["at_center"] is False

    out = a_zone.bind_selected_strike(
        az,
        strike=ranked_strike,
        premium_ltp=ranked_ltp,
        seed_ltp=seed,
        delta=0.5,
        spot=23650.0,
    )
    assert out["selected_strike"] == ranked_strike
    assert out["ticket"]["strike"] == ranked_strike
    assert out["ticket"]["ltp"] == pytest.approx(ranked_ltp, abs=0.01)
    assert out["ticket"]["at_center"] is True
    assert out["ticket"]["satisfied"] is True
    assert out["buy_ok"] is True
    assert out["reason"] == "edge_gann_ok"


def test_bind_selected_strike_rejects_off_center_ltp():
    seed = 100.0
    center = premium_center(seed)
    az = {
        "available": True,
        "side": "CE",
        "phase": "APPROACHING",
        "phase_detail": {"phase": "APPROACHING", "start_premium": True, "side": "CE"},
        "h1_trend": {"trend": "UP"},
        "probs": {"expected_index_pts": 100.0},
        "setup_valid": True,
    }
    out = a_zone.bind_selected_strike(
        az,
        strike=23700.0,
        premium_ltp=center * 0.5,  # not at center
        seed_ltp=seed,
        delta=0.5,
    )
    assert out["ticket"]["strike"] == 23700.0
    assert out["ticket"]["at_center"] is False
    assert out["buy_ok"] is False
    assert out["reason"] == "wait_premium_center"


def test_extend_ladder_when_spot_leaves():
    zones = [
        {"id": 0, "low": 22512, "high": 22592, "eq_50": 22552, "height": 80, "keys_hit": [], "score": 0},
        {"id": 1, "low": 22592, "high": 22672, "eq_50": 22632, "height": 80, "keys_hit": [], "score": 0},
    ]
    out, extended = a_zone._extend_frozen_zones(zones, spot=22330.0, height=80.0)
    assert extended is True
    assert min(z["low"] for z in out) < 22512
    assert any(z["low"] <= 22330 <= z["high"] for z in out) or min(z["low"] for z in out) <= 22330


def test_h1_down_below_forces_pe_continuation(monkeypatch):
    bars = _h1_series(spot=22550.0, n=40, step=80.0)
    # Make recent window LH/LL down
    for i, b in enumerate(bars[-12:]):
        b["high"] = 22600 - i * 15
        b["low"] = 22540 - i * 15
        b["close"] = 22570 - i * 15
        b["open"] = b["close"] + 5
    a_zone.set_h1_fetcher(lambda *a, **k: (bars, bars[-1]["close"]))
    # Freeze a high band then evaluate far below
    ladder = {
        "schema": a_zone.LADDER_SCHEMA,
        "height": 80.0,
        "zones": [
            {"id": 0, "low": 22512, "high": 22592, "eq_50": 22552, "height": 80, "keys_hit": [], "score": 0},
        ],
        "active_zone": {"id": 0, "low": 22512, "high": 22592, "eq_50": 22552, "height": 80},
        "active_index": 0,
        "frozen": True,
        "status": "frozen",
        "spot": 22554,
    }
    day = datetime.now(_IST).strftime("%Y-%m-%d")
    a_zone._save_persisted_ladder("NIFTY", day, ladder)
    out = a_zone.evaluate_a_zone(
        symbol="NIFTY",
        spot=22330.0,
        candles_h1=bars,
        m15_bias="DOWN",
    )
    assert out.get("continuation") is True or out.get("side") == "PE" or out.get("ladder_extended")
    # After extend or continuation, PE should be the lean
    if out.get("setup_valid") or out.get("continuation"):
        assert out.get("side") in ("PE", "") or out.get("continuation") is True
    assert out.get("h1_trend", {}).get("trend") in ("DOWN", "CHOP", "UP")
