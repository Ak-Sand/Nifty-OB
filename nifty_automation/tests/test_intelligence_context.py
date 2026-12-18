"""Tests for sanitized intelligence context export."""

from __future__ import annotations

from gann.intelligence_context import build_intelligence_context


def test_context_shape_no_secrets():
    ctx = build_intelligence_context(
        symbol="SENSEX",
        live_signal={
            "spot": 75020,
            "cockpit": {
                "state": "IN_TRADE",
                "title": "IN TRADE",
                "bias": "BEARISH",
                "spot": 75020,
                "clock": "11:40",
                "market_state": "Sweep Reversal",
                "setup_score": 55,
                "position": {
                    "strike": 75000,
                    "side": "PE",
                    "entry": 180,
                    "mark": 195,
                    "pnl": 1500,
                    "qty": 10,
                    "source": "dhan",
                    "product": "INTRADAY",
                },
                "position_advice": {
                    "action": "HOLD",
                    "side": "PE",
                    "label": "HOLD PE",
                    "headline": "thesis intact",
                    "line": "HOLD PE — thesis intact",
                },
                "candidate": {"strike": 75000, "side": "PE", "premium": 195},
            },
            "mtf_permission": {
                "regime": "WITH_TREND",
                "allowed_side": "PE",
                "setup_valid": True,
                "reason": "Bearish permission",
                "setup_score": 55,
            },
            "micro": {"state": "MICRO_DOWN", "label": "DOWN", "strength": 60},
            "playbook_detail": {"playbook": "BREAK_CAPTURE", "side": "PE", "enter_ok": True, "arm": True},
            "cpr_rules": {"structure": {"key_levels": {"S2": 74980, "S3": 74850}}},
        },
        open_position={
            "strike": 75000,
            "option_type": "PE",
            "entry_ltp": 180,
            "current_ltp": 195,
            "pnl": 1500,
            "qty": 10,
            "source": "dhan",
            "product": "INTRADAY",
        },
    )
    assert ctx["symbol"] == "SENSEX"
    assert ctx["open_position"]["side"] == "PE"
    assert ctx["position_advice"]["action"] == "HOLD"
    assert ctx["levels"]["S2"] == 74980
    assert "Decision support" in ctx["disclaimer"]
    blob = str(ctx).lower()
    assert "api_key" not in blob
    assert "token" not in blob
    assert "password" not in blob
    assert "access_token" not in blob


def test_context_without_position():
    ctx = build_intelligence_context(
        symbol="NIFTY",
        live_signal={
            "cockpit": {"state": "NO_TRADE", "title": "NO TRADE", "reason": "Fake break"},
            "mtf_permission": {"setup_valid": False, "regime": "CHOP"},
        },
    )
    assert ctx["open_position"] is None
    assert ctx["cockpit"]["state"] == "NO_TRADE"
