"""
Gann Signal Engine
==================
Combines Gann levels + Order Block bias + OI confluence to produce
high-conviction entry signals.

SCORING MODEL (100 pts total):
    Gann angle weight     (0-40):  Cardinal = 40, Diagonal = 20
    OI confluence score   (0-40):  From oi_confluence.OIScore.score (0-40)
    Order block proximity (0-20):  Fresh OB within 0.3% of Gann level = 20,
                                   within 0.5% = 10, else 0

SIGNAL THRESHOLD:
    score >= 60 → HIGH  confidence
    score >= 40 → MED   confidence
    else        → LOW   (suppressed — not emitted by default)

DIRECTION RULES:
    BUY  signal: level is support  + OI dominant = PE + OB bias = bullish
    SELL signal: level is resistance + OI dominant = CE + OB bias = bearish

    If OI and OB contradict (e.g., CE heavy but OB bullish), signal is skipped.
"""

from dataclasses import dataclass, field
from typing import List, Optional, Dict
from gann.calculator import GannLevel, levels_above, levels_below
from gann.oi_confluence import OIScore
from gann.order_block import OrderBlock


MIN_SCORE = 40   # below this, signal is skipped

ANGLE_WEIGHTS = {
    90: 40, 180: 40, 270: 40, 360: 40,   # cardinal
    45: 20, 135: 20, 225: 20, 315: 20,   # diagonal
}

OB_PROXIMITY_NEAR = 0.003   # 0.3%
OB_PROXIMITY_FAR  = 0.005   # 0.5%


@dataclass
class GannSignal:
    symbol: str
    direction: str       # "BUY" | "SELL"
    gann_level: float    # entry trigger price (Gann level)
    sl: float            # Gann level beyond entry (adverse side)
    target: float        # next cardinal Gann level in trade direction
    angle: int           # trigger level angle
    strength: str        # "cardinal" | "diagonal"
    oi_score: int        # from OIScore.score
    ob_score: int        # 0, 10, or 20
    total_score: int     # angle_weight + oi_score + ob_score (max 100)
    confidence: str      # "HIGH" | "MED" | "LOW"
    reasons: List[str]   # human-readable bullets


def generate(
    symbol: str,
    spot: float,
    gann_levels: List[GannLevel],
    oi_scores: Dict[float, OIScore],
    order_blocks: List[OrderBlock],
    sl_buffer_pts: float = 50.0,
) -> List[GannSignal]:
    """
    Generate Gann signals for the current spot context.

    Args:
        symbol:         "NIFTY" | "SENSEX" | "BANKNIFTY"
        spot:           Current index spot price
        gann_levels:    From calculator.get_levels(seed_price)
        oi_scores:      From oi_confluence.score_levels(...)
        order_blocks:   From order_block.detect(df, spot)
        sl_buffer_pts:  Extra buffer added to SL (default 50 pts)

    Returns:
        List of GannSignal sorted by total_score descending.
        Only signals with score >= MIN_SCORE are returned.
    """
    signals: List[GannSignal] = []

    for level in gann_levels:
        # Only consider levels within 1% of spot
        if abs(level.price - spot) / spot > 0.01:
            continue

        direction = "BUY" if level.direction == "support" else "SELL"

        # ── Angle weight ──
        angle_w = ANGLE_WEIGHTS.get(level.angle, 20)

        # ── OI score ──
        oi_s = oi_scores.get(level.price)
        oi_score_val = oi_s.score if oi_s else 0

        # Direction-OI consistency check
        if oi_s:
            if direction == "BUY" and oi_s.dominant == "CE":
                continue  # CE heavy = resistance, skip BUY at this level
            if direction == "SELL" and oi_s.dominant == "PE":
                continue  # PE heavy = support, skip SELL at this level

        # ── Order block score ──
        ob_score = 0
        ob_reasons: List[str] = []
        for ob in order_blocks:
            # Determine if this OB is directionally consistent
            if direction == "BUY" and ob.ob_type != "bullish":
                continue
            if direction == "SELL" and ob.ob_type != "bearish":
                continue
            # Measure proximity from level to OB zone midpoint
            ob_mid = (ob.zone_high + ob.zone_low) / 2
            prox = abs(level.price - ob_mid) / level.price
            if prox <= OB_PROXIMITY_NEAR:
                ob_score = 20
                ob_reasons.append(f"{ob.ob_type.title()} OB at {ob_mid:.0f} (<0.3%)")
                break
            elif prox <= OB_PROXIMITY_FAR:
                ob_score = max(ob_score, 10)
                ob_reasons.append(f"{ob.ob_type.title()} OB at {ob_mid:.0f} (<0.5%)")

        total = angle_w + oi_score_val + ob_score
        if total < MIN_SCORE:
            continue

        conf = "HIGH" if total >= 60 else "MED"

        # ── SL and Target ──
        if direction == "BUY":
            below = [l for l in levels_below(spot, gann_levels) if l.price < level.price]
            sl = (below[0].price - sl_buffer_pts) if below else level.price - sl_buffer_pts
            above = [l for l in levels_above(spot, gann_levels) if l.price > level.price]
            # target = first cardinal above
            target_level = next((l for l in above if l.strength == "cardinal"), above[0] if above else None)
            target = target_level.price if target_level else level.price + sl_buffer_pts * 2
        else:
            above = [l for l in levels_above(spot, gann_levels) if l.price > level.price]
            sl = (above[0].price + sl_buffer_pts) if above else level.price + sl_buffer_pts
            below = [l for l in levels_below(spot, gann_levels) if l.price < level.price]
            target_level = next((l for l in below if l.strength == "cardinal"), below[0] if below else None)
            target = target_level.price if target_level else level.price - sl_buffer_pts * 2

        # ── Reasons ──
        reasons = [
            f"Gann {level.angle}° {level.strength} level at {level.price:.0f}",
            f"OI score {oi_score_val}/40" + (f" ({oi_s.dominant} dominant)" if oi_s else ""),
            f"OB score {ob_score}/20",
        ] + ob_reasons

        signals.append(GannSignal(
            symbol=symbol,
            direction=direction,
            gann_level=level.price,
            sl=round(sl, 2),
            target=round(target, 2),
            angle=level.angle,
            strength=level.strength,
            oi_score=oi_score_val,
            ob_score=ob_score,
            total_score=total,
            confidence=conf,
            reasons=reasons,
        ))

    signals.sort(key=lambda s: s.total_score, reverse=True)
    return signals
