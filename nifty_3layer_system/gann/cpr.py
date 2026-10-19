"""Central Pivot Range helpers shared by charts and trade intelligence.

CPR is a location/regime map, not an entry trigger.  All functions here are
pure so the rulebook can be replayed against historical sessions.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Optional


def _number(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def calculate_cpr(high: float, low: float, close: float) -> Dict[str, float]:
    """Return classic CPR and floor-pivot S/R levels from prior-session HLC."""
    high, low, close = _number(high), _number(low), _number(close)
    if high <= 0 or low <= 0 or close <= 0 or high < low:
        return {}

    pivot = (high + low + close) / 3.0
    raw_bc = (high + low) / 2.0
    raw_tc = (2.0 * pivot) - raw_bc
    # On unusual closes raw TC can be below raw BC.  Published CPR convention
    # always exposes the upper boundary as TC and lower as BC.
    bc, tc = min(raw_bc, raw_tc), max(raw_bc, raw_tc)
    width = tc - bc

    values = {
        "pivot": pivot,
        "bc": bc,
        "tc": tc,
        "s1": (2.0 * pivot) - high,
        "s2": pivot - (high - low),
        "s3": low - (2.0 * (high - pivot)),
        "s4": low - (3.0 * (high - pivot)),
        "r1": (2.0 * pivot) - low,
        "r2": pivot + (high - low),
        "r3": high + (2.0 * (pivot - low)),
        "r4": high + (3.0 * (pivot - low)),
        "width": width,
        "width_pct": (width / close * 100.0) if close else 0.0,
        "source_high": high,
        "source_low": low,
        "source_close": close,
    }
    return {key: round(value, 2 if key != "width_pct" else 4) for key, value in values.items()}


def ensure_r4_s4(cpr: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Fill floor-extension R4/S4 on an existing CPR dict when missing."""
    out = dict(cpr or {})
    high = _number(out.get("source_high") or out.get("pdh"))
    low = _number(out.get("source_low") or out.get("pdl"))
    pivot = _number(out.get("pivot"))
    if high <= 0 or low <= 0 or pivot <= 0 or high < low:
        return out
    if _number(out.get("r4")) <= 0:
        out["r4"] = round(high + 3.0 * (pivot - low), 2)
    if _number(out.get("s4")) <= 0:
        out["s4"] = round(low - 3.0 * (high - pivot), 2)
    return out


def session_ohlc(rows: Iterable[Dict[str, Any]], key: str) -> Dict[str, float]:
    """Aggregate a premium/index series into OHLC, ignoring invalid samples."""
    prices = [_number(row.get(key)) for row in (rows or [])]
    prices = [price for price in prices if price > 0]
    if not prices:
        return {}
    return {
        "open": round(prices[0], 2),
        "high": round(max(prices), 2),
        "low": round(min(prices), 2),
        "close": round(prices[-1], 2),
        "samples": len(prices),
    }


def classify_price(price: float, cpr: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Classify live price against CPR and expose the next directional level."""
    price = _number(price)
    cpr = dict(cpr or {})
    bc, pivot, tc = _number(cpr.get("bc")), _number(cpr.get("pivot")), _number(cpr.get("tc"))
    if price <= 0 or min(bc, pivot, tc) <= 0:
        return {"available": False, "position": "UNAVAILABLE", "bias": "NEUTRAL"}

    if price > tc:
        position, bias = "ABOVE_TC", "BULLISH"
        targets = [
            (_number(cpr.get("r1")), "R1"),
            (_number(cpr.get("r2")), "R2"),
            (_number(cpr.get("r3")), "R3"),
            (_number(cpr.get("r4")), "R4"),
        ]
        invalidation = tc
    elif price < bc:
        position, bias = "BELOW_BC", "BEARISH"
        targets = [
            (_number(cpr.get("s1")), "S1"),
            (_number(cpr.get("s2")), "S2"),
            (_number(cpr.get("s3")), "S3"),
            (_number(cpr.get("s4")), "S4"),
        ]
        invalidation = bc
    else:
        position, bias = "INSIDE_CPR", "RANGE"
        if price >= pivot:
            targets = [(tc, "TC"), (_number(cpr.get("r1")), "R1")]
        else:
            targets = [(bc, "BC"), (_number(cpr.get("s1")), "S1")]
        invalidation = pivot

    valid_targets = [(px, label) for px, label in targets if px > 0]
    if bias == "BEARISH":
        ahead = [(px, label) for px, label in valid_targets if px < price]
        ahead.sort(reverse=True)
    else:
        ahead = [(px, label) for px, label in valid_targets if px > price]
        ahead.sort()
    next_px, next_label = ahead[0] if ahead else (0.0, "")

    width_pct = _number(cpr.get("width_pct"))
    if width_pct <= 0.08:
        width_class = "NARROW"
    elif width_pct >= 0.35:
        width_class = "WIDE"
    else:
        width_class = "NORMAL"

    return {
        "available": True,
        "position": position,
        "bias": bias,
        "width_class": width_class,
        "distance_to_pivot": round(price - pivot, 2),
        "distance_to_bc": round(price - bc, 2),
        "distance_to_tc": round(price - tc, 2),
        "next_level": next_label,
        "next_price": round(next_px, 2) if next_px else None,
        "next_distance": round(abs(next_px - price), 2) if next_px else None,
        "invalidation": round(invalidation, 2),
    }


def cpr_from_rows(rows: Iterable[Dict[str, Any]], key: str) -> Dict[str, Any]:
    """Build a CPR payload from a prior-session price series."""
    ohlc = session_ohlc(rows, key)
    if not ohlc:
        return {"available": False, "reason": "No prior-session premium history"}
    cpr = calculate_cpr(ohlc["high"], ohlc["low"], ohlc["close"])
    if not cpr:
        return {"available": False, "reason": "Invalid prior-session premium OHLC"}
    return {"available": True, "ohlc": ohlc, **cpr}
