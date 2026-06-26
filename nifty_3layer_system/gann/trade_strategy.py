"""Pure helpers for the Telegram-only Gann trade alerts."""

from __future__ import annotations

import math
from typing import Any, Dict, List


INDEX_GANN_TOL_PCT = 0.001
PREMIUM_CENTER_TOL_PCT = 0.025
PREMIUM_CENTER_TOL_ABS = 3.0
PREMIUM_360_TOL_PCT = 0.03
PREMIUM_360_TOL_ABS = 3.0
WRITER_RATIO_MIN = 1.25
WRITER_POSITIVE_STRIKES_MIN = 2
ORDER_BLOCK_MAX_PROXIMITY_PCT = 0.005
ORDER_BLOCK_NEAR_PROXIMITY_PCT = 0.003
STRIKE_ROUND = 100


def premium_center(seed_price: float) -> float:
    if seed_price <= 0:
        return 0.0
    center_root = math.floor(math.sqrt(seed_price)) - 1
    if center_root <= 0:
        return 0.0
    return round(float(center_root * center_root), 2)


def classify_setup_stage(checks: Dict[str, bool], own_side: str, writer_side: str, opposite_side: str) -> Dict[str, str]:
    if checks.get("ready"):
        return {
            "headline": f"{own_side} buy ready",
            "detail": f"All five checks are aligned. Entry is the {own_side} premium center.",
            "tone": "ready",
        }
    if not checks.get("index_trigger"):
        return {
            "headline": f"Watching {own_side} rebound zone",
            "detail": f"Waiting for spot to reach the index {'support' if own_side == 'CE' else 'resistance'} trigger.",
            "tone": "watch",
        }
    if not checks.get("writer_dominance"):
        return {
            "headline": f"Index trigger touched, waiting for {writer_side} writers",
            "detail": f"Spot is at the trigger, but {writer_side} writer dominance is not confirmed yet.",
            "tone": "watch",
        }
    if not checks.get("premium_center"):
        return {
            "headline": f"{writer_side} writers aligned, waiting for {own_side} center",
            "detail": f"{own_side} premium has not yet accepted near its center entry.",
            "tone": "watch",
        }
    if not checks.get("opposite_resistance"):
        return {
            "headline": f"{own_side} center aligned, waiting for opposite premium stretch",
            "detail": f"{opposite_side} premium is not near its first three 360-degree resistance targets yet.",
            "tone": "watch",
        }
    return {
        "headline": f"Final filter pending for {own_side}",
        "detail": "Order block alignment is still missing at the trigger zone.",
        "tone": "watch",
    }


def premium_targets(center_price: float, count: int = 3) -> List[float]:
    if center_price <= 0 or count < 1:
        return []
    root = math.sqrt(center_price)
    return [round(float((root + step) ** 2), 2) for step in range(1, count + 1)]


def premium_stop(center_price: float) -> float:
    if center_price <= 0:
        return 0.0
    root = math.sqrt(center_price)
    return round(float(max(root - 2.0, 0.0) ** 2), 2)


def _float(value: Any) -> float:
    try:
        return float(value)
    except Exception:
        return 0.0


def _parse_option_chain(oc_data: Dict[str, Any]) -> Dict[float, Dict[str, Any]]:
    parsed: Dict[float, Dict[str, Any]] = {}
    for strike_key, strike_data in (oc_data or {}).items():
        try:
            parsed[float(strike_key)] = strike_data or {}
        except Exception:
            continue
    return parsed


