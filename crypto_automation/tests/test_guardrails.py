from datetime import datetime, timezone

from config.settings import get_settings
from risk.guardrails import evaluate_plan
from schemas.contracts import OptionLeg, StrategyName, TradePlan


def _plan(naked: bool = False) -> TradePlan:
    wing = OptionLeg(
        product_id=1,
        symbol="P-BTC-90000-010126",
        side="buy",
        size=1,
        strike=90000,
        option_type="put",
        mark_price=500,
    )
    short = OptionLeg(
        product_id=2,
        symbol="P-BTC-92000-010126",
        side="sell",
        size=1,
        strike=92000,
        option_type="put",
        mark_price=900,
    )
    legs = [short] if naked else [wing, short]
    return TradePlan(
        strategy=StrategyName.BULL_PUT_SPREAD,
        expiry="010126",
        dte=14,
        legs=legs,
        size=1,
        estimated_credit=400,
        max_loss=1600,
        short_strike=92000,
        wing_strike=90000,
        thesis="test",
        spot_at_entry=95000,
    )


def test_blocks_naked_short():
    s = get_settings()
    v = evaluate_plan(_plan(naked=True), s, equity=100000)
    assert not v.accepted
    assert any("naked" in r or "missing" in r for r in v.reasons)


def test_accepts_defined_risk():
    s = get_settings()
    v = evaluate_plan(_plan(naked=False), s, equity=100000)
    assert v.accepted, v.reasons
