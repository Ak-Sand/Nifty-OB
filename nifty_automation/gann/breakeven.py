"""
Gann ATM Breakeven Calculator
==============================
Computes ATM straddle breakeven levels from first 5-min candle option premiums.

FORMULA (confirmed by user):
    avg_premium     = (ATM_CE_close + ATM_PE_close) / 2
    upper_breakeven = seed_price + avg_premium
    lower_breakeven = seed_price - avg_premium

    straddle_cost   = ATM_CE_close + ATM_PE_close
    avg_premium is used as a reference for option premium chart baseline.

USAGE:
    Called once at 9:20 IST each day after first 5-min candle closes.
    Results stored in _GANN_BREAKEVEN global in app.py.
"""

from dataclasses import dataclass
from typing import Optional


STRIKE_ROUND = 100  # all indices (confirmed)


@dataclass
class BreakevenData:
    symbol: str
    atm_strike: float
    ce_ltp: float           # ATM CE close at 9:20
    pe_ltp: float           # ATM PE close at 9:20
    avg_premium: float      # (CE + PE) / 2 — user-defined breakeven ref
    straddle_cost: float    # CE + PE — total premium paid/received
    upper_breakeven: float  # first 5m index close + avg premium
    lower_breakeven: float  # first 5m index close - avg premium
    date: str               # "YYYY-MM-DD"
    captured_at: str        # "HH:MM" IST


def compute(
    symbol: str,
    seed_price: float,
    ce_ltp: float,
    pe_ltp: float,
    date: str,
    captured_at: str,
) -> BreakevenData:
    """
    Compute ATM breakeven data.

    Args:
        symbol:      "NIFTY" | "SENSEX" | "BANKNIFTY"
        seed_price:  Index first 5m candle close price
        ce_ltp:      ATM CE first 5m candle close price
        pe_ltp:      ATM PE first 5m candle close price
        date:        "YYYY-MM-DD"
        captured_at: "HH:MM"

    Returns:
        BreakevenData
    """
    atm = round(seed_price / STRIKE_ROUND) * STRIKE_ROUND
    straddle_cost = ce_ltp + pe_ltp
    avg_premium = straddle_cost / 2.0

    return BreakevenData(
        symbol=symbol,
        atm_strike=atm,
        ce_ltp=round(ce_ltp, 2),
        pe_ltp=round(pe_ltp, 2),
        avg_premium=round(avg_premium, 2),
        straddle_cost=round(straddle_cost, 2),
        upper_breakeven=round(seed_price + avg_premium, 2),
        lower_breakeven=round(seed_price - avg_premium, 2),
        date=date,
        captured_at=captured_at,
    )


def option_entry_zone(be: BreakevenData, direction: str):
    """
    Given breakeven data and direction, return option chart levels.

    Args:
        be:        BreakevenData
        direction: "BUY" (bullish) | "SELL" (bearish)

    Returns:
        dict with entry_ref, target_ref, sl_ref for the option premium chart
    """
    if direction == "BUY":
        # Long CE: entry near ce_ltp, SL below avg_premium, target based on movement
        return {
            "side": "CE",
            "entry_ref": be.ce_ltp,
            "sl_ref": round(be.ce_ltp * 0.5, 2),      # 50% of entry premium
            "target_ref": round(be.ce_ltp * 1.5, 2),  # 1.5× entry premium (R:R ~1:1)
            "breakeven_line": be.avg_premium,
        }
    else:
        # Long PE: entry near pe_ltp
        return {
            "side": "PE",
            "entry_ref": be.pe_ltp,
            "sl_ref": round(be.pe_ltp * 0.5, 2),
            "target_ref": round(be.pe_ltp * 1.5, 2),
            "breakeven_line": be.avg_premium,
        }