def _writer_dominance(oc_data: Dict[str, Any], anchor_price: float, dominant_side: str) -> Dict[str, Any]:
    parsed = _parse_option_chain(oc_data)
    if not parsed:
        return {"valid": False, "dominant_side": dominant_side, "ratio": 0.0}

    nearest_strike = round(anchor_price / STRIKE_ROUND) * STRIKE_ROUND
    cluster = []
    for strike in [nearest_strike - STRIKE_ROUND, nearest_strike, nearest_strike + STRIKE_ROUND]:
        strike_data = parsed.get(float(strike))
        if not strike_data:
            continue
        ce = strike_data.get("ce") or strike_data.get("CE") or {}
        pe = strike_data.get("pe") or strike_data.get("PE") or {}
        cluster.append(
            {
                "strike": float(strike),
                "ce_oi": _float(ce.get("oi")),
                "pe_oi": _float(pe.get("oi")),
                "ce_change": _float(ce.get("oi")) - _float(ce.get("previous_oi")),
                "pe_change": _float(pe.get("oi")) - _float(pe.get("previous_oi")),
            }
        )

    if len(cluster) < 2:
        return {
            "valid": False,
            "dominant_side": dominant_side,
            "ratio": 0.0,
            "cluster_strikes": [row["strike"] for row in cluster],
            "cluster_size": len(cluster),
        }

    dominant_key = "pe" if dominant_side == "PE" else "ce"
    opposite_key = "ce" if dominant_side == "PE" else "pe"
    dominant_oi = sum(row[f"{dominant_key}_oi"] for row in cluster)
    opposite_oi = sum(row[f"{opposite_key}_oi"] for row in cluster)
    dominant_change = sum(row[f"{dominant_key}_change"] for row in cluster)
    positive_strikes = sum(1 for row in cluster if row[f"{dominant_key}_change"] > 0)
    required_positive = min(WRITER_POSITIVE_STRIKES_MIN, len(cluster))
    ratio = round(dominant_oi / max(opposite_oi, 1.0), 2) if dominant_oi > 0 else 0.0
    valid = (
        dominant_oi >= opposite_oi * WRITER_RATIO_MIN
        and dominant_change > 0
        and positive_strikes >= required_positive
    )

    return {
        "valid": valid,
        "dominant_side": dominant_side,
        "ratio": ratio,
        "dominant_oi": round(dominant_oi, 2),
        "opposite_oi": round(opposite_oi, 2),
        "dominant_change": round(dominant_change, 2),
        "positive_strikes": positive_strikes,
        "cluster_size": len(cluster),
        "cluster_strikes": [row["strike"] for row in cluster],
        "anchor_strike": float(nearest_strike),
    }


def _find_index_trigger(spot: float, index_levels: List[Any], direction: str) -> Dict[str, Any] | None:
    candidates = [
        level
        for level in index_levels
        if getattr(level, "direction", "") == direction and getattr(level, "strength", "") == "cardinal"
    ]
    if not candidates:
        return None

    nearest = min(candidates, key=lambda level: abs(_float(getattr(level, "price", 0.0)) - spot))
    distance_pct = abs(_float(getattr(nearest, "price", 0.0)) - spot) / max(abs(spot), 1.0)
    if distance_pct > INDEX_GANN_TOL_PCT:
        return None

    label = "Support" if direction == "support" else "Resistance"
    return {
        "label": label,
        "price": round(_float(getattr(nearest, "price", 0.0)), 2),
        "angle": int(getattr(nearest, "angle", 0) or 0),
        "strength": str(getattr(nearest, "strength", "")),
        "distance_pct": round(distance_pct * 100.0, 3),
    }


def _match_order_block(order_blocks: List[Any], expected_type: str, trigger_price: float) -> Dict[str, Any] | None:
    best = None
    for ob in order_blocks or []:
        if getattr(ob, "ob_type", "") != expected_type:
            continue
        midpoint = (_float(getattr(ob, "zone_high", 0.0)) + _float(getattr(ob, "zone_low", 0.0))) / 2.0
        if midpoint <= 0:
            continue
        proximity_pct = abs(midpoint - trigger_price) / max(abs(trigger_price), 1.0)
        if proximity_pct > ORDER_BLOCK_MAX_PROXIMITY_PCT:
            continue
        candidate = {
            "label": "Bullish OB" if expected_type == "bullish" else "Bearish OB",
            "midpoint": round(midpoint, 2),
            "zone_low": round(_float(getattr(ob, "zone_low", 0.0)), 2),
            "zone_high": round(_float(getattr(ob, "zone_high", 0.0)), 2),
            "proximity_pct": round(proximity_pct * 100.0, 3),
            "quality": "near" if proximity_pct <= ORDER_BLOCK_NEAR_PROXIMITY_PCT else "aligned",
        }
        if best is None or candidate["proximity_pct"] < best["proximity_pct"]:
            best = candidate
    return best


