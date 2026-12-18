"""CPR flow signal — advisory OI + stack/CVD at magnet."""

from gann.cpr_flow_signal import build_cpr_flow_signal
from gann.level_lifecycle import flow_supports_side


def test_support_pe_oi_and_buy_stack_leans_ce():
    sig = build_cpr_flow_signal(
        spot=22000,
        active_magnet={"label": "CPR_BC", "price": 21980, "role": "SUPPORT"},
        desk={
            "conviction": {
                "oi_action": "Long Buildup",
                "vwap_side": "CE",
                "vwap": 21950,
            },
            "atr_day": {"phase": "Stable"},
        },
        cpr_rules={
            "bias": {
                "price_change": 40,
                "ce_oi_change": 1000,
                "pe_oi_change": 8000,
            },
            "vwap": 21950,
        },
        order_flow={
            "side_hint": "CE",
            "signal": "STACKED_BUYING",
            "futures": {"stacked_buy": True, "stacked_sell": False, "imbalance": 0.3},
            "futures_meta": {"security_id": "123"},
        },
        symbol="NIFTY",
        near_magnet=True,
    )
    assert sig["side"] == "CE"
    assert sig["advisory_only"] is True
    assert "Long Buildup" in sig["summary"] or "PE_OI+" in sig["summary"]
    assert sig["oi_action"] == "Long Buildup"


def test_resist_short_buildup_leans_pe():
    sig = build_cpr_flow_signal(
        spot=22100,
        active_magnet={"label": "CPR_TC", "price": 22120, "role": "RESIST"},
        desk={
            "conviction": {"oi_action": "Short Buildup", "vwap_side": "PE", "vwap": 22150},
            "atr_day": {"phase": "Stable"},
        },
        cpr_rules={
            "bias": {"price_change": -50, "ce_oi_change": 9000, "pe_oi_change": 500},
            "vwap": 22150,
        },
        order_flow={
            "side_hint": "PE",
            "signal": "STACKED_SELLING",
            "futures": {"stacked_sell": True, "stacked_buy": False, "imbalance": -0.28},
        },
        near_magnet=True,
    )
    assert sig["side"] == "PE"
    assert sig["oi_local"] == "CE_OI+"


def test_away_from_magnet_is_wait():
    sig = build_cpr_flow_signal(
        spot=22000,
        active_magnet={"label": "CPR_BC", "price": 21980, "role": "SUPPORT"},
        desk={"conviction": {"oi_action": "Long Buildup", "vwap_side": "CE"}},
        cpr_rules={"bias": {"price_change": 20, "ce_oi_change": 0, "pe_oi_change": 5000}},
        order_flow={"side_hint": "CE", "futures": {"stacked_buy": True}},
        near_magnet=False,
    )
    assert sig["side"] == "WAIT"
    assert sig["reason"] == "away_from_magnet"


def test_classify_from_bias_when_conviction_missing():
    sig = build_cpr_flow_signal(
        spot=22000,
        active_magnet={"label": "CPR_R1", "price": 22050, "role": "RESIST"},
        desk={},
        cpr_rules={
            "bias": {"price_change": -30, "ce_oi_change": 12000, "pe_oi_change": 1000},
            "vwap": 22080,
        },
        order_flow={"futures": {"stacked_sell": True}, "side_hint": "PE"},
        near_magnet=True,
    )
    assert sig["oi_action"] == "Short Buildup"
    assert sig["side"] == "PE"


def test_flow_supports_side_reads_side_hint():
    ok, det = flow_supports_side(
        side="CE",
        oi={"pe_oi_change": 5000, "ce_oi_change": 1000},
        order_flow={"side_hint": "CE", "signal": "STACKED_BUYING"},
    )
    assert ok is True
    assert "delta:up" in det
