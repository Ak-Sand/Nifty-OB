"""Tests for pluggable setup engines registry + stamp isolation."""

from __future__ import annotations

from gann.engines import (
    GannSquareEngine,
    PricingNativeEngine,
    get_active_engine,
    get_engine,
    resolve_engine_name,
)


def test_runtime_override_wins(monkeypatch):
    from gann import engines as eng

    monkeypatch.setenv("CPR_ONLY", "0")
    monkeypatch.delenv("ACTIVE_SETUP_ENGINE", raising=False)
    monkeypatch.delenv("TICKET_ENGINE", raising=False)
    eng.clear_active_engine_override()
    assert eng.resolve_engine_name() == "gann_square"
    eng.set_active_engine("pricing_native")
    assert eng.resolve_engine_name() == "pricing_native"
    assert eng.runtime_override() == "pricing_native"
    # Env alone would be gann, but override wins
    monkeypatch.setenv("ACTIVE_SETUP_ENGINE", "gann_square")
    assert eng.resolve_engine_name() == "pricing_native"
    eng.clear_active_engine_override()
    assert eng.resolve_engine_name() == "gann_square"
    eng.clear_active_engine_override()


def test_resolve_defaults_to_gann(monkeypatch):
    from gann import engines as eng

    monkeypatch.setenv("CPR_ONLY", "0")
    eng.clear_active_engine_override()
    monkeypatch.delenv("ACTIVE_SETUP_ENGINE", raising=False)
    monkeypatch.delenv("TICKET_ENGINE", raising=False)
    assert resolve_engine_name() == "gann_square"
    assert isinstance(get_active_engine(), GannSquareEngine)


def test_active_setup_engine_wins(monkeypatch):
    from gann import engines as eng

    monkeypatch.setenv("CPR_ONLY", "0")
    eng.clear_active_engine_override()
    monkeypatch.setenv("TICKET_ENGINE", "gann_square")
    monkeypatch.setenv("ACTIVE_SETUP_ENGINE", "pricing_native")
    assert resolve_engine_name() == "pricing_native"
    assert isinstance(get_engine(), PricingNativeEngine)


def test_legacy_ticket_engine_alias(monkeypatch):
    from gann import engines as eng

    monkeypatch.setenv("CPR_ONLY", "0")
    eng.clear_active_engine_override()
    monkeypatch.delenv("ACTIVE_SETUP_ENGINE", raising=False)
    monkeypatch.setenv("TICKET_ENGINE", "pricing_native")
    assert resolve_engine_name() == "pricing_native"


def test_cpr_only_forces_pricing(monkeypatch):
    from gann import engines as eng

    monkeypatch.setenv("CPR_ONLY", "1")
    eng.clear_active_engine_override()
    monkeypatch.setenv("ACTIVE_SETUP_ENGINE", "gann_square")
    assert resolve_engine_name() == "pricing_native"
    assert eng.active_engine_name() == "cpr_pilot"
    assert isinstance(get_active_engine(), PricingNativeEngine)


def test_gann_stamp_no_pricing_overwrite(monkeypatch):
    monkeypatch.setenv("CPR_ONLY", "0")
    monkeypatch.setenv("ACTIVE_SETUP_ENGINE", "gann_square")
    eng = get_engine("gann_square")
    packet: dict = {"side": "CE", "decision": {"ce_ltp": 120.0, "pe_ltp": 80.0}}
    sess: dict = {}
    eng.stamp(
        {
            "packet": packet,
            "sess": sess,
            "az": {"side": "CE", "continuation": False, "phase": "EDGE_TOUCH"},
            "best": {"side": "CE", "strike": 24500, "premium": 120.0, "delta": 0.5, "gamma": 0.001},
            "seed_ce": 120.0,
            "seed_pe": 80.0,
            "spot": 24500.0,
            "symbol": "NIFTY",
            "candles": _bars(24500),
            "candles_1m": _bars(24500),
            "order_blocks": [],
            "cpr_rules": {},
            "order_flow": {},
        }
    )
    assert packet.get("active_engine") == "gann_square"
    assert packet.get("pricing_ticket") is None
    sq = packet.get("square_scalp") or {}
    plan = sq.get("premium_plan") if isinstance(sq.get("premium_plan"), dict) else {}
    assert plan.get("engine") != "pricing_native"
    assert sq.get("ticket_engine") != "pricing_native"


def test_pricing_stamp_oracle_levels(monkeypatch):
    monkeypatch.setenv("ACTIVE_SETUP_ENGINE", "pricing_native")
    eng = get_engine("pricing_native")
    packet: dict = {"side": "CE", "decision": {"ce_ltp": 120.0, "pe_ltp": 80.0}}
    sess: dict = {}
    eng.stamp(
        {
            "packet": packet,
            "sess": sess,
            "az": {
                "side": "CE",
                "continuation": True,
                "phase": "EDGE_TOUCH",
                "active_zone": {"low": 24450, "high": 24520},
                "resistance_zone": {"low": 24550, "high": 24580},
            },
            "best": {
                "side": "CE",
                "strike": 24500,
                "premium": 120.0,
                "delta": 0.5,
                "gamma": 0.0008,
                "bid": 119,
                "ask": 121,
                "iv": 0.14,
            },
            "seed_ce": 120.0,
            "seed_pe": 80.0,
            "spot": 24500.0,
            "symbol": "NIFTY",
            "candles": _bars(24500),
            "candles_1m": _bars(24500),
            "order_blocks": [],
            "cpr_rules": {"bias": "CE"},
            "order_flow": {},
        }
    )
    assert packet.get("active_engine") == "pricing_native"
    pt = packet.get("pricing_ticket") or {}
    assert pt.get("engine") == "pricing_native"
    sq = packet.get("square_scalp") or {}
    assert sq.get("engine") == "pricing_native" or sq.get("ticket_engine") == "pricing_native"
    assert sq.get("gann_step") == 0
    plan = sq.get("premium_plan") or {}
    assert plan.get("engine") == "pricing_native"
    assert plan.get("sl_source") == "pricing_oracle"
    assert plan.get("step_tag") == "pricing"


def _bars(spot: float, n: int = 30):
    out = []
    px = float(spot)
    for i in range(n):
        out.append(
            {
                "open": px - 2,
                "high": px + 5,
                "low": px - 5,
                "close": px,
                "volume": 1000 + i * 10,
                "time": 1_700_000_000 + i * 60,
            }
        )
        px += 1 if i % 2 == 0 else -1
    return out
