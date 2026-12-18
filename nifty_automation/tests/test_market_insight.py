"""Tests for market insight + CPR structure snapshot."""

from __future__ import annotations

from gann.cpr import calculate_cpr
from gann.cpr_rule_engine import build_levels, structure_snapshot
from gann.market_insight import build_insight


def test_structure_marks_broken_and_oi():
    cpr = calculate_cpr(24100, 23900, 24000)
    levels = build_levels(
        spot=23850,
        daily_cpr=cpr,
        weekly_cpr={"source_low": 23700, "source_high": 24500, "bc": 23800, "tc": 23900, "pivot": 23850},
        oi_liquidity=[{"price": 23850, "wall": "pe_wall", "qty": 9_000_000}],
    )
    snap = structure_snapshot(23850, levels, oi_support={"price": 23850, "qty": 9_000_000})
    assert snap["pdl"] == cpr["source_low"]
    assert snap["wl"] == 23700
    assert snap["oi_support"]["at"] is True
    assert any(b["name"] in ("S1", "S2", "BC", "PDL") for b in snap["supports_broken"]) or snap["supports_broken"]


def test_insight_headline_and_chips():
    insight = build_insight(
        spot=23802,
        side="CE",
        timing="ARMED",
        cpr_rules={
            "stage": "SWEEP_REVERSAL",
            "bias": "CE",
            "path": "RECLAIM",
            "event_level": "OI_Support",
            "event_price": 23800,
            "location": "BELOW_BC",
            "structure": {
                "supports_broken": [
                    {"name": "S1", "price": 23860, "dist": -58},
                    {"name": "S2", "price": 23823, "dist": -21},
                ],
                "holding_supports": [{"name": "OI_Support", "price": 23800, "dist": 2}],
                "oi_support": {"strike": 23800, "at": True, "dist": 2},
                "pdl": 23790,
                "wl": 23650,
                "pdl_dist": 12,
                "wl_dist": 152,
            },
        },
    )
    assert "Sweep" in insight["headline"] or "OI_Support" in insight["headline"]
    assert insight["decision_hint"]
    assert any("Broke" in b for b in insight["bullets"])
    assert any(c.get("tone") == "oi" for c in insight["chips"])
