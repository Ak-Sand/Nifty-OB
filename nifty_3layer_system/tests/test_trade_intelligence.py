"""Regression tests for CPR and the advisory trade lifecycle."""

from __future__ import annotations

from datetime import datetime

from gann.cpr import calculate_cpr, classify_price, cpr_from_rows
from gann import scalp_journal
from gann.trade_intelligence import (
    IST,
    evaluate_trade_intelligence,
    market_session,
    premium_tape,
    reset_state,
)


NOW = datetime(2026, 8, 17, 12, 0, tzinfo=IST)


def _decision(side: str = "PE", action: str | None = None):
    action = action or f"BUY_{side}"
    return {
        "action": action,
        "action_label": f"BUY 24300 {side}",
        "bias": "DOWN" if side == "PE" else "UP",
        "confidence": "MED",
        "headline": "base candidate",
        "why": "existing engine",
        "next": "candidate plan",
        "avoid": "",
        "support": {"price": 100, "source": "BE-", "distance": 1},
        "resistance": {"price": 120, "source": "Gann", "distance": 8},
        "premium_plan": {
            "side": side, "strike": 24300, "entry": 60, "t1": 80, "t2": 110, "sl": 50,
        },
    }


def _contracts():
    return {
        "CE": {"strike": 24300, "ltp": 65, "gann_high": 121, "gann_stop": 49},
        "PE": {"strike": 24300, "ltp": 60, "gann_high": 121, "gann_stop": 49},
    }


def _kwargs(spot=110, tape=None, decision=None, open_position=None, freshness=None, market=None):
    return {
        "symbol": "NIFTY",
        "decision": decision or _decision(),
        "spot": spot,
        "market": market or {"day_change_pct": -0.5, "pcr": 0.8},
        "breakeven": {"lower_breakeven": 100, "upper_breakeven": 120},
        "blocks": [],
        "tape": tape or {
            "available": True, "age_seconds": 1, "ce_fast_pct": -1,
            "pe_fast_pct": 3, "ce_slow_pct": -2, "pe_slow_pct": 5,
            "fast_relative": -4, "slow_relative": -7,
        },
        "freshness": freshness or {
            "index_age_seconds": 1, "ce_age_seconds": 1, "pe_age_seconds": 1,
        },
        "index_cpr": calculate_cpr(115, 95, 105),
        "premium_cpr": {
            "available": True,
            "ce": calculate_cpr(80, 40, 60),
            "pe": calculate_cpr(90, 45, 65),
        },
        "adaptive": {"premium_t1": 20, "premium_t2": 50},
        "contracts": _contracts(),
        "open_position": open_position,
        "ml_vote": {"available": True, "direction": "SELL", "confidence": 70},
        "now": NOW,
    }


def test_cpr_calculation_orders_tc_and_bc():
    cpr = calculate_cpr(110, 90, 95)
    assert cpr["tc"] >= cpr["bc"]
    assert cpr["pivot"] == 98.33
    assert cpr["r1"] == 106.67
    assert cpr["s1"] == 86.67


def test_cpr_context_classifies_trend_and_target():
    cpr = calculate_cpr(110, 90, 100)
    above = classify_price(120, cpr)
    below = classify_price(80, cpr)
    inside = classify_price(100, cpr)
    assert above["position"] == "ABOVE_TC"
    assert below["position"] == "BELOW_BC"
    assert inside["position"] == "INSIDE_CPR"


def test_premium_cpr_from_prior_session_rows():
    rows = [{"ce": 50}, {"ce": 80}, {"ce": 45}, {"ce": 70}]
    result = cpr_from_rows(rows, "ce")
    assert result["available"] is True
    assert result["ohlc"] == {"open": 50.0, "high": 80.0, "low": 45.0, "close": 70.0, "samples": 4}


