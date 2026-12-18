"""Post-trade ExecutionAuditor cross-verifying Delta Exchange legs with LLM + deterministic clamp."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger

from akash_llm.client import OllamaClient
from akash_llm.config import LLMConfig
from config.settings import Settings
from schemas.contracts import ActiveSpread, ExecutionAuditResult

PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "execution_audit.txt"


def _deterministic_audit(spread: ActiveSpread, live_positions: List[dict], open_orders: List[dict]) -> ExecutionAuditResult:
    """Deterministic court-admissible exchange leg audit used as clamp and offline fallback."""
    expected_legs = len(spread.legs)
    pos_by_sym = {
        str(p.get("product_symbol") or ""): int(float(p.get("size") or 0))
        for p in (live_positions or [])
        if abs(int(float(p.get("size") or 0))) > 0
    }
    matched = 0
    missing: List[str] = []
    for leg in spread.legs:
        exp_sz = -abs(int(leg.size)) if leg.side == "sell" else abs(int(leg.size))
        act_sz = pos_by_sym.get(leg.symbol, 0)
        if act_sz == exp_sz:
            matched += 1
        else:
            missing.append(f"{leg.symbol}(exp={exp_sz},act={act_sz})")

    expected_syms = {l.symbol for l in spread.legs}
    relevant_open = [o for o in (open_orders or []) if str(o.get("product_symbol") or "") in expected_syms]
    if matched == expected_legs and expected_legs > 0 and not relevant_open:
        return ExecutionAuditResult(
            verified=True,
            expected_legs=expected_legs,
            actual_live_legs=len(pos_by_sym),
            risk_status="HEDGED",
            audit_summary=f"[VERIFIED HEDGED] All {expected_legs}/{expected_legs} legs confirmed live on Delta Exchange.",
        )
    if len(pos_by_sym) == 0 and not relevant_open:
        return ExecutionAuditResult(
            verified=False,
            expected_legs=expected_legs,
            actual_live_legs=0,
            risk_status="EMPTY",
            audit_summary="[CRITICAL: ORPHAN LEG DETECTED / EMPTY] Delta Exchange holds 0 matching legs while DB expects open spread.",
        )
    return ExecutionAuditResult(
        verified=False,
        expected_legs=expected_legs,
        actual_live_legs=len(pos_by_sym),
        risk_status="NAKED_ALERT",
        audit_summary=(
            f"[CRITICAL: ORPHAN LEG DETECTED] Matched {matched}/{expected_legs} legs; "
            f"gaps={missing}; open_orders={len(relevant_open)}."
        ),
    )


async def audit_spread_execution(
    spread: ActiveSpread | Dict[str, Any],
    client: Any,
    settings: Settings,
    *,
    llm_client: Optional[OllamaClient] = None,
) -> Dict[str, Any]:
    """Query live Delta /v2/positions/margined & /v2/orders, run LLM auditor (temp=0.0), and clamp truth."""
    sp = ActiveSpread.model_validate(spread) if isinstance(spread, dict) else spread
    if settings.dry_run or not hasattr(client, "get_positions"):
        res = ExecutionAuditResult(
            verified=True,
            expected_legs=len(sp.legs),
            actual_live_legs=len(sp.legs),
            risk_status="HEDGED",
            audit_summary="[VERIFIED HEDGED] DRY_RUN simulation.",
        )
        return {**res.model_dump(), "badge": "[VERIFIED HEDGED]", "llm_used": False}

    try:
        positions = await client.get_positions()
        orders = await client.get_open_orders() if hasattr(client, "get_open_orders") else []
    except Exception as exc:
        logger.warning("ExecutionAuditor exchange fetch failed for {}: {}", sp.id, exc)
        return {
            "verified": False,
            "expected_legs": len(sp.legs),
            "actual_live_legs": 0,
            "risk_status": "NAKED_ALERT",
            "audit_summary": f"[CRITICAL: ORPHAN LEG DETECTED] Audit exchange fetch failed: {exc}",
            "badge": "[CRITICAL: ORPHAN LEG DETECTED]",
            "llm_used": False,
        }

    det = _deterministic_audit(sp, positions, orders)
    llm_used = False
    audit = det

    if llm_client is None and settings.ollama_host:
        cfg = LLMConfig(
            ollama_host=settings.ollama_host,
            ollama_model=settings.ollama_model,
            ollama_chat_model=settings.ollama_chat_model,
        )
        llm_client = OllamaClient(cfg)

    if llm_client is not None and settings.ollama_host:
        sys_p = PROMPT_PATH.read_text(encoding="utf-8") if PROMPT_PATH.exists() else "Return ExecutionAuditResult JSON."
        user_p = json.dumps(
            {
                "spread_id": sp.id,
                "strategy": sp.strategy.value,
                "intended_legs": [
                    {"symbol": l.symbol, "side": l.side, "size": l.size, "strike": l.strike}
                    for l in sp.legs
                ],
                "live_exchange_positions": [
                    {
                        "symbol": p.get("product_symbol"),
                        "size": p.get("size"),
                        "unrealized_pnl": p.get("unrealized_pnl"),
                    }
                    for p in (positions or [])
                    if abs(int(float(p.get("size") or 0))) > 0
                ],
                "live_open_orders": [
                    {
                        "id": o.get("id"),
                        "symbol": o.get("product_symbol"),
                        "side": o.get("side"),
                        "unfilled_size": o.get("unfilled_size") or o.get("size"),
                        "state": o.get("state"),
                    }
                    for o in (orders or [])
                ],
            },
            default=str,
        )
        llm_out = await llm_client.ask_json(
            sys_p,
            user_p,
            ExecutionAuditResult,
            role="execution_auditor",
            temperature=0.0,
        )
        if llm_out is not None:
            llm_used = True
            # Deterministic hard safety clamp: LLM cannot claim HEDGED when exchange facts disagree
            if llm_out.risk_status != det.risk_status or llm_out.verified != det.verified:
                audit = det
            else:
                audit = llm_out

    badge = "[VERIFIED HEDGED]" if audit.risk_status == "HEDGED" else "[CRITICAL: ORPHAN LEG DETECTED]"
    return {
        **audit.model_dump(),
        "badge": badge,
        "llm_used": llm_used,
    }
