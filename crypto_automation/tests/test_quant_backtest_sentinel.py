"""Tests for 14-16 DTE quant enrichment, 90-day regime backtester, 2-week exits, Sentinel, & multi-symbol correlation."""

import asyncio
from datetime import datetime, timedelta, timezone

from config.settings import Settings
from execution.optimum_exit import evaluate_exit
from main import _detect_sentinel_trigger
from quant.regime_backtester import run_90d_regime_backtest
from quant.structure_brief import build_structure_brief
from risk.guardrails import clamp_tactical_overrides, validate_portfolio_correlation
from schemas.contracts import ActiveSpread, OptionLeg, StrategyName, TradePlan


def _synthetic_90d_candles(spot: float = 65000.0):
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=88)
    out = []
    px = spot
    for h in range(88 * 24):
        ts = int((start + timedelta(hours=h)).timestamp())
        # Controlled mean-reverting oscillation
        px = spot + 900.0 * (((h % 48) - 24) / 24.0)
        out.append({"time": ts, "open": px - 40, "high": px + 110, "low": px - 110, "close": px, "volume": 100.0})
    return out


def test_enriched_structure_brief_and_90d_backtester():
    s = Settings()
    candles = _synthetic_90d_candles()
    now = datetime.now(timezone.utc)
    # Find nearest Friday in 14..16 DTE or use +15d
    exp_dt = now + timedelta(days=15)
    while exp_dt.weekday() != 4:
        exp_dt += timedelta(days=1)
        if (exp_dt.date() - now.date()).days > 16:
            exp_dt = now + timedelta(days=15)
            break
    exp = exp_dt.strftime("%d%m%y")

    tickers = [
        {"symbol": f"P-BTC-62000-{exp}", "strike_price": 62000, "oi": 500, "greeks": {"delta": -0.24}, "quotes": {"best_bid": 310, "best_ask": 330, "mark_iv": 0.62}},
        {"symbol": f"P-BTC-60000-{exp}", "strike_price": 60000, "oi": 900, "greeks": {"delta": -0.14}, "quotes": {"best_bid": 150, "best_ask": 165, "mark_iv": 0.65}},
        {"symbol": f"C-BTC-68000-{exp}", "strike_price": 68000, "oi": 700, "greeks": {"delta": 0.25}, "quotes": {"best_bid": 300, "best_ask": 320, "mark_iv": 0.56}},
        {"symbol": f"C-BTC-70000-{exp}", "strike_price": 70000, "oi": 1100, "greeks": {"delta": 0.14}, "quotes": {"best_bid": 140, "best_ask": 155, "mark_iv": 0.58}},
    ]
    brief = build_structure_brief(candles[-120:], tickers, s, spot_override=65000.0)
    assert brief.expected_move_1sd_usd is not None and brief.expected_move_1sd_usd > 0
    assert brief.iv_minus_rv is not None
    assert brief.skew_25d_rr == 6.0  # 62% put IV - 56% call IV
    assert brief.max_pain in (60000.0, 62000.0, 68000.0, 70000.0)
    assert brief.call_oi_wall == 70000.0 and brief.put_oi_wall == 60000.0

    bt = run_90d_regime_backtest(candles, strategy=StrategyName.IRON_CONDOR, end_date=now)
    assert bt["window_days"] == 90
    assert bt["sample_size"] >= 4
    assert 0.0 <= bt["win_rate"] <= 1.0
    assert "expectancy_net_fees" in bt and "profit_factor" in bt and "max_drawdown" in bt


def test_two_week_exits_sentinel_triggers_and_correlation():
    s = Settings()
    sp = ActiveSpread(
        id="spr-2w",
        strategy=StrategyName.BULL_PUT_SPREAD,
        expiry="241226",
        dte_at_entry=15,
        size=1,
        entry_credit=0.40,
        max_loss=1.60,
        short_strike=63000.0,
        wing_strike=61000.0,
        spot_at_entry=66000.0,
        opened_at=datetime.now(timezone.utc),
        legs=[
            OptionLeg(product_id=1, symbol="P-BTC-61000-241226", side="buy", size=1, strike=61000.0, option_type="put"),
            OptionLeg(product_id=2, symbol="P-BTC-63000-241226", side="sell", size=1, strike=63000.0, option_type="put"),
        ],
    )
    # 1.3x credit stop (-0.52) even when max loss stop is -0.96
    sp.pnl = -0.53
    dec_credit_stop = evaluate_exit(sp, s, dte_now=10)
    assert dec_credit_stop.should_exit is True and dec_credit_stop.reason == "stop"

    # 3-DTE mandatory time stop
    sp.pnl = 0.05
    dec_dte = evaluate_exit(sp, s, dte_now=3)
    assert dec_dte.should_exit is True and dec_dte.reason == "expiry"

    # Daily-close spot invalidation below short put strike 63000
    dec_daily = evaluate_exit(sp, s, dte_now=8, daily_close_spot=62500.0)
    assert dec_daily.should_exit is True and dec_daily.reason == "daily_close_spot_invalidation"

    # Sentinel event triggers
    brief_close = build_structure_brief([], [], s, spot_override=63500.0)
    brief_close.htf_bias = "bear"
    st = {}
    trig = _detect_sentinel_trigger(sp, brief_close, {"checked": True, "in_sync": True}, st, s, 1000.0)
    assert trig is not None and "spot_within_2.5pct_of_short" in trig

    # Strategist override clamp
    clamped = clamp_tactical_overrides(risk_scale=0.3, target_delta=0.10, wing_width_usd=4000.0)
    assert clamped == {"risk_scale": 0.5, "target_delta": 0.16, "wing_width_usd": 3000.0}

    # Multi-symbol portfolio correlation block: BTC + ETH same-direction BULL_PUT_SPREAD blocked
    eth_plan = TradePlan(
        strategy=StrategyName.BULL_PUT_SPREAD,
        expiry="241226",
        dte=15,
        symbol="ETH",
        size=1,
        estimated_credit=0.20,
        max_loss=1.00,
        short_strike=3100.0,
        wing_strike=3000.0,
        spot_at_entry=3300.0,
        legs=[
            OptionLeg(product_id=10, symbol="P-ETH-3000-241226", side="buy", size=1, strike=3000.0, option_type="put"),
            OptionLeg(product_id=11, symbol="P-ETH-3100-241226", side="sell", size=1, strike=3100.0, option_type="put"),
        ],
    )
    verdict = validate_portfolio_correlation(eth_plan, [sp.model_dump()], equity=10.0, settings=s)
    assert verdict.accepted is False
    assert any("correlated_crypto_same_direction" in r for r in verdict.reasons)