def test_premium_tape_uses_server_time_windows():
    rows = [
        {"time": 1000, "ce": 100, "pe": 100},
        {"time": 1150, "ce": 105, "pe": 98},
        {"time": 1180, "ce": 110, "pe": 95},
    ]
    tape = premium_tape(rows, now_epoch=1180)
    assert tape["ce_fast_pct"] == 4.76
    assert tape["pe_fast_pct"] == -3.06
    assert tape["fast_relative"] > 7


def test_session_model_has_opening_midday_closing_guards():
    assert market_session(datetime(2026, 8, 17, 9, 17, tzinfo=IST))["entry_allowed"] is False
    assert market_session(datetime(2026, 8, 17, 12, 0, tzinfo=IST))["name"] == "MIDDAY"
    assert market_session(datetime(2026, 8, 17, 15, 25, tzinfo=IST))["entry_allowed"] is False


def test_gann_buy_pe_maps_to_enter_immediately():
    reset_state("NIFTY")
    result = evaluate_trade_intelligence(**_kwargs(spot=90))
    assert result["lifecycle"] == "ENTER"
    assert result["action"] == "BUY_PE"
    assert result["advisor"]["state"] == "BUY"
    assert result["advisor"]["label"] == "BUY 24300 PE"
    assert len(result["advisor"]["brief"]) >= 2
    assert "ARM" not in result["advisor"]["label"]
    assert result["trade_intelligence"]["advisory_only_exit"] is True


def test_gann_prepare_maps_to_watch_not_arm():
    reset_state("NIFTY")
    result = evaluate_trade_intelligence(**_kwargs(decision=_decision("PE", "PREPARE_PE")))
    assert result["lifecycle"] == "PREPARE"
    assert result["advisor"]["state"] == "WATCH"
    assert result["advisor"]["label"] == "WATCH PE"
    assert "ARM" not in result["advisor"]["label"]


def test_stale_data_blocks_candidate():
    reset_state("NIFTY")
    result = evaluate_trade_intelligence(
        **_kwargs(freshness={"index_age_seconds": 20, "ce_age_seconds": 1, "pe_age_seconds": 1})
    )
    assert result["lifecycle"] == "DATA_STALE"
    assert result["action"] == "WAIT"


def test_gann_buy_pe_is_killed_when_ce_tape_expands():
    reset_state("NIFTY")
    bullish_tape = {
        "available": True, "age_seconds": 1, "ce_fast_pct": 6, "pe_fast_pct": -8,
        "ce_slow_pct": 4, "pe_slow_pct": -6, "fast_relative": 14, "slow_relative": 10,
    }
    result = evaluate_trade_intelligence(**_kwargs(spot=90, tape=bullish_tape))
    assert result["lifecycle"] == "NO_TRADE"
    assert result["action"] == "WAIT"
    assert "CE tape expanding" in result["headline"] or "Sit out" in result["headline"]


def test_gann_buy_pe_stays_enter_through_mild_spot_noise():
    reset_state("NIFTY")
    tape = {
        "available": True, "age_seconds": 1, "ce_fast_pct": -1, "pe_fast_pct": 2.5,
        "ce_slow_pct": -2, "pe_slow_pct": 4, "fast_relative": -3.5, "slow_relative": -6,
    }
    states = []
    result = None
    for spot in (99, 101, 102, 103, 104, 105):
        result = evaluate_trade_intelligence(**_kwargs(spot=spot, tape=tape))
        states.append(result["lifecycle"])
    assert states == ["ENTER"] * len(states)
    assert result["action"] == "BUY_PE"


def test_open_position_gets_advisory_exit_not_order_execution():
    reset_state("NIFTY")
    bullish_tape = {
        "available": True, "age_seconds": 1, "ce_fast_pct": 5, "pe_fast_pct": -0.5,
        "ce_slow_pct": 4, "pe_slow_pct": -0.5, "fast_relative": 7, "slow_relative": 5,
    }
    position = {"id": 1, "option_type": "PE", "strike": 24300, "entry_ltp": 60}
    result = None
    for spot in (99, 101, 102, 103):
        result = evaluate_trade_intelligence(
            **_kwargs(spot=spot, tape=bullish_tape, open_position=position)
        )
    assert result["lifecycle"] == "EXIT"
    assert result["trade_intelligence"]["advisory_only_exit"] is True
    assert "manual exit or SL line" in result["headline"]


