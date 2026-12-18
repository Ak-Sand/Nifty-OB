"""Live management — hold / tighten / exit_early across verticals and Iron Condors."""

from __future__ import annotations

from typing import Literal, Tuple

from schemas.contracts import ActiveSpread, StrategyName, StructureBrief


def review_open(
    spread: ActiveSpread,
    brief: StructureBrief,
) -> Tuple[Literal["hold", "tighten", "exit_early"], str]:
    # Thesis break: 4h conflict against open side
    if spread.strategy == StrategyName.BULL_PUT_SPREAD and brief.htf_bias == "bear":
        return "exit_early", "htf_flipped_bear"
    if spread.strategy == StrategyName.BEAR_CALL_SPREAD and brief.htf_bias == "bull":
        return "exit_early", "htf_flipped_bull"
    if brief.htf_bias == "shock":
        return "exit_early", "shock_regime"

    if brief.spot > 0:
        short_puts = [l for l in spread.legs if l.side == "sell" and l.option_type == "put"]
        short_calls = [l for l in spread.legs if l.side == "sell" and l.option_type == "call"]
        if short_puts and brief.spot < short_puts[0].strike:
            return "exit_early", "spot_through_short_put"
        if short_calls and brief.spot > short_calls[0].strike:
            return "exit_early", "spot_through_short_call"

    if spread.credit_captured_pct >= 0.35:
        return "tighten", "partial_profit_tighten_stop"

    return "hold", "thesis_intact"
