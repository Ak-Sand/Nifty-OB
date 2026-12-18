"""TradingEntity: dual-mode zero-hallucination analyst (investigative Q&A + state-machine Sentinel/Origination)."""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Literal, Optional

from akash_llm.coding_agent import AgentActionPlan
from akash_llm.entities.base import BaseEntity, EntityContext, EntityResult

TradingState = Literal["NO_LIVE_POSITIONS", "LIVE_POSITIONS_DETECTED", "MISMATCH_OR_ORPHAN"]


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


def _wants_order_action(prompt: str) -> bool:
    """Return True only when user asks to place, cancel, close, flatten, or propose an order action."""
    q = (prompt or "").lower()
    return bool(
        re.search(
            r"\b(cancel|close|flatten|exit|place|execute|rebalance|propose|submit|kill|hedge|repair|book profit)\b",
            q,
        )
    )


def _is_structured_verdict_mode(prompt: str, state: TradingState) -> bool:
    """Use strict [FACTS_EXTRACTED]+[VERDICT] form ONLY for automated Sentinel / origination / verdict audits."""
    q = (prompt or "").lower()
    if "[event-driven" in q or "[automated" in q or "strict [facts_extracted]" in q:
        return True
    if any(
        k in q
        for k in (
            "hourly sentinel",
            "run sentinel",
            "audit spread",
            "recommend a trade",
            "recommend spread",
            "should we place",
            "should we enter",
            "trade verdict",
        )
    ):
        return True
    return False


def _required_tools_for_prompt(prompt: str, state: TradingState) -> List[str]:
    """Select mandatory live evidence tools based on question intent (Tool-Before-Thought)."""
    q = (prompt or "").lower()
    req: List[str] = []

    needs_exchange = state in ("LIVE_POSITIONS_DETECTED", "MISMATCH_OR_ORPHAN") or bool(
        re.search(
            r"\b(delta|exchange|connect\w*|conect\w*|monitor\w*|live|position\w*|leg\w*|open order\w*|"
            r"held|fill\w*|unfilled|health|mismatch|orphan|broken|sentinel|status|balance|wallet|"
            r"pnl|upnl|mtm|sync|reconcil\w*)\b",
            q,
        )
    )
    needs_db = bool(
        re.search(
            r"(\$|\b(dollar\w*|pnl|equity|cfo|closed|trades|trade history|live desk|realized|"
            r"win rate|profit factor|why\b.*\bshow\w*)\b|\d+\.\d+)",
            q,
        )
    )
    needs_logs = bool(
        re.search(
            r"\b(monitor\w*|connect\w*|conect\w*|heartbeat|logs?|error\w*|fail\w*|crash\w*)\b",
            q,
        )
    )

    # For pure "check factory log" style queries without exchange words, don't inject extra tools first
    is_pure_log_query = ("log" in q) and not bool(
        re.search(r"\b(delta|exchange|connect\w*|position\w*|pnl|upnl|equity|wallet|balance)\b", q)
    )
    if is_pure_log_query:
        return []

    if needs_exchange or needs_db:
        req.append("verify_live_exchange_positions")
    if needs_db:
        req.append("query_trade_db")
    if needs_logs and "tail_service_logs" not in req:
        req.append("tail_service_logs")
    return req


def determine_trading_state(live_state: Dict[str, Any]) -> TradingState:
    """Classify current desk state strictly from live exchange reconciliation and position status."""
    recon = live_state.get("exchange_reconciliation") or {}
    if isinstance(recon, dict) and recon.get("checked"):
        if (
            not recon.get("in_sync", True)
            or recon.get("missing_legs")
            or recon.get("orphan_positions")
            or recon.get("resting_open_orders")
        ):
            return "MISMATCH_OR_ORPHAN"
        if len(recon.get("held_positions") or []) > 0 or live_state.get("position_status") == "OPEN":
            return "LIVE_POSITIONS_DETECTED"
        return "NO_LIVE_POSITIONS"
    if live_state.get("position_status") == "OPEN":
        return "LIVE_POSITIONS_DETECTED"
    return "NO_LIVE_POSITIONS"