def test_ml_is_only_a_soft_vote():
    reset_state("NIFTY")
    kwargs = _kwargs(spot=90)
    kwargs["ml_vote"] = {"available": True, "direction": "BUY", "confidence": 99}
    result = evaluate_trade_intelligence(**kwargs)
    assert result["action"] == "BUY_PE"
    assert result["lifecycle"] == "ENTER"
    assert result["trade_intelligence"]["ml_vote"]["contradicts"] is True


def test_kill_switch_is_ignored_while_disabled():
    reset_state("NIFTY")
    kwargs = _kwargs(spot=90)
    kwargs["risk_guard"] = {"kill_switch_active": True, "reason_label": "Daily loss limit hit"}
    result = evaluate_trade_intelligence(**kwargs)
    assert result["lifecycle"] == "ENTER"
    assert any(gate["name"] == "risk_budget" and gate["passed"] for gate in result["trade_intelligence"]["gates"])

    reset_state("NIFTY")
    kwargs["open_position"] = {"id": 7, "option_type": "PE", "strike": 24300}
    advised = evaluate_trade_intelligence(**kwargs)
    assert advised["lifecycle"] == "HOLD"
    assert advised["trade_intelligence"]["advisory_only_exit"] is True


def test_lifecycle_journal_links_actual_outcome(tmp_path, monkeypatch):
    monkeypatch.setattr(scalp_journal, "DB_PATH", tmp_path / "metrics.db")
    reset_state("NIFTY")
    result = evaluate_trade_intelligence(**_kwargs(spot=90))
    event_id = scalp_journal.journal_intelligence_event("NIFTY", result, position_id=42)
    assert event_id
    assert result["lifecycle"] == "ENTER"

    linked = scalp_journal.link_scalp_outcome(
        symbol="NIFTY",
        option_side="PE",
        strike=24300,
        entry_ltp=60,
        exit_ltp=72,
        pnl_points=12,
        outcome="MANUAL_EXIT",
        position_id=42,
    )
    assert linked is True
    calibration = scalp_journal.intelligence_calibration("NIFTY", min_samples=30)
    assert calibration["samples"] == 1
    assert calibration["ready"] is False
    assert calibration["auto_tuning"] is False


def test_fast_premium_spikes_do_not_flicker_sit_out():
    reset_state("NIFTY")
    relatives = [2.9, 1.7, 4.3, -0.9, -7.6, 6.3, 9.7, -0.5, 7.1]
    labels = []
    result = None
    for rel in relatives:
        tape = {
            "available": True, "age_seconds": 1,
            "ce_fast_pct": round(abs(rel) / 2, 2), "pe_fast_pct": round(-abs(rel) / 4, 2),
            "ce_slow_pct": -2, "pe_slow_pct": 5,
            "fast_relative": rel, "slow_relative": -7,
        }
        result = evaluate_trade_intelligence(**_kwargs(spot=90, tape=tape))
        labels.append(result["lifecycle"])
    assert all(label in ("ENTER", "PREPARE") for label in labels)
    assert "NO_TRADE" not in labels and "DATA_STALE" not in labels
    advisor = result["trade_intelligence"]["advisor"]
    assert advisor["state"] == "BUY"
    assert "ARM" not in advisor["label"]
    assert advisor["ticket"]["side"] == "PE"


def _live_chop_decision(dist_to_vwap: float = 2.0):
    """Mirror live case: spot hugging VWAP inside a 7-pt OR Low → VWAP box."""
    return {
        "action": "BUY_PE",
        "action_label": "BUY 24200 PE",
        "bias": "DOWN",
        "confidence": "MED",
        "headline": "Scalp 24200 PE now - reject below 24218 (VWAP)",
        "why": "CE OI > PE OI; PE outperforming; red day",
        "next": "Entry 60, T1 80, T2 110",
        "avoid": "",
        "support": {"price": 24211, "source": "OR Low", "distance": 5},
        "resistance": {"price": 24218, "source": "VWAP", "distance": dist_to_vwap},
        "premium_plan": {
            "side": "PE", "strike": 24200, "entry": 60, "t1": 80, "t2": 110, "sl": 50,
        },
    }


