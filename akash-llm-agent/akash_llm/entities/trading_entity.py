"""TradingEntity: quantitative options desk analyst grounded by compact ATM Desk LIVE_STATE."""

from __future__ import annotations

from typing import Any, Dict, List

from akash_llm.coding_agent import AgentActionPlan
from akash_llm.entities.base import BaseEntity, EntityContext, EntityResult


def _detect_desk_command(prompt: str) -> str:
    """Identify immediate desk operational commands without hallucination."""
    q = prompt.lower().strip()
    if any(k in q for k in ("scan now", "scan the live", "check market now", "run market check", "analyze market", "scan btc")):
        return "scan_now"
    if any(k in q for k in ("flatten", "close spread now", "close position now", "exit spread")):
        return "flatten"
    if "pause entries" in q or q == "pause":
        return "pause"
    if "resume entries" in q or q == "resume":
        return "resume"
    return ""


class TradingEntity(BaseEntity):
    """Specialist entity for Project ATM BTCUSD/Nifty options, guardrails, and live MTM state."""

    domain: str = "TRADING"
    prompt_filename: str = "trading_system.txt"

    async def build_live_state(self, ectx: EntityContext) -> Dict[str, Any]:
        if ectx.raw_context:
            return ectx.registry.invoke(
                self.domain,
                "build_compact_live_state",
                ectx.raw_context,
                include_raw=ectx.include_raw_logs,
            )
        if ectx.config.atm_desk_url:
            return await ectx.registry.invoke(
                self.domain,
                "fetch_atm_desk_state",
                ectx.config.atm_desk_url,
                include_raw=ectx.include_raw_logs,
            )
        return ectx.registry.invoke(
            self.domain,
            "build_compact_live_state",
            None,
            include_raw=ectx.include_raw_logs,
        )

    def offline_fallback(self, ectx: EntityContext, live_state: Dict[str, Any]) -> str:
        pos = live_state.get("position_status", "FLAT")
        sp = live_state.get("open_spread_summary")
        blackout = live_state.get("in_blackout", False)
        guard = live_state.get("active_guardrails") or {}
        if sp:
            return (
                f"### Direct Answer / Live Status\n"
                f"- Position is **OPEN**: `{sp.get('spread_id')}` (`{sp.get('strategy')}`), expiry `{sp.get('expiry')}` ({sp.get('dte')} DTE).\n"
                f"- Credit `${sp.get('net_credit')}` | Max Loss `${sp.get('max_loss')}` | Live uPnL `${sp.get('live_upnl')}` | Captured `{float(sp.get('credit_captured_pct') or 0):.1%}`.\n"
                f"- Blackout active: `{blackout}` | Next Trigger: `{guard.get('next_trigger_ist')}`"
            )
        return (
            f"### Direct Answer / Live Status\n"
            f"- Position Status: **{pos}** | Mode: `{guard.get('mode')}` | Equity: `${guard.get('equity')}`\n"
            f"- Blackout Active: `{blackout}` ({live_state.get('blackout_reason') or 'none'})\n"
            f"- Next IST Trigger: `{guard.get('next_trigger_ist')}`"
        )

    async def run(self, ectx: EntityContext) -> EntityResult:
        desk_cmd = _detect_desk_command(ectx.user_prompt)
        live_state = await self.build_live_state(ectx)
        if desk_cmd:
            return EntityResult(
                domain=self.domain,
                plan=AgentActionPlan(
                    reply=f"Executing desk command `{desk_cmd}` against current LIVE_STATE (status: {live_state.get('position_status')}).",
                    mode="desk_command",
                    desk_command=desk_cmd,
                ),
                llm_used=False,
                live_state=live_state,
            )

        profile = ectx.config.profile_for(self.domain)
        sys_prompt = self.build_system_prompt(ectx)
        extra: List[str] = []
        if ectx.domain_reference:
            extra.append(f"Trading Rules Reference:\n{ectx.domain_reference}")
        user_msg = self.format_user_prompt(ectx, live_state, extra_sections=extra)

        reply = await ectx.client.ask_text(
            sys_prompt,
            user_msg,
            role="trading_chat",
            model_override=self.resolve_chat_model(ectx),
            history=ectx.history,
            temperature=profile.temperature,
            num_ctx=profile.num_ctx,
            num_predict=profile.num_predict,
            repeat_penalty=profile.repeat_penalty,
            max_history=profile.history_window,
        )
        if reply:
            self.record_sft(ectx, sys_prompt, reply)
            return EntityResult(
                domain=self.domain,
                plan=AgentActionPlan(reply=reply, mode="answer"),
                llm_used=True,
                live_state=live_state,
            )
        return EntityResult(
            domain=self.domain,
            plan=AgentActionPlan(reply=self.offline_fallback(ectx, live_state), mode="answer"),
            llm_used=False,
            live_state=live_state,
        )