def _premium_history_values(premium_history: List[Dict[str, Any]], side: str) -> List[float]:
    key = "ce" if side == "CE" else "pe"
    values = []
    for row in premium_history or []:
        value = _float(row.get(key))
        if value > 0:
            values.append(value)
    return values


def _near_premium_center(side: str, seed_price: float, current_ltp: float, premium_history: List[Dict[str, Any]]) -> Dict[str, Any]:
    center = premium_center(seed_price)
    if center <= 0:
        return {"valid": False, "side": side, "center": 0.0}

    tolerance = max(PREMIUM_CENTER_TOL_ABS, center * PREMIUM_CENTER_TOL_PCT)
    history_values = _premium_history_values(premium_history, side)[-5:]
    distance = current_ltp - center
    near_center = abs(distance) <= tolerance
    touched_recently = any(abs(value - center) <= tolerance for value in history_values) if history_values else near_center
    acceptance = current_ltp >= center or (len(history_values) >= 2 and history_values[-1] >= history_values[-2])
    valid = near_center and touched_recently and acceptance

    return {
        "valid": valid,
        "side": side,
        "seed": round(seed_price, 2),
        "center": center,
        "current_ltp": round(current_ltp, 2),
        "distance": round(distance, 2),
        "distance_pct": round(abs(distance) / max(center, 1.0) * 100.0, 3),
        "tolerance": round(tolerance, 2),
    }


def _opposite_premium_resistance(side: str, seed_price: float, current_ltp: float) -> Dict[str, Any]:
    center = premium_center(seed_price)
    if center <= 0:
        return {"valid": False, "side": side, "center": 0.0, "targets": []}

    targets = premium_targets(center, 3)
    if not targets:
        return {"valid": False, "side": side, "center": center, "targets": []}

    target_index, target_value = min(enumerate(targets, start=1), key=lambda item: abs(current_ltp - item[1]))
    tolerance = max(PREMIUM_360_TOL_ABS, target_value * PREMIUM_360_TOL_PCT)
    distance = current_ltp - target_value
    valid = abs(distance) <= tolerance and current_ltp <= target_value + tolerance

    return {
        "valid": valid,
        "side": side,
        "center": center,
        "current_ltp": round(current_ltp, 2),
        "target_label": f"T{target_index}",
        "target_value": round(target_value, 2),
        "targets": targets,
        "distance": round(distance, 2),
        "distance_pct": round(abs(distance) / max(target_value, 1.0) * 100.0, 3),
        "tolerance": round(tolerance, 2),
    }


def _build_trade_plan(side: str, seed_price: float, current_ltp: float) -> Dict[str, Any]:
    center = premium_center(seed_price)
    targets = premium_targets(center, 3)
    return {
        "side": side,
        "seed": round(seed_price, 2),
        "entry": center,
        "current_ltp": round(current_ltp, 2),
        "sl": premium_stop(center),
        "targets": targets,
    }


