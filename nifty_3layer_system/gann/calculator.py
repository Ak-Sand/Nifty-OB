"""
Gann Square of 9 Calculator
============================
Pure math module — zero external dependencies, zero DB/API calls.
All functions are stateless and accept/return plain Python types.

FORMULA:
    root  = sqrt(price)
    ring  = floor(root)

    For each angle A (degrees):
        resistance_level = (ring + A/360) ^ 2   # above seed
        support_level    = (ring - A/360) ^ 2   # below seed

ANGLES:
    Cardinal  (strongest): 90°, 180°, 270°, 360°
    Diagonal (secondary) : 45°, 135°, 225°, 315°

STRIKE ROUNDING (confirmed):
    NIFTY=100, SENSEX=100, BANKNIFTY=100
"""

import math
from dataclasses import dataclass
from typing import List

CARDINAL_ANGLES = {90, 180, 270, 360}
ALL_ANGLES = [45, 90, 135, 180, 225, 270, 315, 360]
STRIKE_ROUND = 100  # all three indices


@dataclass
class GannLevel:
    angle: int          # degrees: 45,90,135,180,225,270,315,360
    price: float        # calculated price level (rounded to 2dp)
    direction: str      # "resistance" | "support"
    strength: str       # "cardinal" | "diagonal"
    distance: float     # price - seed_price (positive=above, negative=below)
    distance_pct: float # distance as % of seed_price


def get_levels(seed_price: float) -> List[GannLevel]:
    """
    Compute 16 Gann levels (8 resistance, 8 support) from seed_price.

    Args:
        seed_price: First 5-min candle close price for the day.

    Returns:
        List of 16 GannLevel objects sorted by distance from seed (nearest first).
    """
    if seed_price <= 0:
        return []

    root = math.sqrt(seed_price)
    ring = math.floor(root)
    levels: List[GannLevel] = []

    for angle in ALL_ANGLES:
        # Resistance (above)
        r_root = ring + angle / 360.0
        r_price = round(r_root ** 2, 2)
        dist = round(r_price - seed_price, 2)
        levels.append(GannLevel(
            angle=angle,
            price=r_price,
            direction="resistance",
            strength="cardinal" if angle in CARDINAL_ANGLES else "diagonal",
            distance=dist,
            distance_pct=round(dist / seed_price * 100, 3),
        ))

        # Support (below)
        s_root = ring - angle / 360.0
        if s_root > 0:
            s_price = round(s_root ** 2, 2)
            dist = round(s_price - seed_price, 2)
            levels.append(GannLevel(
                angle=angle,
                price=s_price,
                direction="support",
                strength="cardinal" if angle in CARDINAL_ANGLES else "diagonal",
                distance=dist,
                distance_pct=round(dist / seed_price * 100, 3),
            ))

    # Sort: nearest to seed first
    levels.sort(key=lambda l: abs(l.distance))
    return levels


def get_ring(seed_price: float) -> int:
    """Return the Gann ring number for a price."""
    return int(math.floor(math.sqrt(seed_price)))


def nearest_level(spot: float, levels: List[GannLevel]) -> GannLevel | None:
    """Return the closest Gann level to current spot price."""
    if not levels:
        return None
    return min(levels, key=lambda l: abs(l.price - spot))


def levels_above(spot: float, levels: List[GannLevel]) -> List[GannLevel]:
    """Return resistance levels above spot, sorted nearest first."""
    return sorted(
        [l for l in levels if l.price > spot],
        key=lambda l: l.price
    )


def levels_below(spot: float, levels: List[GannLevel]) -> List[GannLevel]:
    """Return support levels below spot, sorted nearest first (highest first)."""
    return sorted(
        [l for l in levels if l.price < spot],
        key=lambda l: l.price,
        reverse=True
    )


def suggested_sl(entry: float, direction: str, levels: List[GannLevel]) -> float | None:
    """
    SL = next Gann level beyond entry in adverse direction.
    direction: "BUY" or "SELL"
    """
    if direction == "BUY":
        below = levels_below(entry, levels)
        return below[0].price if below else None
    else:
        above = levels_above(entry, levels)
        return above[0].price if above else None


def suggested_target(entry: float, direction: str, levels: List[GannLevel]) -> float | None:
    """
    Target = next Gann level in trade direction with highest strength.
    Prefers cardinal angles.
    """
    if direction == "BUY":
        candidates = levels_above(entry, levels)
    else:
        candidates = levels_below(entry, levels)

    if not candidates:
        return None
    # Prefer first cardinal level; else first level
    for l in candidates:
        if l.strength == "cardinal":
            return l.price
    return candidates[0].price


def compute_rr(entry: float, sl: float, target: float) -> float:
    """Risk:Reward ratio. Returns 0 if invalid."""
    risk = abs(entry - sl)
    reward = abs(target - entry)
    if risk == 0:
        return 0.0
    return round(reward / risk, 2)
