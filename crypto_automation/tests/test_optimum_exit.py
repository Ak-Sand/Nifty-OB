from datetime import datetime, timezone

from agents.management_agent import review_open
from config.settings import get_settings
from execution.optimum_exit import evaluate_exit, mark_spread_pnl
from schemas.contracts import ActiveSpread, OptionLeg, StrategyName, StructureBrief, TradePermission


def _iron_condor_spread() -> ActiveSpread:
    return ActiveSpread(
        id="spr-ic-1",
        strategy=StrategyName.IRON_CONDOR,
        expiry="131226",
        dte_at_entry=14,
        legs=[
            OptionLeg(product_id=1, symbol="P-BTC-61000-131226", side="buy", size=1, strike=61000, option_type="put", mark_price=180.0),
            OptionLeg(product_id=2, symbol="P-BTC-63000-131226", side="sell", size=1, strike=63000, option_type="put", mark_price=420.0),
            OptionLeg(product_id=3, symbol="C-BTC-71000-131226", side="buy", size=1, strike=71000, option_type="call", mark_price=190.0),
            OptionLeg(product_id=4, symbol="C-BTC-69000-131226", side="sell", size=1, strike=69000, option_type="call", mark_price=450.0),
        ],
        size=1,
        entry_credit=0.50,  # (420-180 + 450-190) * 0.001 = 0.50
        max_loss=1.50,
        short_strike=63000,
        wing_strike=61000,
        spot_at_entry=66000,
        opened_at=datetime.now(timezone.utc),
    )


def test_iron_condor_mtm_uses_all_four_legs():
    sp = _iron_condor_spread()
    # Both sides decay by half -> debit = (210-90 + 225-95)*0.001 = 0.25 -> pnl = +0.25 (50% captured)
    sp.legs[0].mark_price = 90.0
    sp.legs[1].mark_price = 210.0
    sp.legs[2].mark_price = 95.0
    sp.legs[3].mark_price = 225.0

    marked = mark_spread_pnl(sp, contract_value=0.001)
    assert abs(marked.mark - 0.25) < 1e-6
    assert abs(marked.pnl - 0.25) < 1e-6
    assert abs(marked.credit_captured_pct - 0.50) < 1e-6


def test_rule_based_exits_and_ic_breach():
    s = get_settings()
    sp = _iron_condor_spread()

    # TP 55% trigger
    sp.credit_captured_pct = 0.56
    sp.pnl = 0.28
    dec = evaluate_exit(sp, s, dte_now=10)
    assert dec.should_exit is True
    assert dec.reason == "tp_55"

    # Hard stop trigger
    sp.credit_captured_pct = -1.9
    sp.pnl = -0.95  # <= -0.60 * 1.50 (-0.90)
    dec_sl = evaluate_exit(sp, s, dte_now=10)
    assert dec_sl.should_exit is True
    assert dec_sl.reason == "stop"

    # Market condition short-call breach on Iron Condor
    brief = StructureBrief(
        as_of=datetime.now(timezone.utc),
        spot=69500.0,  # Above short call 69000
        htf_bias="bull",
        location="premium",
        dealing_high=70000.0,
        dealing_low=65000.0,
        equilibrium=67500.0,
        atr_14=500.0,
        ema_20=68000.0,
        ema_50=66500.0,
        rsi_14=68.0,
        adx_14=28.0,
        trade_permission=TradePermission.SELL_PUT_SPREAD,
    )
    sp.credit_captured_pct = 0.0
    action, reason = review_open(sp, brief)
    assert action == "exit_early"
    assert reason == "spot_through_short_call"