def _evaluate_side(
    symbol: str,
    spot: float,
    index_levels: List[Any],
    oc_data: Dict[str, Any],
    order_blocks: List[Any],
    premium_history: List[Dict[str, Any]],
    own_side: str,
    own_seed: float,
    own_ltp: float,
    opposite_seed: float,
    opposite_ltp: float,
) -> Dict[str, Any] | None:
    if own_seed <= 0 or opposite_seed <= 0 or own_ltp <= 0 or opposite_ltp <= 0:
        return None

    trigger_direction = "support" if own_side == "CE" else "resistance"
    writer_side = "PE" if own_side == "CE" else "CE"
    opposite_side = "PE" if own_side == "CE" else "CE"
    expected_ob = "bullish" if own_side == "CE" else "bearish"

    index_trigger = _find_index_trigger(spot, index_levels, trigger_direction)
    if not index_trigger:
        return None

    writer_dominance = _writer_dominance(oc_data, index_trigger["price"], writer_side)
    if not writer_dominance.get("valid"):
        return None

    premium_center_check = _near_premium_center(own_side, own_seed, own_ltp, premium_history)
    if not premium_center_check.get("valid"):
        return None

    opposite_resistance = _opposite_premium_resistance(opposite_side, opposite_seed, opposite_ltp)
    if not opposite_resistance.get("valid"):
        return None

    order_block_match = _match_order_block(order_blocks, expected_ob, index_trigger["price"])
    if not order_block_match:
        return None

    trade_plan = _build_trade_plan(own_side, own_seed, own_ltp)
    reasons = [
        f"Spot is within {index_trigger['distance_pct']:.3f}% of index {index_trigger['label'].lower()}",
        f"{writer_side} writers dominate the 3-strike cluster at {writer_dominance['ratio']:.2f}x",
        f"{own_side} premium is near its Gann center support",
        f"Opposite {opposite_side} premium is stretched at {opposite_resistance['target_label']} 360°",
        f"{order_block_match['label']} is aligned with the index trigger",
    ]

    alert_key = (
        f"{symbol}|{own_side}|{index_trigger['price']:.2f}|{trade_plan['entry']:.2f}|"
        f"{opposite_resistance['target_label']}|{opposite_resistance['target_value']:.2f}"
    )

    return {
        "symbol": symbol,
        "status": f"{own_side} BUY READY",
        "confidence": "TOP CONFIDENT",
        "spot": round(spot, 2),
        "option_side": own_side,
        "opposite_side": opposite_side,
        "index_trigger": index_trigger,
        "writer_dominance": writer_dominance,
        "premium_center": premium_center_check,
        "opposite_resistance": opposite_resistance,
        "order_block": order_block_match,
        "trade_plan": trade_plan,
        "reasons": reasons,
        "alert_key": alert_key,
    }


def inspect_trade_setup(
    symbol: str,
    spot: float,
    index_levels: List[Any],
    oc_data: Dict[str, Any],
    order_blocks: List[Any],
    premium_history: List[Dict[str, Any]],
    own_side: str,
    own_seed: float,
    own_ltp: float,
    opposite_seed: float,
    opposite_ltp: float,
) -> Dict[str, Any]:
    writer_side = "PE" if own_side == "CE" else "CE"
    opposite_side = "PE" if own_side == "CE" else "CE"
    trigger_direction = "support" if own_side == "CE" else "resistance"
    expected_ob = "bullish" if own_side == "CE" else "bearish"

    if own_seed <= 0 or opposite_seed <= 0:
        checks = {
            "index_trigger": False,
            "writer_dominance": False,
            "premium_center": False,
            "opposite_resistance": False,
            "order_block": False,
            "ready": False,
        }
        stage = classify_setup_stage(checks, own_side, writer_side, opposite_side)
        return {
            "symbol": symbol,
            "side": own_side,
            "status": "SEED PENDING",
            "headline": stage["headline"],
            "detail": "Waiting for current-session premium seeds before evaluating setup progress.",
            "tone": "pending",
            "checks": checks,
            "score": 0,
            "trigger": None,
            "writer_dominance": {"valid": False, "dominant_side": writer_side, "ratio": 0.0},
            "premium_center": {"valid": False, "side": own_side, "center": 0.0, "current_ltp": round(own_ltp, 2)},
            "opposite_resistance": {"valid": False, "side": opposite_side, "center": 0.0, "current_ltp": round(opposite_ltp, 2)},
            "order_block": None,
            "trade_plan": _build_trade_plan(own_side, own_seed, own_ltp),
            "reasons": ["Premium first-5m seed not available yet for this symbol."],
        }

    index_trigger = _find_index_trigger(spot, index_levels, trigger_direction)
    writer_dominance = _writer_dominance(oc_data, index_trigger["price"] if index_trigger else spot, writer_side)
    premium_center_check = _near_premium_center(own_side, own_seed, own_ltp, premium_history)
    opposite_resistance = _opposite_premium_resistance(opposite_side, opposite_seed, opposite_ltp)
    order_block_match = _match_order_block(order_blocks, expected_ob, index_trigger["price"] if index_trigger else spot)
    trade_plan = _build_trade_plan(own_side, own_seed, own_ltp)

    checks = {
        "index_trigger": bool(index_trigger),
        "writer_dominance": bool(writer_dominance.get("valid")),
        "premium_center": bool(premium_center_check.get("valid")),
        "opposite_resistance": bool(opposite_resistance.get("valid")),
        "order_block": bool(order_block_match),
    }
    checks["ready"] = all(checks.values())
    stage = classify_setup_stage(checks, own_side, writer_side, opposite_side)

    reasons = []
    if checks["index_trigger"] and index_trigger:
        reasons.append(f"Spot is within {index_trigger['distance_pct']:.3f}% of index {index_trigger['label'].lower()}.")
    else:
        reasons.append(f"Spot is not yet inside the {trigger_direction} trigger tolerance.")
    if checks["writer_dominance"]:
        reasons.append(f"{writer_side} writers dominate the 3-strike cluster at {writer_dominance['ratio']:.2f}x.")
    else:
        reasons.append(f"{writer_side} writer dominance is not confirmed yet.")
    if checks["premium_center"]:
        reasons.append(f"{own_side} premium is holding near its center entry.")
    else:
        reasons.append(f"{own_side} premium is not near its center entry yet.")
    if checks["opposite_resistance"]:
        reasons.append(f"Opposite {opposite_side} premium is stretched near {opposite_resistance['target_label']}.")
    else:
        reasons.append(f"Opposite {opposite_side} premium is not at a 360-degree stretch yet.")
    if checks["order_block"] and order_block_match:
        reasons.append(f"{order_block_match['label']} is aligned with the trigger zone.")
    else:
        reasons.append("Matching order block alignment is still missing.")

    return {
        "symbol": symbol,
        "side": own_side,
        "status": "READY" if checks["ready"] else "NO TRADE",
        "headline": stage["headline"],
        "detail": stage["detail"],
        "tone": stage["tone"],
        "score": sum(1 for key, value in checks.items() if key != "ready" and value),
        "checks": checks,
        "trigger": index_trigger,
        "writer_dominance": writer_dominance,
        "premium_center": premium_center_check,
        "opposite_resistance": opposite_resistance,
        "order_block": order_block_match,
        "trade_plan": trade_plan,
        "reasons": reasons,
    }