def build_quant_brief(raw_context: Dict[str, Any], live_state: Dict[str, Any]) -> Dict[str, Any]:
    """Assemble deterministic < 450-token QUANT_BRIEF JSON offloading all math from the 14B LLM."""
    ctx = raw_context or {}
    qb = dict(ctx.get("quant_brief")) if isinstance(ctx.get("quant_brief"), dict) else {}
    struct = ctx.get("last_structure") or {}
    strat = ctx.get("last_strategist") or {}
    evals = ctx.get("last_evaluations") or []
    bt = ctx.get("regime_backtest") or qb.get("regime_backtest") or {}

    compact_evals = []
    for ev in evals[:3]:
        if isinstance(ev, dict):
            compact_evals.append(
                {
                    "strategy": ev.get("strategy"),
                    "pop": ev.get("win_probability"),
                    "ev": ev.get("expected_value"),
                    "score": ev.get("score"),
                    "guardrail": ev.get("guardrail_passed"),
                    "reject": ev.get("reject_reasons"),
                }
            )

    brief = {
        "symbol": qb.get("symbol") or "BTC",
        "spot": struct.get("spot") or qb.get("spot"),
        "htf_bias": struct.get("htf_bias") or strat.get("bias_accepted"),
        "location": struct.get("location"),
        "market_condition": strat.get("market_condition"),
        "atm_iv": struct.get("atm_iv") or qb.get("atm_iv"),
        "realized_vol_14": struct.get("realized_vol_14") or qb.get("realized_vol_14"),
        "iv_minus_rv": qb.get("iv_minus_rv") or struct.get("iv_minus_rv"),
        "iv_percentile": qb.get("iv_percentile") or struct.get("iv_percentile"),
        "expected_move_1sd_usd": qb.get("expected_move_1sd_usd") or struct.get("expected_move_1sd_usd") or struct.get("expected_move"),
        "skew_25d_rr": qb.get("skew_25d_rr") or struct.get("skew_25d_rr"),
        "max_pain": qb.get("max_pain") or struct.get("max_pain"),
        "call_oi_wall": qb.get("call_oi_wall") or struct.get("call_oi_wall") or struct.get("call_wall"),
        "put_oi_wall": qb.get("put_oi_wall") or struct.get("put_oi_wall") or struct.get("put_wall"),
        "in_blackout": live_state.get("in_blackout", False),
        "blackout_reason": live_state.get("blackout_reason", ""),
        "gate_failures": struct.get("gate_failures") or [],
        "candidates": compact_evals,
        "regime_backtest": bt,
    }
    return {k: v for k, v in brief.items() if v is not None and v != [] and v != {}}


