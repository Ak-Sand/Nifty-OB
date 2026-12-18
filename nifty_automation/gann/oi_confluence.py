"""
Gann OI Confluence Scorer
==========================
Reads option chain data (already fetched by the main app) and scores
each Gann level based on OI buildup at the nearest strike.

INPUT:
    gann_levels — List[GannLevel] from calculator.py
    oc_data     — Raw dict from dhan_client.get_option_chain()["data"]["oc"]
    spot        — Current spot price
    strike_round — 100 for all indices (confirmed)

OUTPUT:
    Dict[float, OIScore] — keyed by Gann level price
"""

from dataclasses import dataclass
from typing import Dict, List, Any


STRIKE_ROUND = 100  # all indices


@dataclass
class OIScore:
    gann_price: float       # original Gann level
    nearest_strike: float   # closest option strike
    ce_oi: float
    pe_oi: float
    ce_oi_change: float     # OI change (buildup)
    pe_oi_change: float
    dominant: str           # "CE" | "PE" | "neutral"
    ratio: float            # max(ce/pe, pe/ce) — how lopsided
    score: int              # 0-40 final confluence score


def score_levels(gann_levels, oc_data: Dict[str, Any], spot: float) -> Dict[float, OIScore]:
    """
    For each Gann level, find the nearest strike in the option chain and
    compute OI confluence score.

    Args:
        gann_levels: List[GannLevel] from calculator.get_levels()
        oc_data:     dict from dhan_client result["data"]["oc"]
        spot:        Current spot price

    Returns:
        Dict mapping gann_level.price → OIScore
    """
    if not oc_data or not gann_levels:
        return {}

    # Pre-parse OC data once
    parsed: Dict[float, dict] = {}
    for s_str, s_data in oc_data.items():
        try:
            parsed[float(s_str)] = s_data
        except (ValueError, TypeError):
            continue

    result: Dict[float, OIScore] = {}

    for level in gann_levels:
        nearest_strike = round(level.price / STRIKE_ROUND) * STRIKE_ROUND
        s_data = parsed.get(float(nearest_strike), {})
        ce = s_data.get("ce", {}) or {}
        pe = s_data.get("pe", {}) or {}

        ce_oi = float(ce.get("oi", 0))
        pe_oi = float(pe.get("oi", 0))
        ce_change = float(ce.get("oi", 0)) - float(ce.get("previous_oi", 0) or 0)
        pe_change = float(pe.get("oi", 0)) - float(pe.get("previous_oi", 0) or 0)

        total = ce_oi + pe_oi
        if total > 0:
            ratio = round(max(ce_oi, pe_oi) / max(min(ce_oi, pe_oi), 1), 2)
        else:
            ratio = 1.0

        dominant = "neutral"
        if ce_oi > pe_oi * 1.2:
            dominant = "CE"  # sellers capping upside at this level
        elif pe_oi > ce_oi * 1.2:
            dominant = "PE"  # put writers defending this level as support

        # Score 0-40: OI ratio (0-20) + buildup direction (0-20)
        ratio_score = min(20, int((ratio - 1) * 5))

        # Buildup score: fresh OI being added at this level
        if dominant == "CE":
            buildup_score = min(20, int(max(ce_change, 0) / max(ce_oi, 1) * 100))
        elif dominant == "PE":
            buildup_score = min(20, int(max(pe_change, 0) / max(pe_oi, 1) * 100))
        else:
            buildup_score = 0

        result[level.price] = OIScore(
            gann_price=level.price,
            nearest_strike=nearest_strike,
            ce_oi=ce_oi,
            pe_oi=pe_oi,
            ce_oi_change=ce_change,
            pe_oi_change=pe_change,
            dominant=dominant,
            ratio=ratio,
            score=ratio_score + buildup_score,
        )

    return result


def dominant_side_at_price(price: float, oc_scores: Dict[float, OIScore]) -> str:
    """Return 'CE' | 'PE' | 'neutral' for the nearest scored Gann level to price."""
    if not oc_scores:
        return "neutral"
    nearest = min(oc_scores.keys(), key=lambda p: abs(p - price))
    return oc_scores[nearest].dominant
