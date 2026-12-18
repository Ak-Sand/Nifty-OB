"""Structure + news department — initial Ollama market condition & candidate strategy proposal."""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from loguru import logger

from agents.ollama_client import ask_json
from config.settings import Settings
from schemas.contracts import StrategyName, StrategistSignal, StructureBrief, TradePermission

PROMPT = Path(__file__).resolve().parents[1] / "prompts" / "strategist_system.txt"


def _default_candidates(brief: StructureBrief) -> tuple[str, List[StrategyName], float]:
    if "blackout_window" in " ".join(brief.gate_failures) or brief.htf_bias == "shock":
        return "SHOCK_BLACKOUT", [], 0.20

    vol_rich = "vol_not_rich" not in brief.gate_failures
    if brief.trade_permission == TradePermission.SELL_PUT_SPREAD:
        return "HIGH_IV_BULLISH", [StrategyName.BULL_PUT_SPREAD, StrategyName.IRON_CONDOR], 0.80
    if brief.trade_permission == TradePermission.SELL_CALL_SPREAD:
        return "HIGH_IV_BEARISH", [StrategyName.BEAR_CALL_SPREAD, StrategyName.IRON_CONDOR], 0.80
    if brief.trade_permission == TradePermission.IRON_CONDOR:
        return (
            "RANGE_BOUND_HIGH_IV",
            [StrategyName.IRON_CONDOR, StrategyName.BEAR_CALL_SPREAD, StrategyName.BULL_PUT_SPREAD],
            0.78,
        )

    if vol_rich and brief.adx_14 < 22 and brief.location == "value":
        return "RANGE_BOUND_HIGH_IV", [StrategyName.IRON_CONDOR], 0.65
    if vol_rich and brief.ema_20 > brief.ema_50 and brief.location in ("discount", "value"):
        return "EMA_BULL_TREND", [StrategyName.BULL_PUT_SPREAD], 0.62
    if vol_rich and brief.ema_20 < brief.ema_50 and brief.location in ("premium", "value"):
        return "EMA_BEAR_TREND", [StrategyName.BEAR_CALL_SPREAD], 0.62
    if not vol_rich:
        return "LOW_IV_CHOP", [], 0.35
    return "CONFLICT_NEUTRAL", [], 0.40


def rules_structure_signal(brief: StructureBrief) -> StrategistSignal:
    blackout = any("blackout" in g for g in brief.gate_failures)
    event = "blackout" if (brief.htf_bias == "shock" or blackout) else "clear"
    backdrop = "neutral"
    if brief.htf_bias == "bull":
        backdrop = "risk_on"
    elif brief.htf_bias == "bear":
        backdrop = "risk_off"

    condition, candidates, conf = _default_candidates(brief)
    return StrategistSignal(
        market_condition=condition,
        bias_accepted=brief.htf_bias if brief.htf_bias != "shock" else "shock",  # type: ignore[arg-type]
        backdrop=backdrop,  # type: ignore[arg-type]
        event_risk=event,  # type: ignore[arg-type]
        candidate_strategies=candidates,
        confidence=conf,
        drivers=brief.notes[:3],
        invalidation=f"4h CHoCH against {brief.htf_bias} or spot through equilibrium {brief.equilibrium:.0f}",
        narrative=(
            f"Condition={condition} Bias={brief.htf_bias} loc={brief.location} "
            f"perm={brief.trade_permission.value} spot={brief.spot:.0f} gates={brief.gate_failures}"
        ),
    )


async def structure_signal(
    brief: StructureBrief,
    settings: Settings,
    *,
    session_label: str = "",
    lessons: Optional[List[dict]] = None,
    regime_backtest: Optional[dict] = None,
) -> tuple[StrategistSignal, dict]:
    """Send initial market-state prompt to Ollama and return clamped StrategistSignal + provenance."""
    system = PROMPT.read_text() if PROMPT.exists() else "Return StrategistSignal JSON."
    lesson_block = ""
    if lessons:
        lines = [
            f"- Repeat: {l.get('what_to_repeat', '')} | Avoid: {l.get('what_to_avoid', '')}"
            for l in lessons[:3]
        ]
        lesson_block = "\nRecent Trade Lessons:\n" + "\n".join(lines)

    bt_block = f"\n90-Day Regime Backtest Stats:\n{regime_backtest}" if regime_backtest else ""
    session_block = f"\nSession Trigger: {session_label}" if session_label else ""
    user = (
        f"QUANT_BRIEF (StructureBrief JSON):{session_block}\n"
        + brief.model_dump_json()
        + bt_block
        + lesson_block
        + "\nRespond with the StrategistSignal JSON only."
    )
    llm = await ask_json(settings, system, user, StrategistSignal)
    if llm is not None:
        # Hard clamps: LLM cannot override blackout/shock, upgrade conflict, or exceed tactical bounds
        blackout = any("blackout" in g for g in brief.gate_failures)
        if brief.htf_bias == "conflict" and llm.bias_accepted in ("bull", "bear"):
            logger.warning("LLM tried to set bias {}; clamping to conflict", llm.bias_accepted)
            llm.bias_accepted = "conflict"
        if brief.htf_bias == "shock" or blackout:
            llm.bias_accepted = "shock" if brief.htf_bias == "shock" else llm.bias_accepted
            llm.event_risk = "blackout"
            llm.candidate_strategies = []
            llm.market_condition = llm.market_condition or "SHOCK_BLACKOUT"
        if not llm.market_condition:
            llm.market_condition = _default_candidates(brief)[0]

        llm.risk_scale = 0.5 if float(getattr(llm, "risk_scale", 1.0) or 1.0) < 0.75 else 1.0
        if llm.target_delta is not None:
            llm.target_delta = round(max(0.16, min(0.25, float(llm.target_delta))), 3)
        if llm.wing_width_usd is not None:
            llm.wing_width_usd = 3000.0 if float(llm.wing_width_usd) >= 2500.0 else 2000.0

        return llm, {
            "llm_used": True,
            "llm_model": settings.ollama_model,
            "llm_role": "strategist_decision",
            "source": "ollama",
            "session_label": session_label,
        }

    logger.warning("Strategist LLM unavailable — using rules fallback")
    return rules_structure_signal(brief), {
        "llm_used": False,
        "llm_model": settings.ollama_model,
        "llm_role": "none",
        "source": "rules_fallback",
        "session_label": session_label,
    }