def _chop_tape():
    return {
        "available": True, "age_seconds": 1,
        "ce_fast_pct": 3.1, "pe_fast_pct": -2.8,
        "ce_slow_pct": 2.5, "pe_slow_pct": -2.0,
        "fast_relative": -6.0, "slow_relative": -4.5,
    }


def test_spot_at_vwap_with_chop_downgrades_to_watch_pe():
    reset_state("NIFTY")
    result = evaluate_trade_intelligence(**_kwargs(
        spot=24216,
        decision=_live_chop_decision(dist_to_vwap=2.0),
        tape=_chop_tape(),
        market={"day_change_pct": -0.3, "pcr": 0.63, "vol_regime": "CHOP"},
    ))
    assert result["lifecycle"] == "PREPARE"
    assert result["advisor"]["state"] == "WATCH"
    assert result["advisor"]["quality"] == "WEAK"
    assert "CHOP" in result["advisor"]["quality_reason"].upper() or "chop" in result["advisor"]["quality_reason"].lower()
    assert result["advisor"]["label"] == "WATCH PE"


def test_spot_eight_pts_below_vwap_stays_buy_pe():
    reset_state("NIFTY")
    result = evaluate_trade_intelligence(**_kwargs(
        spot=24210,
        decision=_live_chop_decision(dist_to_vwap=8.0),
        tape={
            "available": True, "age_seconds": 1,
            "ce_fast_pct": -1, "pe_fast_pct": 2,
            "ce_slow_pct": -1, "pe_slow_pct": 3,
            "fast_relative": -3, "slow_relative": -4,
        },
        market={"day_change_pct": -0.4, "pcr": 0.75, "vol_regime": "NORMAL"},
    ))
    assert result["lifecycle"] == "ENTER"
    assert result["advisor"]["state"] == "BUY"
    assert result["advisor"]["quality"] in ("OK", "STRONG")


def test_pe_invalidation_mentions_reclaim_above_resistance():
    reset_state("NIFTY")
    result = evaluate_trade_intelligence(**_kwargs(
        spot=24210,
        decision=_live_chop_decision(dist_to_vwap=8.0),
    ))
    invalid_lines = " ".join(result["advisor"]["brief"]).lower()
    assert "reclaims above" in invalid_lines
    assert "24218" in invalid_lines


def test_seven_pt_range_box_with_chop_is_watch():
    reset_state("NIFTY")
    decision = _live_chop_decision(dist_to_vwap=2.0)
    result = evaluate_trade_intelligence(**_kwargs(
        spot=24214,
        decision=decision,
        tape=_chop_tape(),
        market={"day_change_pct": -0.2, "pcr": 0.63, "vol_regime": "CHOP"},
    ))
    assert result["lifecycle"] == "PREPARE"
    assert "chop" in result["advisor"]["quality_reason"].lower()
    assert result["advisor"]["primary_why"]
    assert ";" not in result["advisor"]["primary_why"]


