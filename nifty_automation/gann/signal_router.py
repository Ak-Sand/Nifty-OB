"""Route Gann decision by day type and attach trade_map intelligence."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from gann.day_classifier import DayContext, classify_day
from gann import order_block
from gann.premium_confluence import build_premium_map, build_trade_map
from gann.setup_intelligence import build_setup_intelligence
from gann.trend_pullback import assess_be_reversal, build_trend_decision


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value or default)
    except (TypeError, ValueError):
        return default


def compute_emas(df) -> Dict[str, float]:
    """Latest EMA 5/12/20 from OHLC dataframe."""
    out: Dict[str, float] = {}
    if df is None or getattr(df, "empty", True):
        return out
    try:
        from indicators.technical import TechnicalIndicators

        ti = TechnicalIndicators()
        for period in (5, 12, 20):
            series = ti.calculate_ema(df["close"], period=period)
            if len(series.dropna()) > 0:
                out[f"ema_{period}"] = round(float(series.iloc[-1]), 2)
    except Exception:
        pass
    return out


def _candles_from_df(df, limit: int = 40) -> List[Dict[str, Any]]:
    if df is None or getattr(df, "empty", True):
        return []
    rows = []
    try:
        subset = df.tail(limit)
        for _, row in subset.iterrows():
            rows.append(
                {
                    "open": float(row.get("open", row["open"])),
                    "high": float(row.get("high", row["high"])),
                    "low": float(row.get("low", row["low"])),
                    "close": float(row.get("close", row["close"])),
                }
            )
    except Exception:
        pass
    return rows


def _no_trade_decision(symbol: str, scalp_label: str, t1: float, t2: float, reason: str) -> Dict[str, Any]:
    return {
        "action": "WAIT",
        "action_label": "SIT OUT",
        "bias": "NEUTRAL",
        "confidence": "LOW",
        "headline": reason,
        "why": reason,
        "next": "Wait for trend day or active range with premium movement",
        "avoid": "Dead range — premiums not paying",
        "focus_prices": [],
        "support": None,
        "resistance": None,
        "premium_plan": None,
        "mode": "scalp",
        "symbol": symbol.upper(),
        "scalp_label": scalp_label,
        "target_premium_pts": {"t1": t1, "t2": t2},
    }


def route_trade_decision(
    *,
    df,
    spot: float,
    blocks: List[Dict[str, Any]],
    gann_levels: List[Dict[str, Any]],
    breakeven: Dict[str, Any],
    contract: Dict[str, Any],
    adaptive: Dict[str, Any],
    symbol: str,
    market: Dict[str, Any],
    index_cpr: Dict[str, Any],
    premium_cpr: Dict[str, Any],
    tape: Dict[str, Any],
    regime: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Classify day, route signal engine, attach day_context and trade_map."""
    symbol = str(symbol or "NIFTY").upper()
    weights = adaptive or {}
    t1 = float(weights.get("premium_t1") or 20.0)
    t2 = float(weights.get("premium_t2") or 50.0)
    scalp_label = str(weights.get("scalp_label") or f"{int(t1)}-{int(t2)}")

    emas = compute_emas(df)
    ema5 = _num(emas.get("ema_5"))
    ema12 = _num(emas.get("ema_12"))
    ema20 = _num(emas.get("ema_20"))
    candles = _candles_from_df(df)

    day_ctx = classify_day(
        spot=spot,
        ema5=ema5,
        ema12=ema12,
        ema20=ema20,
        day_change_pct=market.get("day_change_pct"),
        regime=regime,
        index_cpr=index_cpr,
        opening_range=(index_cpr or {}).get("opening_range"),
        tape=tape,
        market=market,
        candles=candles,
    )
    day_dict = day_ctx.to_dict()

    be = breakeven or {}
    contracts = (contract or {}).get("contracts") or {}
    ce_contract = dict(contracts.get("CE") or {})
    pe_contract = dict(contracts.get("PE") or {})
    seed_ce = _num(be.get("seed_ce_ltp") or be.get("ce_ltp"))
    seed_pe = _num(be.get("seed_pe_ltp") or be.get("pe_ltp"))
    live_ce = _num(ce_contract.get("ltp") or be.get("ce_ltp"))
    live_pe = _num(pe_contract.get("ltp") or be.get("pe_ltp"))

    be_up = _num(be.get("upper_breakeven"))
    be_dn = _num(be.get("lower_breakeven"))

    style = day_ctx.trade_style
    side = "PE" if day_ctx.day_type == "TREND_DOWN" else "CE" if day_ctx.day_type == "TREND_UP" else ""
    if not side and day_ctx.premium_activity == "EXPANDING_PE":
        side = "PE"
    elif not side and day_ctx.premium_activity == "EXPANDING_CE":
        side = "CE"

    pe_map = build_premium_map(side="PE", seed_ltp=seed_pe or live_pe, current_ltp=live_pe, premium_cpr=premium_cpr)
    ce_map = build_premium_map(side="CE", seed_ltp=seed_ce or live_ce, current_ltp=live_ce, premium_cpr=premium_cpr)
    premium_map = pe_map if side == "PE" else ce_map if side == "CE" else pe_map

    index_levels = {
        "ema5": ema5,
        "ema12": ema12,
        "ema20": ema20,
        "be_plus": be_up,
        "be_minus": be_dn,
    }

    decision: Dict[str, Any]
    confluence = {"score": 0, "checks": []}

    if style == "NO_TRADE":
        reason = "Range day — premiums flat/chop. Sit out until active range or trend."
        if day_ctx.range_mode == "DEAD":
            reason = f"Range DEAD — premiums {day_ctx.premium_activity.lower()}. No edge today."
        decision = _no_trade_decision(symbol, scalp_label, t1, t2, reason)
    elif style == "EMA_PULLBACK":
        be_dec = assess_be_reversal(
            spot=spot,
            day_type=day_ctx.day_type,
            be_up=be_up,
            be_dn=be_dn,
            tape=tape or {},
            market=market or {},
            opposite_map=ce_map if day_ctx.day_type == "TREND_DOWN" else pe_map,
            ce_contract=ce_contract,
            pe_contract=pe_contract,
            symbol=symbol,
            scalp_label=scalp_label,
            t1=t1,
            t2=t2,
        )
        if be_dec:
            decision = be_dec
            side = "CE" if day_ctx.day_type == "TREND_DOWN" else "PE"
            premium_map = ce_map if side == "CE" else pe_map
            confluence = {"score": 2, "checks": ["be_exhaustion", "opposite_premium_wake"]}
        else:
            decision, confluence = build_trend_decision(
                day_context=day_dict,
                spot=spot,
                ema5=ema5,
                ema12=ema12,
                ema20=ema20,
                candles=candles,
                premium_map=premium_map,
                tape=tape or {},
                market=market or {},
                be_up=be_up,
                be_dn=be_dn,
                ce_contract=ce_contract,
                pe_contract=pe_contract,
                symbol=symbol,
                scalp_label=scalp_label,
                t1=t1,
                t2=t2,
            )
            if "PE" in str(decision.get("action") or ""):
                side = "PE"
                premium_map = pe_map
            elif "CE" in str(decision.get("action") or ""):
                side = "CE"
                premium_map = ce_map
    else:
        decision = order_block.build_trade_decision(
            blocks,
            spot,
            gann_levels=gann_levels,
            breakeven=breakeven,
            contract=contract,
            adaptive=adaptive,
            symbol=symbol,
        )
        act = str(decision.get("action") or "")
        if "PE" in act:
            side = "PE"
            premium_map = pe_map
        elif "CE" in act:
            side = "CE"
            premium_map = ce_map
        if day_ctx.range_mode == "ACTIVE" and str(decision.get("action") or "").startswith("BUY"):
            confluence = {"score": 2, "checks": ["active_range", f"premium_{day_ctx.premium_activity.lower()}"]}

    if not side:
        side = "PE" if "PE" in str(decision.get("action") or "") else "CE" if "CE" in str(decision.get("action") or "") else "PE"

    trade_map = build_trade_map(
        day_context=day_dict,
        premium_map=premium_map,
        side=side,
        index_levels=index_levels,
        confluence=confluence,
    )

    decision["day_context"] = day_dict
    decision["trade_map"] = trade_map
    decision["premium_maps"] = {"CE": ce_map, "PE": pe_map}
    decision["mode"] = "day_engine"

    cpr_ctx = {}
    try:
        from gann.cpr import classify_price

        cpr_ctx = classify_price(spot, index_cpr or {})
    except Exception:
        pass

    decision["setup"] = build_setup_intelligence(
        decision=decision,
        day_context=day_dict,
        trade_map=trade_map,
        premium_map=premium_map,
        spot=spot,
        index_cpr=index_cpr or {},
        market=market or {},
        blocks=blocks,
        gann_levels=gann_levels,
        breakeven=be,
        tape=tape,
        setup_conditions=decision.get("setup_conditions"),
    )
    if cpr_ctx.get("available"):
        decision["setup"]["index_context"]["cpr"]["lane"] = cpr_ctx.get("position")

    return decision
