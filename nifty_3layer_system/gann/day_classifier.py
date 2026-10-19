"""Classify index session: trend vs range, premium activity, and trade style."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value or default)
    except (TypeError, ValueError):
        return default


@dataclass
class DayContext:
    day_type: str = "UNKNOWN"
    range_mode: Optional[str] = None
    premium_activity: str = "UNKNOWN"
    trade_style: str = "NO_TRADE"
    confidence: str = "LOW"
    reasons: List[str] = field(default_factory=list)
    ema5: float = 0.0
    ema12: float = 0.0
    ema20: float = 0.0
    adx: float = 0.0
    regime: str = "UNKNOWN"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _premium_chop(tape: Dict[str, Any], market: Dict[str, Any]) -> bool:
    ce = abs(_num(tape.get("ce_fast_pct")))
    pe = abs(_num(tape.get("pe_fast_pct")))
    if ce >= 2.0 and pe >= 2.0:
        return True
    ce_seed = abs(_num(market.get("ce_premium_chg_pct")))
    pe_seed = abs(_num(market.get("pe_premium_chg_pct")))
    return ce_seed >= 3.0 and pe_seed >= 3.0


def _premium_lead(tape: Dict[str, Any], market: Dict[str, Any]) -> str:
    ce_fast = _num(tape.get("ce_fast_pct"))
    pe_fast = _num(tape.get("pe_fast_pct"))
    ce_seed = _num(market.get("ce_premium_chg_pct"))
    pe_seed = _num(market.get("pe_premium_chg_pct"))
    if pe_fast >= 3.0 and ce_fast <= 1.5:
        return "EXPANDING_PE"
    if ce_fast >= 3.0 and pe_fast <= 1.5:
        return "EXPANDING_CE"
    if pe_seed >= 5.0 and ce_seed <= 2.0:
        return "EXPANDING_PE"
    if ce_seed >= 5.0 and pe_seed <= 2.0:
        return "EXPANDING_CE"
    if _premium_chop(tape, market):
        return "CHOP"
    if max(abs(ce_fast), abs(pe_fast), abs(ce_seed), abs(pe_seed)) < 1.5:
        return "FLAT"
    if pe_fast > ce_fast + 1.0 or pe_seed > ce_seed + 2.0:
        return "EXPANDING_PE"
    if ce_fast > pe_fast + 1.0 or ce_seed > pe_seed + 2.0:
        return "EXPANDING_CE"
    return "MIXED"


def _or_width(spot: float, opening_range: Dict[str, Any]) -> float:
    hi = _num(opening_range.get("high"))
    lo = _num(opening_range.get("low"))
    if hi <= 0 or lo <= 0 or hi <= lo:
        return 9999.0
    return hi - lo


def _lower_highs(candles: List[Dict[str, Any]], n: int = 6) -> bool:
    rows = list(candles or [])[-n:]
    if len(rows) < 3:
        return False
    highs = [_num(r.get("high")) for r in rows]
    return highs[-1] <= highs[-2] <= highs[-3] if len(highs) >= 3 else False


def _higher_lows(candles: List[Dict[str, Any]], n: int = 6) -> bool:
    rows = list(candles or [])[-n:]
    if len(rows) < 3:
        return False
    lows = [_num(r.get("low")) for r in rows]
    return lows[-1] >= lows[-2] >= lows[-3] if len(lows) >= 3 else False


def classify_day(
    *,
    spot: float,
    ema5: float = 0.0,
    ema12: float = 0.0,
    ema20: float = 0.0,
    day_change_pct: Optional[float] = None,
    regime: Optional[Dict[str, Any]] = None,
    index_cpr: Optional[Dict[str, Any]] = None,
    opening_range: Optional[Dict[str, Any]] = None,
    tape: Optional[Dict[str, Any]] = None,
    market: Optional[Dict[str, Any]] = None,
    candles: Optional[List[Dict[str, Any]]] = None,
) -> DayContext:
    """Return day_type, range_mode, premium_activity, and trade_style."""
    regime = regime or {}
    index_cpr = index_cpr or {}
    opening_range = opening_range or index_cpr.get("opening_range") or {}
    tape = tape or {}
    market = market or {}
    candles = candles or []

    reg_name = str(regime.get("regime") or "UNKNOWN").upper()
    adx = _num(regime.get("adx"))
    day_chg = day_change_pct if day_change_pct is not None else _num(market.get("day_change_pct"), default=0.0)
    premium_activity = _premium_lead(tape, market)
    reasons: List[str] = []
    ctx = DayContext(
        ema5=round(ema5, 2),
        ema12=round(ema12, 2),
        ema20=round(ema20, 2),
        adx=round(adx, 1),
        regime=reg_name,
        premium_activity=premium_activity,
    )

    trend_down_score = 0
    trend_up_score = 0
    if reg_name in ("TRENDING_DOWN",) or (adx >= 22 and ema12 > 0 and spot < ema12):
        trend_down_score += 1
        reasons.append("regime/EMA bearish")
    if day_chg <= -0.30:
        trend_down_score += 1
        reasons.append(f"day {day_chg:.2f}%")
    if ema12 > 0 and ema20 > 0 and spot < ema12 <= ema20:
        trend_down_score += 1
        reasons.append("below EMA12/20")
    if _lower_highs(candles):
        trend_down_score += 1
        reasons.append("lower highs")

    if reg_name in ("TRENDING_UP",) or (adx >= 22 and ema12 > 0 and spot > ema12):
        trend_up_score += 1
    if day_chg >= 0.30:
        trend_up_score += 1
    if ema12 > 0 and ema20 > 0 and spot > ema12 >= ema20:
        trend_up_score += 1
    if _higher_lows(candles):
        trend_up_score += 1

    if trend_down_score >= 3 and premium_activity != "EXPANDING_CE":
        ctx.day_type = "TREND_DOWN"
        ctx.trade_style = "EMA_PULLBACK"
        ctx.confidence = "HIGH" if trend_down_score >= 4 else "MED"
        ctx.reasons = reasons
        return ctx
    if trend_down_score >= 3 and premium_activity == "EXPANDING_CE":
        reasons.append("CE expanding — skip TREND_DOWN PE lock")

    if trend_up_score >= 3 and premium_activity != "EXPANDING_PE":
        ctx.day_type = "TREND_UP"
        ctx.trade_style = "EMA_PULLBACK"
        ctx.confidence = "HIGH" if trend_up_score >= 4 else "MED"
        ctx.reasons = [r for r in reasons if r] or ["uptrend structure"]
        return ctx
    if trend_up_score >= 3 and premium_activity == "EXPANDING_PE":
        reasons.append("PE expanding — skip TREND_UP CE lock")

    ctx.day_type = "RANGE_BOUND"
    or_w = _or_width(spot, opening_range)
    or_pct = (or_w / spot * 100.0) if spot > 0 else 999.0

    if premium_activity in ("FLAT", "CHOP") or (
        abs(_num(tape.get("ce_fast_pct"))) < 1.5 and abs(_num(tape.get("pe_fast_pct"))) < 1.5
    ):
        ctx.range_mode = "DEAD"
        ctx.trade_style = "NO_TRADE"
        ctx.confidence = "HIGH"
        ctx.reasons = ["range day", f"premiums {premium_activity.lower()}"]
        return ctx

    if premium_activity in ("EXPANDING_CE", "EXPANDING_PE", "MIXED") and or_pct <= 0.20:
        ctx.range_mode = "ACTIVE"
        ctx.trade_style = "LEVEL_SCALP"
        ctx.confidence = "MED"
        ctx.reasons = [f"active range ({or_w:.0f}pt box)", f"premium {premium_activity.lower()}"]
        return ctx

    ctx.range_mode = "DEAD"
    ctx.trade_style = "NO_TRADE"
    ctx.confidence = "MED"
    ctx.reasons = ["range day — no clean premium lead"]
    return ctx
