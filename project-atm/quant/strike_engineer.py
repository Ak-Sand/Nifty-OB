"""Fortnightly expiry picker and listed-strike credit-spread builder."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from config.settings import Settings
from schemas.contracts import OptionLeg, StrategyName, TradePermission, TradePlan


def _parse_expiry_from_symbol(symbol: str) -> Optional[str]:
    # C-BTC-95000-280326 -> 280326
    parts = symbol.split("-")
    if len(parts) >= 4:
        return parts[-1]
    return None


def _expiry_to_date(code: str) -> Optional[datetime]:
    # DDMMYY
    try:
        return datetime.strptime(code, "%d%m%y").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def expiry_code_to_dte(code: str, now: Optional[datetime] = None) -> Optional[int]:
    dt = _expiry_to_date(code)
    if not dt:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0, (dt.date() - now.date()).days)


def pick_fortnightly_expiry(
    tickers: List[dict],
    settings: Settings,
    now: Optional[datetime] = None,
) -> Optional[Tuple[str, int]]:
    """Return (expiry_code, dte) closest to target_dte inside the window."""
    now = now or datetime.now(timezone.utc)
    lo, hi = settings.dte_window
    candidates: Dict[str, int] = {}
    for t in tickers:
        sym = t.get("symbol") or ""
        code = _parse_expiry_from_symbol(sym)
        if not code:
            continue
        dte = expiry_code_to_dte(code, now)
        if dte is None:
            continue
        if lo <= dte <= hi:
            candidates[code] = dte
    if not candidates:
        logger.warning("No BTC option expiry in DTE window {}", settings.dte_window)
        return None
    best = min(candidates.items(), key=lambda kv: abs(kv[1] - settings.target_dte))
    return best


def _option_type(symbol: str, contract_type: str = "") -> Optional[str]:
    ct = (contract_type or "").lower()
    if "call" in ct or symbol.startswith("C-"):
        return "call"
    if "put" in ct or symbol.startswith("P-"):
        return "put"
    return None


def _mid(t: dict) -> Optional[float]:
    q = t.get("quotes") or {}
    bid = q.get("best_bid")
    ask = q.get("best_ask")
    mark = t.get("mark_price") or t.get("close")
    try:
        if bid is not None and ask is not None and float(bid) > 0 and float(ask) > 0:
            return (float(bid) + float(ask)) / 2.0
        if mark is not None:
            return float(mark)
    except (TypeError, ValueError):
        return None
    return None


def _delta(t: dict) -> Optional[float]:
    g = t.get("greeks") or {}
    try:
        return float(g.get("delta"))
    except (TypeError, ValueError):
        return None


def _strike(t: dict) -> Optional[float]:
    try:
        return float(t.get("strike_price"))
    except (TypeError, ValueError):
        return None


def build_credit_spread(
    tickers: List[dict],
    permission: TradePermission,
    spot: float,
    settings: Settings,
    size: int,
    expected_move: Optional[float] = None,
    thesis: str = "",
) -> Optional[TradePlan]:
    picked = pick_fortnightly_expiry(tickers, settings)
    if not picked:
        return None
    expiry, dte = picked
    if dte < settings.min_dte_new_credit:
        return None

    chain = [t for t in tickers if _parse_expiry_from_symbol(t.get("symbol") or "") == expiry]
    puts = [t for t in chain if _option_type(t.get("symbol", ""), t.get("contract_type", "")) == "put"]
    calls = [t for t in chain if _option_type(t.get("symbol", ""), t.get("contract_type", "")) == "call"]

    em = expected_move or (spot * 0.05)
    if permission == TradePermission.SELL_PUT_SPREAD:
        return _one_side(
            puts, "put", StrategyName.BULL_PUT_SPREAD, spot, em, settings, size, expiry, dte, thesis, short_below=True
        )
    if permission == TradePermission.SELL_CALL_SPREAD:
        return _one_side(
            calls, "call", StrategyName.BEAR_CALL_SPREAD, spot, em, settings, size, expiry, dte, thesis, short_below=False
        )
    if permission == TradePermission.IRON_CONDOR:
        put_plan = _one_side(
            puts, "put", StrategyName.BULL_PUT_SPREAD, spot, em, settings, size, expiry, dte, thesis, short_below=True
        )
        call_plan = _one_side(
            calls, "call", StrategyName.BEAR_CALL_SPREAD, spot, em, settings, size, expiry, dte, thesis, short_below=False
        )
        if not put_plan or not call_plan:
            return None
        legs = put_plan.legs + call_plan.legs
        credit = put_plan.estimated_credit + call_plan.estimated_credit
        put_width = abs(put_plan.short_strike - put_plan.wing_strike)
        call_width = abs(call_plan.short_strike - call_plan.wing_strike)
        max_loss = max(
            max(put_width, call_width) * size * float(settings.contract_value) - credit,
            float(settings.contract_value),
        )
        return TradePlan(
            strategy=StrategyName.IRON_CONDOR,
            expiry=expiry,
            dte=dte,
            legs=legs,
            size=size,
            estimated_credit=credit,
            max_loss=max_loss,
            short_strike=put_plan.short_strike,
            wing_strike=put_plan.wing_strike,
            thesis=thesis or "Iron condor inside value with rich vol",
            spot_at_entry=spot,
        )
    return None


def _one_side(
    options: List[dict],
    opt_type: str,
    strategy: StrategyName,
    spot: float,
    expected_move: float,
    settings: Settings,
    size: int,
    expiry: str,
    dte: int,
    thesis: str,
    short_below: bool,
) -> Optional[TradePlan]:
    target = settings.short_delta_target
    # Filter outside expected move
    candidates = []
    for t in options:
        k = _strike(t)
        d = _delta(t)
        mid = _mid(t)
        if k is None or d is None or mid is None:
            continue
        if short_below:
            if k > spot - expected_move:
                continue
            abs_d = abs(d)
        else:
            if k < spot + expected_move:
                continue
            abs_d = abs(d)
        candidates.append((abs(abs_d - target), t, k, d, mid))
    if not candidates:
        logger.warning("No short-strike candidates outside expected move for {}", strategy)
        return None
    candidates.sort(key=lambda x: x[0])
    _, short_t, short_k, short_d, short_mid = candidates[0]

    wing_width = settings.wing_width_usd
    wing_candidates = []
    for t in options:
        k = _strike(t)
        mid = _mid(t)
        if k is None or mid is None:
            continue
        if short_below and k <= short_k - wing_width * 0.8:
            wing_candidates.append((abs(k - (short_k - wing_width)), t, k, mid))
        if not short_below and k >= short_k + wing_width * 0.8:
            wing_candidates.append((abs(k - (short_k + wing_width)), t, k, mid))
    if not wing_candidates:
        logger.warning("No wing candidates for short strike {}", short_k)
        return None
    wing_candidates.sort(key=lambda x: x[0])
    _, wing_t, wing_k, wing_mid = wing_candidates[0]

    # Delta India BTC options: quoted premium * contract_value = USD cashflow.
    cv = float(settings.contract_value)
    credit_pts = (short_mid - wing_mid) * size
    width = abs(short_k - wing_k)
    max_loss_pts = max(width * size - credit_pts, 0.0)
    credit = credit_pts * cv
    max_loss = max(max_loss_pts * cv, cv)

    wing_leg = OptionLeg(
        product_id=int(wing_t.get("product_id") or 0),
        symbol=str(wing_t.get("symbol")),
        side="buy",
        size=size,
        strike=wing_k,
        option_type=opt_type,  # type: ignore[arg-type]
        limit_price=wing_mid,
        mark_price=wing_mid,
        delta=_delta(wing_t),
    )
    short_leg = OptionLeg(
        product_id=int(short_t.get("product_id") or 0),
        symbol=str(short_t.get("symbol")),
        side="sell",
        size=size,
        strike=short_k,
        option_type=opt_type,  # type: ignore[arg-type]
        limit_price=short_mid,
        mark_price=short_mid,
        delta=short_d,
    )
    # Wing first ordering in the plan list
    return TradePlan(
        strategy=strategy,
        expiry=expiry,
        dte=dte,
        legs=[wing_leg, short_leg],
        size=size,
        estimated_credit=credit,
        max_loss=max_loss,
        short_strike=short_k,
        wing_strike=wing_k,
        thesis=thesis,
        spot_at_entry=spot,
    )


def oi_walls(tickers: List[dict], expiry: str) -> Tuple[Optional[float], Optional[float]]:
    by_strike: Dict[float, Dict[str, float]] = defaultdict(lambda: {"call": 0.0, "put": 0.0})
    for t in tickers:
        if _parse_expiry_from_symbol(t.get("symbol") or "") != expiry:
            continue
        k = _strike(t)
        if k is None:
            continue
        oi = float(t.get("oi") or 0)
        ot = _option_type(t.get("symbol", ""), t.get("contract_type", ""))
        if ot == "call":
            by_strike[k]["call"] += oi
        elif ot == "put":
            by_strike[k]["put"] += oi
    if not by_strike:
        return None, None
    call_wall = max(by_strike.items(), key=lambda kv: kv[1]["call"])[0]
    put_wall = max(by_strike.items(), key=lambda kv: kv[1]["put"])[0]
    return call_wall, put_wall