def inspect_trade_setups(
    symbol: str,
    spot: float,
    index_levels: List[Any],
    oc_data: Dict[str, Any],
    order_blocks: List[Any],
    ce_seed: float,
    pe_seed: float,
    ce_ltp: float,
    pe_ltp: float,
    premium_history: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    return [
        inspect_trade_setup(
            symbol=symbol,
            spot=spot,
            index_levels=index_levels,
            oc_data=oc_data,
            order_blocks=order_blocks,
            premium_history=premium_history,
            own_side="CE",
            own_seed=ce_seed,
            own_ltp=ce_ltp,
            opposite_seed=pe_seed,
            opposite_ltp=pe_ltp,
        ),
        inspect_trade_setup(
            symbol=symbol,
            spot=spot,
            index_levels=index_levels,
            oc_data=oc_data,
            order_blocks=order_blocks,
            premium_history=premium_history,
            own_side="PE",
            own_seed=pe_seed,
            own_ltp=pe_ltp,
            opposite_seed=ce_seed,
            opposite_ltp=ce_ltp,
        ),
    ]


def evaluate_trade_candidates(
    symbol: str,
    spot: float,
    index_levels: List[Any],
    oc_data: Dict[str, Any],
    order_blocks: List[Any],
    ce_seed: float,
    pe_seed: float,
    ce_ltp: float,
    pe_ltp: float,
    premium_history: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    candidates = []
    ce_setup = _evaluate_side(
        symbol=symbol,
        spot=spot,
        index_levels=index_levels,
        oc_data=oc_data,
        order_blocks=order_blocks,
        premium_history=premium_history,
        own_side="CE",
        own_seed=ce_seed,
        own_ltp=ce_ltp,
        opposite_seed=pe_seed,
        opposite_ltp=pe_ltp,
    )
    if ce_setup:
        candidates.append(ce_setup)

    pe_setup = _evaluate_side(
        symbol=symbol,
        spot=spot,
        index_levels=index_levels,
        oc_data=oc_data,
        order_blocks=order_blocks,
        premium_history=premium_history,
        own_side="PE",
        own_seed=pe_seed,
        own_ltp=pe_ltp,
        opposite_seed=ce_seed,
        opposite_ltp=ce_ltp,
    )
    if pe_setup:
        candidates.append(pe_setup)

    return candidates