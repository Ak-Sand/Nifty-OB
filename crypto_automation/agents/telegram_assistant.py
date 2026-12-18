"""Telegram desk assistant unified onto Akash OS (multi-turn ReAct tools, shared memory & reconciliation)."""

from __future__ import annotations

import html
from typing import Any, Dict, List, Literal, Optional, Tuple

from loguru import logger
from pydantic import BaseModel

from agents.dashboard_agent import run_dashboard_agent
from config.settings import Settings


class AssistantReply(BaseModel):
    reply: str
    action: Literal["none", "scan_now", "status", "cfo", "pause", "resume", "flatten"] = "none"
    proposed_actions: List[Dict[str, Any]] = []


def rules_assistant_reply(user_text: str, context: Dict[str, Any]) -> AssistantReply:
    """Deterministic fallback when Ollama is offline."""
    q = user_text.strip().lower()
    open_sp = context.get("open_spread")
    recon = context.get("exchange_reconciliation") or {}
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

    if recon and recon.get("checked") and not recon.get("in_sync"):
        return AssistantReply(
            reply=f"⚠️ Broker Mismatch: {recon.get('mismatch_summary')}",
            action="none",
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
    history: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[AssistantReply, bool]:
    """Route Telegram free-text questions through unified Akash OS brain."""
    if not settings.ollama_host:
        return rules_assistant_reply(user_text, context), False

    # Preserve immediate deterministic intent shortcuts cleanly while keeping full Akash OS Q&A
    q_low = user_text.strip().lower()
    if any(k in q_low for k in ("scan", "check market", "analyze market", "trade now", "find trade")):
        return rules_assistant_reply(user_text, context), False

    try:
        plan, llm_used, meta = await run_dashboard_agent(user_text, context, settings, history=history)
        if plan.mode == "desk_command" and plan.desk_command in ("scan_now", "status", "cfo", "pause", "resume", "flatten"):
            return AssistantReply(reply=html.escape(plan.reply), action=plan.desk_command), llm_used  # type: ignore[arg-type]

        if llm_used and plan.reply.strip():
            safe_txt = html.escape(plan.reply.strip())
            proposed = meta.get("proposed_actions") or []
            if proposed:
                summary = "; ".join(
                    f"{p.get('action_type') or p.get('proposed_action')} ({p.get('action_id') or p.get('order_id') or p.get('symbol') or ''})"
                    for p in proposed
                )
                safe_txt += f"\n\nPending Confirmation (5m TTL): {html.escape(summary)}"
            return AssistantReply(reply=safe_txt, action="none", proposed_actions=proposed), True
    except Exception as exc:
        logger.warning("Akash OS Telegram delegation failed: {!r}", exc)

    return rules_assistant_reply(user_text, context), False
