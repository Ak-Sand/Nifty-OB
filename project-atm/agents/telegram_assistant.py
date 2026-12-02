"""Conversational Ollama assistant for Telegram desk Q&A and safe intent routing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Literal, Tuple

from loguru import logger
from pydantic import BaseModel

from agents.ollama_client import ask_json, ask_text
from config.settings import Settings

PROMPT = Path(__file__).resolve().parents[1] / "prompts" / "assistant_system.txt"


class AssistantReply(BaseModel):
    reply: str
    action: Literal["none", "scan_now", "status", "cfo", "pause", "resume", "flatten"] = "none"


def rules_assistant_reply(user_text: str, context: Dict[str, Any]) -> AssistantReply:
    """Deterministic fallback when Ollama is offline."""
    q = user_text.strip().lower()
    open_sp = context.get("open_spread")
    last_strat = context.get("last_strategist") or {}
    last_evals = context.get("last_evaluations") or []
    cfo = context.get("cfo") or {}

    if any(k in q for k in ("scan", "check market", "analyze", "trade now", "find trade")):
        return AssistantReply(reply="Running a live BTC market scan and PoP strategy evaluation now...", action="scan_now")
    if any(k in q for k in ("close", "exit", "flatten")) and any(k in q for k in ("trade", "position", "spread", "now")):
        return AssistantReply(reply="Opening close confirmation for the active spread.", action="flatten")
    if "pause" in q:
        return AssistantReply(reply="Pausing new entries.", action="pause")
    if "resume" in q:
        return AssistantReply(reply="Resuming new entries.", action="resume")
    if any(k in q for k in ("cfo", "performance", "growth", "win rate")):
        return AssistantReply(
            reply=(
                f"Trades: {cfo.get('total_trades', 0)} | Win rate: {float(cfo.get('win_rate', 0)):.1%} | "
                f"Net PnL: ${float(cfo.get('net_pnl', 0)):+.4f} | Equity: ${float(context.get('equity', 0)):.2f}"
            ),
            action="cfo",
        )

    if open_sp:
        return AssistantReply(
            reply=(
                f"Open {open_sp.get('strategy')} ({open_sp.get('expiry')}) | "
                f"PnL: ${float(open_sp.get('pnl', 0)):+.4f} ({float(open_sp.get('credit_captured_pct', 0)):.1%} captured). "
                f"Next trigger after close: {context.get('next_trigger_ist')}."
            ),
            action="none",
        )

    cond = last_strat.get("market_condition") or "No scan yet"
    narr = last_strat.get("narrative") or "Tap 'Scan Market Now' to run an immediate Ollama market briefing."
    eval_txt = ""
    if last_evals:
        top = last_evals[0]
        eval_txt = f" Top candidate: {top.get('strategy')} (PoP {float(top.get('win_probability', 0)):.1%})."
    return AssistantReply(
        reply=f"Currently FLAT. Last Market Condition: {cond}.{eval_txt} {narr}",
        action="none",
    )


async def answer_user_message(
    user_text: str,
    context: Dict[str, Any],
    settings: Settings,
) -> Tuple[AssistantReply, bool]:
    """Ask Ollama with live desk context; return (AssistantReply, llm_used)."""
    system = PROMPT.read_text() if PROMPT.exists() else "Return AssistantReply JSON."
    user = (
        "Live Desk Context JSON:\n"
        + json.dumps(context, default=str)
        + f"\n\nUser Telegram Message:\n{user_text}\n\nRespond with AssistantReply JSON only."
    )
    llm = await ask_json(settings, system, user, AssistantReply)
    if llm is not None and llm.reply.strip():
        return llm, True

    txt = await ask_text(
        settings,
        "You are Project ATM's BTC options desk assistant on Telegram. Answer concisely using the Live Desk Context.",
        user,
        role="telegram_chat_fallback",
    )
    if txt:
        return AssistantReply(reply=txt, action="none"), True

    logger.debug("Assistant LLM unavailable — using deterministic desk reply")
    return rules_assistant_reply(user_text, context), False
