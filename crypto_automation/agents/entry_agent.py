"""Entry department — confirms finalized high-probability strategy via LLM or rules."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional, Tuple

from loguru import logger
from pydantic import BaseModel, Field

from agents.ollama_client import ask_json
from config.settings import Settings
from schemas.contracts import (
    StrategyEvaluation,
    StrategistSignal,
    StructureBrief,
    TradePermission,
)

PROMPT = Path(__file__).resolve().parents[1] / "prompts" / "entry_system.txt"


class EntryLLMOut(BaseModel):
    enter: bool
    strategy: Literal["BULL_PUT_SPREAD", "BEAR_CALL_SPREAD", "IRON_CONDOR", "NONE"] = "NONE"
    thesis: str = ""
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)


def rules_decide_entry(
    brief: StructureBrief,
    signal: StrategistSignal,
    selected: Optional[StrategyEvaluation] = None,
) -> Tuple[bool, str]:
    if signal.event_risk == "blackout":
        return False, "event_blackout"
    if selected is not None:
        if not selected.guardrail_passed:
            return False, f"guardrail_failed:{selected.reject_reasons}"
        thesis = (
            f"{selected.strategy.value} | PoP={selected.win_probability:.1%} "
            f"EV={selected.expected_value:.2f} | {brief.location} | "
            f"IV={brief.atm_iv} RVol={brief.realized_vol_14} | {signal.narrative}"
        )
        return True, thesis
    if brief.trade_permission == TradePermission.STAND_ASIDE:
        return False, "permission_stand_aside"
    if signal.bias_accepted == "conflict":
        if "dry_run_force" not in " ".join(brief.gate_failures):
            return False, "bias_conflict"
    thesis = (
        f"{brief.trade_permission.value} | {brief.location} | "
        f"IV={brief.atm_iv} RVol={brief.realized_vol_14} | {signal.narrative}"
    )
    return True, thesis


def decide_entry(brief: StructureBrief, signal: StrategistSignal) -> Tuple[bool, str]:
    """Sync rules path kept for tests."""
    return rules_decide_entry(brief, signal)


def _strategy_allowed(strategy: str, brief: StructureBrief, signal: StrategistSignal, selected: Optional[StrategyEvaluation]) -> bool:
    if selected is not None:
        return strategy == selected.strategy.value
    if any(s.value == strategy for s in signal.candidate_strategies):
        return True
    mapping = {
        TradePermission.SELL_PUT_SPREAD: "BULL_PUT_SPREAD",
        TradePermission.SELL_CALL_SPREAD: "BEAR_CALL_SPREAD",
        TradePermission.IRON_CONDOR: "IRON_CONDOR",
    }
    return mapping.get(brief.trade_permission) == strategy


async def entry_decision(
    brief: StructureBrief,
    signal: StrategistSignal,
    settings: Settings,
    selected: Optional[StrategyEvaluation] = None,
) -> tuple[bool, str, dict]:
    system = PROMPT.read_text() if PROMPT.exists() else "Return entry JSON."
    eval_block = ""
    if selected is not None:
        eval_block = (
            "\n\nFinalized Strategy Evaluation (Probability & Guardrails):\n"
            + selected.model_dump_json(exclude={"plan"})
        )
    user = (
        "StructureBrief:\n"
        + brief.model_dump_json()
        + "\n\nStrategistSignal:\n"
        + signal.model_dump_json()
        + eval_block
        + "\nRespond with entry JSON only."
    )
    llm = await ask_json(settings, system, user, EntryLLMOut)
    if llm is not None:
        enter = bool(llm.enter)
        thesis = llm.thesis or "llm_entry"
        if signal.event_risk == "blackout":
            enter = False
            thesis = f"python_veto_over_llm:blackout | {thesis}"
        elif selected is not None and not selected.guardrail_passed:
            enter = False
            thesis = f"python_veto_over_llm:guardrails:{selected.reject_reasons} | {thesis}"
        elif selected is None and brief.trade_permission == TradePermission.STAND_ASIDE and not signal.candidate_strategies:
            enter = False
            thesis = f"python_veto_over_llm:stand_aside | {thesis}"
        elif enter and not _strategy_allowed(llm.strategy, brief, signal, selected):
            enter = False
            thesis = f"llm_strategy_mismatch:{llm.strategy}"
        return enter, thesis, {
            "llm_used": True,
            "llm_model": settings.ollama_model,
            "llm_role": "entry_decision",
            "source": "ollama",
            "llm_raw": llm.model_dump(),
        }

    logger.warning("Entry LLM unavailable — using rules fallback")
    enter, thesis = rules_decide_entry(brief, signal, selected=selected)
    return enter, thesis, {
        "llm_used": False,
        "llm_model": settings.ollama_model,
        "llm_role": "none",
        "source": "rules_fallback",
    }
