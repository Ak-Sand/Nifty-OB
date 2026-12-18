"""Sanitized brain-feed snapshot for external LLMs / paste into ChatGPT.

No secrets. Decision support only — never place orders from this packet.
"""

from __future__ import annotations

from typing import Any, Dict, Optional


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _key_levels(cpr_rules: Optional[Dict[str, Any]], packet: Dict[str, Any]) -> Dict[str, Any]:
    cpr = cpr_rules if isinstance(cpr_rules, dict) else {}
    structure = cpr.get("structure") if isinstance(cpr.get("structure"), dict) else {}
    levels = structure.get("key_levels") if isinstance(structure.get("key_levels"), dict) else {}
    out: Dict[str, Any] = {}
    for key in ("S1", "S2", "S3", "R1", "R2", "R3", "BC", "TC", "PIVOT", "PDL", "PDH"):
        v = levels.get(key) or cpr.get(key.lower()) or cpr.get(key)
        if v is not None and _num(v) > 0:
            out[key] = round(_num(v), 2)
    be = packet.get("breakeven") if isinstance(packet.get("breakeven"), dict) else {}
    if be.get("be_minus") or be.get("be"):
        out["BE"] = round(_num(be.get("be_minus") or be.get("be")), 2)
    return out


def build_intelligence_context(
    *,
    symbol: str,
    live_signal: Optional[Dict[str, Any]] = None,
    decision: Optional[Dict[str, Any]] = None,
    open_position: Optional[Dict[str, Any]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a paste-friendly JSON snapshot (no tokens / credentials)."""
    sym = str(symbol or "").upper()
    pkt = live_signal if isinstance(live_signal, dict) else {}
    ck = pkt.get("cockpit") if isinstance(pkt.get("cockpit"), dict) else {}
    perm = pkt.get("mtf_permission") if isinstance(pkt.get("mtf_permission"), dict) else {}
    if not perm and isinstance(pkt.get("mtf"), dict):
        nested = pkt["mtf"].get("permission")
        if isinstance(nested, dict):
            perm = nested
    micro = pkt.get("micro") if isinstance(pkt.get("micro"), dict) else {}
    decision = decision if isinstance(decision, dict) else {}
    pos = open_position if isinstance(open_position, dict) else None
    if not pos and isinstance(ck.get("position"), dict):
        pos = ck["position"]

    advice = ck.get("position_advice") if isinstance(ck.get("position_advice"), dict) else None
    if not advice and isinstance(pkt.get("position_advice"), dict):
        advice = pkt["position_advice"]
    if not advice and str(decision.get("lifecycle") or "").upper() in ("HOLD", "EXIT"):
        side = str((pos or {}).get("option_type") or (pos or {}).get("side") or "").upper()
        advice = {
            "action": str(decision.get("lifecycle")).upper(),
            "side": side,
            "label": decision.get("action_label"),
            "headline": decision.get("headline"),
        }

    best = pkt.get("best") if isinstance(pkt.get("best"), dict) else None
    candidate = ck.get("candidate") if isinstance(ck.get("candidate"), dict) else best

    open_block = None
    if pos:
        open_block = {
            "strike": pos.get("strike"),
            "side": str(pos.get("option_type") or pos.get("side") or "").upper(),
            "entry": pos.get("entry") or pos.get("entry_ltp") or pos.get("avg_price"),
            "mark": pos.get("mark") or pos.get("current_ltp"),
            "unrealized_pnl": pos.get("pnl"),
            "qty": pos.get("qty") or pos.get("lot_size"),
            "product": pos.get("product"),
            "source": pos.get("source") or pos.get("pnl_source"),
            "trading_symbol": pos.get("trading_symbol"),
        }

    return {
        "disclaimer": (
            "Decision support only. Do not place or cancel orders from this context. "
            "Verify live prices on your broker."
        ),
        "symbol": sym,
        "spot": ck.get("spot") if ck.get("spot") is not None else pkt.get("spot"),
        "clock": ck.get("clock") or pkt.get("clock"),
        "cockpit": {
            "state": ck.get("state") or pkt.get("timing"),
            "title": ck.get("title"),
            "bias": ck.get("bias"),
            "market_state": ck.get("market_state"),
            "setup_score": ck.get("setup_score") or pkt.get("setup_score"),
            "trigger": ck.get("trigger"),
            "reason": ck.get("reason"),
            "phase": ck.get("phase") or perm.get("phase"),
        },
        "open_position": open_block,
        "position_advice": advice,
        "mtf": {
            "regime": perm.get("regime"),
            "allowed_side": perm.get("allowed_side"),
            "structure_side": perm.get("structure_side"),
            "setup_valid": perm.get("setup_valid"),
            "waiting_for_micro": perm.get("waiting_for_micro"),
            "reason": perm.get("reason"),
            "setup_score": perm.get("setup_score"),
        },
        "micro": {
            "state": micro.get("state"),
            "label": micro.get("label"),
            "strength": micro.get("strength"),
        },
        "candidate": {
            "strike": (candidate or {}).get("strike"),
            "side": (candidate or {}).get("side"),
            "premium": (candidate or {}).get("premium"),
        }
        if candidate
        else None,
        "levels": _key_levels(cpr_rules or pkt.get("cpr_rules"), pkt),
        "playbook": {
            "name": (pkt.get("playbook_detail") or {}).get("playbook") or pkt.get("playbook"),
            "side": (pkt.get("playbook_detail") or {}).get("side") or pkt.get("side"),
            "enter_ok": (pkt.get("playbook_detail") or {}).get("enter_ok"),
            "arm": (pkt.get("playbook_detail") or {}).get("arm"),
        },
        "next_idea": {
            "action": decision.get("candidate_action") or decision.get("action"),
            "headline": decision.get("candidate_headline") or (
                decision.get("headline") if not advice else None
            ),
        },
    }
