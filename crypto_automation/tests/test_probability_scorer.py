from datetime import datetime, timedelta, timezone

from config.settings import get_settings
from quant.probability_scorer import select_best_strategy
from schemas.contracts import StrategyName, StructureBrief, TradePermission


def _expiry_in_14_days() -> str:
    dt = datetime.now(timezone.utc) + timedelta(days=14)
    return dt.strftime("%d%m%y")


def _sample_tickers(expiry: str) -> list[dict]:
    return [
        # Put chain (spot = 66000)
        {
            "product_id": 101,
            "symbol": f"P-BTC-63000-{expiry}",
            "contract_type": "put_options",
            "strike_price": 63000,
            "greeks": {"delta": -0.22},
            "quotes": {"best_bid": 420.0, "best_ask": 430.0},
            "mark_price": 425.0,
        },
        {
            "product_id": 102,
            "symbol": f"P-BTC-61000-{expiry}",
            "contract_type": "put_options",
            "strike_price": 61000,
            "greeks": {"delta": -0.10},
            "quotes": {"best_bid": 175.0, "best_ask": 185.0},
            "mark_price": 180.0,
        },
        # Call chain (higher delta on 68000 -> lower PoP vs put spread, or wider wing)
        {
            "product_id": 201,
            "symbol": f"C-BTC-68500-{expiry}",
            "contract_type": "call_options",
            "strike_price": 68500,
            "greeks": {"delta": 0.32},
            "quotes": {"best_bid": 510.0, "best_ask": 520.0},
            "mark_price": 515.0,
        },
        {
            "product_id": 202,
            "symbol": f"C-BTC-70500-{expiry}",
            "contract_type": "call_options",
            "strike_price": 70500,
            "greeks": {"delta": 0.14},
            "quotes": {"best_bid": 205.0, "best_ask": 215.0},
            "mark_price": 210.0,
        },
    ]


def _brief(spot: float = 66000.0) -> StructureBrief:
    return StructureBrief(
        as_of=datetime.now(timezone.utc),
        spot=spot,
        htf_bias="bull",
        location="value",
        dealing_high=68000.0,
        dealing_low=64000.0,
        equilibrium=66000.0,
        atr_14=750.0,
        ema_20=66100.0,
        ema_50=65200.0,
        rsi_14=54.0,
        adx_14=21.0,
        realized_vol_14=52.0,
        atm_iv=0.55,
        expected_move=1800.0,
        trade_permission=TradePermission.SELL_PUT_SPREAD,
    )


def test_selects_highest_probability_valid_strategy():
    s = get_settings()
    exp = _expiry_in_14_days()
    tickers = _sample_tickers(exp)
    brief = _brief()

    best, evals = select_best_strategy(
        tickers,
        brief,
        [StrategyName.BEAR_CALL_SPREAD, StrategyName.BULL_PUT_SPREAD, StrategyName.IRON_CONDOR],
        s,
        size_fn=lambda _: 1,
        equity=1000.0,
    )
    assert len(evals) == 3
    assert best is not None
    # BULL_PUT_SPREAD has 0.22 short delta (~78% PoP) while BEAR_CALL_SPREAD has 0.32 short delta and IC sums both deltas
    assert best.strategy == StrategyName.BULL_PUT_SPREAD
    assert best.win_probability >= s.min_win_probability
    assert best.guardrail_passed is True


def test_rejects_strategy_below_min_win_probability():
    s = get_settings().model_copy(update={"min_win_probability": 0.90})
    exp = _expiry_in_14_days()
    tickers = _sample_tickers(exp)
    brief = _brief()

    best, evals = select_best_strategy(
        tickers,
        brief,
        [StrategyName.BULL_PUT_SPREAD],
        s,
        size_fn=lambda _: 1,
        equity=1000.0,
        force=False,
    )
    assert best is None
    assert len(evals) == 1
    assert evals[0].guardrail_passed is False
    assert any("win_prob_below_min" in r for r in evals[0].reject_reasons)
