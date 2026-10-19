"""Premium Gann center/targets as S/R plus premium CPR — builds trade_map."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from gann.cpr import classify_price
from gann.trade_strategy import premium_center, premium_stop, premium_targets

PREMIUM_CENTER_TOL_ABS = 3.0
PREMIUM_CENTER_TOL_PCT = 0.025


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value or default)
    except (TypeError, ValueError):
        return default


def build_premium_map(
    *,
    side: str,
    seed_ltp: float,
    current_ltp: float,
    premium_cpr: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Map Gann center, stop, T1-T5 and premium CPR for one option side."""
    side = str(side or "PE").upper()
    seed = _num(seed_ltp)
    ltp = _num(current_ltp)
    center = premium_center(seed) if seed > 0 else premium_center(ltp)
    if center <= 0 and ltp > 0:
        center = premium_center(ltp)
    stop = premium_stop(center) if center > 0 else 0.0
    targets = premium_targets(center, count=5) if center > 0 else []
    tol = max(PREMIUM_CENTER_TOL_ABS, center * PREMIUM_CENTER_TOL_PCT) if center > 0 else PREMIUM_CENTER_TOL_ABS

    cpr_side = dict((premium_cpr or {}).get(side.lower()) or {})
    cpr_ctx = classify_price(ltp, cpr_side) if ltp > 0 else {"available": False}

    target_rows = [
        {"label": f"T{i}", "price": round(t, 2), "pts": round(t - ltp, 2) if ltp > 0 else 0.0}
        for i, t in enumerate(targets, 1)
    ]
    above = [row for row in target_rows if row["price"] > ltp]
    below = [row for row in target_rows if row["price"] <= ltp]
    nearest_target = above[0] if above else (target_rows[-1] if target_rows else None)

    support: List[Dict[str, Any]] = []
    if stop > 0:
        support.append({"price": round(stop, 2), "label": "Gann stop"})
    if center > 0:
        support.append({"price": round(center, 2), "label": "Gann center"})
    if cpr_ctx.get("available"):
        bc = _num(cpr_side.get("bc"))
        if bc > 0:
            support.append({"price": round(bc, 2), "label": "Premium CPR BC"})

    resistance: List[Dict[str, Any]] = []
    for row in target_rows[:3]:
        if row["price"] > ltp:
            resistance.append({"price": row["price"], "label": f"Gann {row['label']}"})
    if cpr_ctx.get("available"):
        tc = _num(cpr_side.get("tc"))
        if tc > ltp:
            resistance.append({"price": round(tc, 2), "label": "Premium CPR TC"})

    at_center = center > 0 and abs(ltp - center) <= tol
    at_t1 = bool(targets) and ltp >= targets[0] * 0.95 if targets else False

    return {
        "side": side,
        "seed": round(seed, 2) if seed > 0 else round(ltp, 2),
        "ltp": round(ltp, 2),
        "center": round(center, 2),
        "stop": round(stop, 2),
        "targets": target_rows,
        "at_center": at_center,
        "at_t1": at_t1,
        "center_tolerance": round(tol, 2),
        "nearest_target": nearest_target,
        "support": support,
        "resistance": resistance,
        "cpr": cpr_ctx,
        "cpr_levels": {
            "bc": cpr_side.get("bc"),
            "pivot": cpr_side.get("pivot"),
            "tc": cpr_side.get("tc"),
        },
    }


def realistic_targets(
    day_type: str,
    trade_style: str,
    premium_map: Dict[str, Any],
) -> Dict[str, Any]:
    """Day-type ceiling for achievable Gann targets."""
    targets = premium_map.get("targets") or []
    t1 = targets[0] if len(targets) > 0 else {}
    t2 = targets[1] if len(targets) > 1 else {}
    t3 = targets[2] if len(targets) > 2 else {}
    ltp = _num(premium_map.get("ltp"))

    if trade_style == "NO_TRADE":
        return {
            "realistic_today": None,
            "t1": t1,
            "t2": t2,
            "t3": t3,
            "reason": "Range dead — premiums not moving; no target expected",
        }

    if day_type.startswith("TREND"):
        if premium_map.get("at_t1") and t2:
            return {
                "realistic_today": "T2",
                "t1": t1,
                "t2": t2,
                "t3": t3,
                "reason": "Trend day above T1 — T2 in play; T3 runner stretch",
            }
        return {
            "realistic_today": "T1",
            "t1": t1,
            "t2": t2,
            "t3": t3,
            "reason": "Trend day from center — T1 first, T2 stretch",
        }

    if trade_style == "LEVEL_SCALP":
        return {
            "realistic_today": "T1",
            "t1": t1,
            "t2": t2,
            "t3": t3,
            "reason": "Active range — take T1 at Gann resistance",
        }

    return {"realistic_today": "T1", "t1": t1, "t2": t2, "t3": t3, "reason": "Default T1"}


def build_trade_map(
    *,
    day_context: Dict[str, Any],
    premium_map: Dict[str, Any],
    side: str,
    index_levels: Optional[Dict[str, Any]] = None,
    confluence: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Full intelligence map for advisor UI."""
    targets_info = realistic_targets(
        str(day_context.get("day_type") or ""),
        str(day_context.get("trade_style") or ""),
        premium_map,
    )
    center = _num(premium_map.get("center"))
    return {
        "day_type": day_context.get("day_type"),
        "range_mode": day_context.get("range_mode"),
        "premium_activity": day_context.get("premium_activity"),
        "trade_style": day_context.get("trade_style"),
        "side": side,
        "entry_zone": {
            "price": round(center, 2),
            "label": "Gann center",
            "tolerance": premium_map.get("center_tolerance"),
        },
        "support": premium_map.get("support") or [],
        "resistance": premium_map.get("resistance") or [],
        "targets": targets_info,
        "premium_gann": {
            "center": premium_map.get("center"),
            "stop": premium_map.get("stop"),
            "ltp": premium_map.get("ltp"),
            "at_center": premium_map.get("at_center"),
            "levels": premium_map.get("targets"),
        },
        "premium_cpr": premium_map.get("cpr"),
        "index_levels": index_levels or {},
        "invalidation": {
            "premium_below": premium_map.get("stop"),
            "index_above": (index_levels or {}).get("ema12"),
            "label": "Gann stop / index EMA12 reclaim",
        },
        "confluence": confluence or {"score": 0, "checks": []},
    }