def test_open_position_lookup_respects_trade_mode(app_module, temp_db):
    import sqlite3

    conn = sqlite3.connect(temp_db)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO option_positions
          (symbol, option_type, strike, security_id, entry_ltp, entry_time,
           current_ltp, lot_size, num_lots, status, trade_mode)
        VALUES ('SENSEX', 'PE', 77300, 9001, 120, '2026-06-18 10:00:00',
                115, 20, 1, 'OPEN', 'paper')
        """
    )
    conn.commit()
    conn.close()

    live_pos = app_module._get_open_intelligence_position("SENSEX", mode="live")
    paper_pos = app_module._get_open_intelligence_position("SENSEX", mode="paper")

    assert live_pos is None
    assert paper_pos is not None
    assert paper_pos["option_type"] == "PE"
    assert paper_pos["strike"] == 77300.0


def test_live_mode_without_position_does_not_hold_pe():
    reset_state("SENSEX")
    result = evaluate_trade_intelligence(**_kwargs(
        spot=90,
        decision=_decision("PE"),
        open_position=None,
    ))
    assert result["lifecycle"] != "HOLD"
    assert result["lifecycle"] == "ENTER"
    assert result["advisor"].get("open_position") is None


def test_paper_open_position_advises_hold_pe():
    reset_state("SENSEX")
    position = {
        "id": 164,
        "symbol": "SENSEX",
        "option_type": "PE",
        "strike": 77300,
        "entry_ltp": 120,
        "trade_mode": "paper",
    }
    result = evaluate_trade_intelligence(**_kwargs(
        spot=90,
        decision=_decision("PE"),
        open_position=position,
    ))
    assert result["lifecycle"] == "HOLD"
    assert result["advisor"]["label"] == "HOLD PE"
    assert result["advisor"]["open_position"]["id"] == 164
    assert result["advisor"]["open_position"]["trade_mode"] == "paper"


def test_hold_does_not_advertise_opposite_side_prepare():
    reset_state("NIFTY")
    position = {"id": 9, "option_type": "PE", "strike": 24150, "entry_ltp": 37}
    result = evaluate_trade_intelligence(**_kwargs(
        spot=110,
        decision=_decision("CE", "PREPARE_CE"),
        open_position=position,
        tape={
            "available": True, "age_seconds": 1, "ce_fast_pct": 4, "pe_fast_pct": -2,
            "ce_slow_pct": 3, "pe_slow_pct": -1, "fast_relative": 6, "slow_relative": 4,
        },
    ))
    assert result["lifecycle"] == "HOLD"
    assert result["action"].startswith("HOLD")
    assert "PREPARE_CE" not in result["action"]
    assert "do not reverse" in result["headline"].lower()
    assert result["candidate_action"] == "PREPARE_CE"


def test_mss_conflict_downgrades_enter_to_prepare():
    reset_state("NIFTY")
    market = {
        "day_change_pct": -0.5,
        "pcr": 0.8,
        "mss": {
            "15m": {"bias": "BULLISH", "last_choch": None, "last_bos": None},
            "5m": {"bias": "BULLISH"},
        },
    }
    result = evaluate_trade_intelligence(**_kwargs(spot=90, decision=_decision("PE"), market=market))
    assert result["lifecycle"] == "PREPARE"
    assert result["action_label"] == "WATCH PE"
    assert any(g["name"] == "mss_15m" and not g["passed"] for g in result["trade_intelligence"]["gates"])


def test_mss_aligned_allows_enter():
    reset_state("NIFTY")
    market = {
        "day_change_pct": -0.5,
        "pcr": 0.8,
        "mss": {
            "15m": {"bias": "BEARISH", "last_bos": {"type": "BOS_DOWN"}},
            "5m": {"bias": "BEARISH"},
        },
    }
    result = evaluate_trade_intelligence(**_kwargs(spot=90, decision=_decision("PE"), market=market))
    assert result["lifecycle"] == "ENTER"
    assert any(g["name"] == "mss_15m" and g["passed"] for g in result["trade_intelligence"]["gates"])


def test_mss_conflict_downgrades_prepare_to_sit_out():
    reset_state("NIFTY")
    market = {
        "day_change_pct": -0.5,
        "pcr": 0.8,
        "mss": {
            "15m": {"bias": "BULLISH"},
            "5m": {"bias": "BULLISH"},
        },
    }
    result = evaluate_trade_intelligence(
        **_kwargs(spot=90, decision=_decision("PE", "PREPARE_PE"), market=market)
    )
    assert result["lifecycle"] == "NO_TRADE"
    assert result["action_label"] == "SIT OUT"