class TradingEntity(BaseEntity):
    """Dual-mode options specialist: crisp investigative Q&A OR state-machine Sentinel/Origination."""

    domain: str = "TRADING"
    prompt_filename: str = "trading_system.txt"
    react_tool_names: tuple[str, ...] = (
        "verify_live_exchange_positions",
        "tail_service_logs",
        "query_trade_db",
        "propose_order_action",
    )

    def build_state_system_prompt(
        self,
        ectx: EntityContext,
        state: TradingState,
        *,
        structured_verdict: bool = False,
    ) -> str:
        """Keep conversational chat prompts concise (< 600 tokens) vs structured Sentinel state prompts."""
        base_grounding = self._read_prompt("base_grounding.txt")
        mem = self.load_domain_memory(ectx)

        if not structured_verdict:
            qa_prompt = self._read_prompt("trading_qa_system.txt")
            sections = [s for s in (base_grounding, qa_prompt) if s]
            if state == "MISMATCH_OR_ORPHAN":
                sections.append(self._read_prompt("trading_incident_recovery.txt"))
            if mem:
                sections.append(f"Persistent User Memory (TRADING Scope):\n{mem}")
            return "\n\n".join(sections)

        core_trading = self._read_prompt("trading_system.txt")
        if state == "NO_LIVE_POSITIONS":
            state_prompts = [
                self._read_prompt("trading_originate_strategist.txt"),
                self._read_prompt("trading_originate_gatekeeper.txt"),
            ]
        elif state == "LIVE_POSITIONS_DETECTED":
            state_prompts = [self._read_prompt("trading_hourly_sentinel.txt")]
        else:
            state_prompts = [self._read_prompt("trading_incident_recovery.txt")]

        sections = [s for s in (base_grounding, core_trading, *state_prompts) if s]
        if mem:
            sections.append(f"Persistent User Memory (TRADING Scope):\n{mem}")
        return "\n\n".join(sections)

    def tool_schemas(
        self,
        ectx: EntityContext,
        *,
        trading_state: TradingState = "NO_LIVE_POSITIONS",
        structured_verdict: bool = False,
    ) -> Optional[List[Dict[str, Any]]]:
        """Expose read-only diagnostics always; attach propose_order_action on actions, incidents, or sentinel."""
        if not getattr(ectx.config, "enable_tool_calling", True):
            return None
        names: tuple[str, ...] = (
            "verify_live_exchange_positions",
            "tail_service_logs",
            "query_trade_db",
        )
        if _wants_order_action(ectx.user_prompt) or trading_state == "MISMATCH_OR_ORPHAN" or structured_verdict:
            names = names + ("propose_order_action",)
        schemas = ectx.registry.ollama_schemas_for(self.domain, include_names=names)
        return schemas or None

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
        recon = live_state.get("exchange_reconciliation") or {}
        guard = live_state.get("active_guardrails") or {}
        now_ist = live_state.get("now_ist", "")
        held = len(recon.get("held_positions") or []) if recon.get("checked") else (len((sp or {}).get("legs") or []) if sp else 0)
        open_ords = len(recon.get("resting_open_orders") or [])

        if recon and recon.get("checked") and not recon.get("in_sync"):
            expected_legs = len((sp or {}).get("legs") or [])
            if held == 0 and sp:
                verdict = (
                    "Decision: REPAIR_ORPHAN — LIVE DELTA EXCHANGE HAS 0 OPEN POSITIONS. "
                    "Local DB has a stale un-synced record—ignoring DB P&L. Sync DB from exchange reality."
                )
            elif expected_legs > held > 0:
                verdict = (
                    f"Decision: REPAIR_ORPHAN — BROKEN_STRUCTURE / NAKED_EXPOSURE: expected {expected_legs} legs but "
                    f"Delta holds {held} leg(s). Refusing theoretical spread P&L; flatten/repair orphan exposure immediately."
                )
            else:
                verdict = f"Decision: REPAIR_ORPHAN — {recon.get('mismatch_summary')}"
            return (
                "### Broker Mismatch Detected\n"
                f"- **Time:** `{now_ist}` | **Exchange Held Legs:** `{held}` | **Open Orders:** `{open_ords}`\n"
                f"- **True Delta uPnL:** `${float(recon.get('exchange_upnl') or 0.0):+.4f}`\n"
                f"- **Action:** {verdict}"
            )

        if sp:
            return (
                f"### Live Open Position (`{sp.get('spread_id')}`)\n"
                f"- **Status:** **OPEN** (`{sp.get('strategy')}`, expiry `{sp.get('expiry')}`, {sp.get('dte', 'NA')} DTE)\n"
                f"- **Credit:** `${sp.get('net_credit')}` | **uPnL:** `${float(sp.get('live_upnl') or 0.0):+.4f}` "
                f"(`{float(sp.get('credit_captured_pct') or 0):.1%}` captured)\n"
                f"- **Next Trigger:** `{guard.get('next_trigger_ist')}`"
            )

        return (
            "### Desk & Exchange Status\n"
            f"- **Position:** **{pos}** (`0` live Delta legs, `{open_ords}` open orders, synchronized)\n"
            f"- **Equity:** `${guard.get('equity')}` | **Realized CFO Net PnL:** `${guard.get('cfo_net_pnl')}` across `{guard.get('cfo_total_trades')}` trade(s)\n"
            f"- **Mode:** `{guard.get('mode')}` | **Next Trigger:** `{guard.get('next_trigger_ist')}`"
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

        tstate = determine_trading_state(live_state)
        structured_mode = _is_structured_verdict_mode(ectx.user_prompt, tstate)
        profile = ectx.config.profile_for(self.domain)
        sys_prompt = self.build_state_system_prompt(ectx, tstate, structured_verdict=structured_mode)
        quant_brief = build_quant_brief(ectx.raw_context, live_state)

        extra: List[str] = [f"TRADING_STATE: {tstate}"]
        if quant_brief and (structured_mode or any(k in ectx.user_prompt.lower() for k in ("iv", "skew", "max pain", "pop", "backtest", "strategy", "candidate", "scan"))):
            extra.append("QUANT_BRIEF (PRE-COMPUTED PYTHON MATH — DO NOT RECOMPUTE):\n" + json.dumps(quant_brief, default=str, ensure_ascii=False))
        if ectx.domain_reference and structured_mode:
            extra.append(f"Trading Rules Reference:\n{ectx.domain_reference}")
        user_msg = self.format_user_prompt(ectx, live_state, extra_sections=extra)

        meta_sink: Dict[str, Any] = {"trading_state": tstate, "structured_verdict": structured_mode}
        schemas = self.tool_schemas(ectx, trading_state=tstate, structured_verdict=structured_mode)
        executor = self.make_tool_executor(ectx, meta_sink)
        req_tools = _required_tools_for_prompt(ectx.user_prompt, tstate) if (schemas and executor is not None) else []

        ask_kwargs: Dict[str, Any] = {
            "role": "trading_sentinel" if structured_mode else "trading_chat",
            "model_override": self.resolve_chat_model(ectx),
            "history": ectx.history,
            "temperature": profile.temperature,
            "num_ctx": profile.num_ctx,
            "num_predict": profile.num_predict,
            "repeat_penalty": profile.repeat_penalty,
            "max_history": profile.history_window,
        }
        if schemas and executor is not None:
            ask_kwargs["tools"] = schemas
            ask_kwargs["tool_executor"] = executor
            ask_kwargs["max_steps"] = int(getattr(ectx.config, "max_tool_steps", 6) or 6)
            if req_tools:
                ask_kwargs["required_tools"] = tuple(req_tools)

        reply = await ectx.client.ask_text(sys_prompt, user_msg, **ask_kwargs)
        if reply:
            self.record_sft(ectx, sys_prompt, reply)
            return EntityResult(
                domain=self.domain,
                plan=AgentActionPlan(reply=reply, mode="answer"),
                llm_used=True,
                live_state=live_state,
                metadata=meta_sink,
            )
        return EntityResult(
            domain=self.domain,
            plan=AgentActionPlan(reply=self.offline_fallback(ectx, live_state), mode="answer"),
            llm_used=False,
            live_state=live_state,
            metadata=meta_sink,
        )
