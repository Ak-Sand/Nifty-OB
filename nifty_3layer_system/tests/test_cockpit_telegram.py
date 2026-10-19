"""Tests for Telegram cockpit formatter (no network)."""

from __future__ import annotations

from gann.cockpit_telegram import (
    cockpit_dedupe_key,
    format_cockpit_message,
    is_priority_transition,
)


def test_format_armed():
    ck = {
        "state": "ARMED",
        "title": "ARMED — BULLISH",
        "symbol": "NIFTY",
        "spot": 23505,
        "clock": "14:20",
        "feed": "LIVE",
        "candidate": {"strike": 23500, "side": "CE", "premium": 146},
        "ticket": {"entry": 146, "target": 168, "sl": 133, "qty": 65},
        "micro": {"label": "UP", "strength": 84},
        "setup_score": 78,
        "trigger": "Waiting for 5M breakout",
    }
    msg = format_cockpit_message(ck)
    assert "NIFTY" in msg
    assert "ARMED" in msg
    assert "23500" in msg or "23,500" in msg
    assert "146" in msg
    assert "Micro" in msg
    assert "Setup score" in msg
    assert "Trigger" in msg
    assert "WEEKLY" not in msg
    assert "coil" not in msg.lower()


def test_format_no_trade():
    ck = {
        "state": "NO_TRADE",
        "title": "NO TRADE",
        "symbol": "NIFTY",
        "reason": "1H chop — wait for structure to resolve",
        "candidate": {"strike": 23500, "side": "CE"},
        "setup_score": 41,
    }
    msg = format_cockpit_message(ck)
    assert "NO TRADE" in msg
    assert "Reason" in msg
    assert "1H chop" in msg


def test_dedupe_ignores_micro_strength_and_pnl():
    base = {
        "state": "ARMED",
        "symbol": "NIFTY",
        "candidate": {"strike": 23500, "side": "CE"},
        "trigger": "Waiting for 5M close above 23492",
        "micro": {"label": "UP", "strength": 70},
    }
    a = cockpit_dedupe_key(base, "NIFTY")
    noisy = dict(base)
    noisy["micro"] = {"label": "UP", "strength": 91}
    noisy["trigger"] = "Waiting for 5M close above 23495"
    assert cockpit_dedupe_key(noisy, "NIFTY") == a

    armed_to_buy = dict(base)
    armed_to_buy["state"] = "BUY"
    assert cockpit_dedupe_key(armed_to_buy, "NIFTY") != a

    pos_a = {
        "state": "IN_TRADE",
        "symbol": "NIFTY",
        "position": {
            "strike": 23650,
            "side": "PE",
            "status": "In drawdown",
            "pnl": -800,
        },
    }
    pos_b = dict(pos_a)
    pos_b["position"] = dict(pos_a["position"])
    pos_b["position"]["pnl"] = -950
    assert cockpit_dedupe_key(pos_a, "NIFTY") == cockpit_dedupe_key(pos_b, "NIFTY")


def test_priority_transition():
    assert is_priority_transition("ARMED", "BUY")
    assert is_priority_transition("BUY", "IN_TRADE")
    assert not is_priority_transition("ARMED", "NO_TRADE")
    assert not is_priority_transition("ARMED", "ARMED")
