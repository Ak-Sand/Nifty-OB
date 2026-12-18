"""CPR flow signal — advisory only (no automation).

At the active CPR magnet, combine:
  - Option OI action (Long/Short Buildup, Covering, Unwinding)
  - Futures stacked book + CVD-lite lean
  - VWAP side + ATR phase soft gates

Emits CE | PE | WAIT. Does not place or exit orders.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from gann.cpr_desk import classify_oi_action

_CLIMAX_AGAINST = frozenset({"CLIMAX", "EXHAUSTED", "SPENT"})


def _num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return float(default)
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _role_of(magnet: Optional[Dict[str, Any]], spot: float) -> str:
    """SUPPORT / RESIST / MID from magnet role or price vs spot."""
    if not isinstance(magnet, dict):
        return "MID"
    role = str(magnet.get("role") or "").upper()
    if role in ("SUPPORT", "RESIST", "MID"):
        return role
    px = _num(magnet.get("price"))
    sp = _num(spot)
    if px <= 0 or sp <= 0:
        return "MID"
    if abs(px - sp) / max(sp, 1.0) < 0.0004:
        return "MID"
    return "SUPPORT" if px < sp else "RESIST"


def _atr_phase_token(desk: Optional[Dict[str, Any]], cpr_rules: Optional[Dict[str, Any]]) -> str:
    desk = desk if isinstance(desk, dict) else {}
    rules = cpr_rules if isinstance(cpr_rules, dict) else {}
    atr_day = desk.get("atr_day") if isinstance(desk.get("atr_day"), dict) else {}
    daily = desk.get("daily") if isinstance(desk.get("daily"), dict) else {}
    raw = str(
        atr_day.get("phase")
        or daily.get("phase")
        or daily.get("atr_phase")
        or rules.get("atr_phase")
        or ""
    ).strip()
    return raw.split()[0].upper() if raw else ""


def _oi_bits(
    *,
    bias: Optional[Dict[str, Any]],
    desk: Optional[Dict[str, Any]],
    cpr_rules: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    bias = bias if isinstance(bias, dict) else {}
    desk = desk if isinstance(desk, dict) else {}
    rules = cpr_rules if isinstance(cpr_rules, dict) else {}
    conv = desk.get("conviction") if isinstance(desk.get("conviction"), dict) else {}
    oc = rules.get("oc_features") if isinstance(rules.get("oc_features"), dict) else {}

    ce_ch = _num(
        bias.get("ce_oi_change")
        or conv.get("ce_oi_change")
        or oc.get("oi_buildup_ce")
    )
    pe_ch = _num(
        bias.get("pe_oi_change")
        or conv.get("pe_oi_change")
        or oc.get("oi_buildup_pe")
    )
    price_change = _num(bias.get("price_change"))
    action = str(conv.get("oi_action") or "").strip()
    if not action or action == "Neutral":
        # Classic matrix: spot move × total option OI change (CE+PE)
        total_oi = ce_ch + pe_ch
        action = classify_oi_action(price_change=price_change, oi_change=total_oi)

    local = "flat"
    if pe_ch > abs(ce_ch) and pe_ch > 0:
        local = "PE_OI+"
    elif ce_ch > abs(pe_ch) and ce_ch > 0:
        local = "CE_OI+"
    elif pe_ch < 0 and abs(pe_ch) >= abs(ce_ch):
        local = "PE_OI-"
    elif ce_ch < 0 and abs(ce_ch) > abs(pe_ch):
        local = "CE_OI-"

    bullish = action in ("Long Buildup", "Short Covering")
    bearish = action in ("Short Buildup", "Long Unwinding")
    return {
        "oi_action": action or "Neutral",
        "ce_oi_change": round(ce_ch, 0),
        "pe_oi_change": round(pe_ch, 0),
        "price_change": round(price_change, 2),
        "local": local,
        "bullish": bullish,
        "bearish": bearish,
    }


def _flow_bits(
    *,
    order_flow: Optional[Dict[str, Any]],
    symbol: str = "",
    futures_security_id: str = "",
) -> Dict[str, Any]:
    oflow = order_flow if isinstance(order_flow, dict) else {}
    fut = oflow.get("futures") if isinstance(oflow.get("futures"), dict) else {}
    stacked_buy = bool(fut.get("stacked_buy") or oflow.get("stacked_buy"))
    stacked_sell = bool(fut.get("stacked_sell") or oflow.get("stacked_sell"))
    if not stacked_buy:
        stacked_buy = bool(fut.get("buy_stack") or 0) >= 3
    if not stacked_sell:
        stacked_sell = bool(fut.get("sell_stack") or 0) >= 3

    hint = str(
        oflow.get("side_hint")
        or oflow.get("bias")
        or oflow.get("flow_hint")
        or ""
    ).upper()
    signal = str(oflow.get("signal") or "").upper()

    lean = ""
    tag = "flow_flat"
    if stacked_buy or "STACKED_BUY" in signal or hint == "CE":
        if stacked_buy or "STACKED_BUY" in signal:
            lean, tag = "CE", "stacked_buy"
        elif hint == "CE":
            lean, tag = "CE", "fut_bid"
    if stacked_sell or "STACKED_SELL" in signal or hint == "PE":
        if stacked_sell or "STACKED_SELL" in signal:
            lean, tag = "PE", "stacked_sell"
        elif hint == "PE" and lean != "CE":
            lean, tag = "PE", "fut_ask"

    # CVD-lite rolling delta (futures id preferred)
    cvd: Dict[str, Any] = {"ok": False, "delta": 0.0, "imbalance": 0.0}
    try:
        from gann import cvd_lite

        cvd = cvd_lite.rolling_delta(
            symbol=symbol or "",
            security_id=str(futures_security_id or ""),
            window_sec=90.0,
        )
        # Fallback: symbol bucket if sid book empty
        if not cvd.get("ok") and symbol:
            cvd = cvd_lite.rolling_delta(symbol=symbol, window_sec=90.0)
    except Exception:
        cvd = {"ok": False, "delta": 0.0, "imbalance": 0.0}

    d = _num(cvd.get("delta"))
    imb = _num(cvd.get("imbalance"))
    if cvd.get("ok"):
        if d > 0 or imb > 0.05:
            if not lean:
                lean, tag = "CE", "cvd_buy"
            elif lean == "CE":
                tag = f"{tag}+cvd"
        elif d < 0 or imb < -0.05:
            if not lean:
                lean, tag = "PE", "cvd_sell"
            elif lean == "PE":
                tag = f"{tag}+cvd"

    book_imb = _num(fut.get("imbalance") if fut else oflow.get("imbalance"))
    return {
        "lean": lean,
        "tag": tag,
        "stacked_buy": stacked_buy,
        "stacked_sell": stacked_sell,
        "side_hint": hint or None,
        "signal": signal or None,
        "book_imbalance": round(book_imb, 4),
        "cvd_delta": round(d, 1) if cvd.get("ok") else None,
        "cvd_imbalance": round(imb, 4) if cvd.get("ok") else None,
        "cvd_ok": bool(cvd.get("ok")),
    }


def _vwap_side(desk: Optional[Dict[str, Any]], cpr_rules: Optional[Dict[str, Any]], spot: float) -> str:
    desk = desk if isinstance(desk, dict) else {}
    rules = cpr_rules if isinstance(cpr_rules, dict) else {}
    conv = desk.get("conviction") if isinstance(desk.get("conviction"), dict) else {}
    side = str(conv.get("vwap_side") or "").upper()
    if side in ("CE", "PE"):
        return side
    vwap = _num(conv.get("vwap") or rules.get("vwap") or (rules.get("bias") or {}).get("vwap"))
    sp = _num(spot)
    if vwap > 0 and sp > 0:
        return "CE" if sp >= vwap else "PE"
    return ""


def build_cpr_flow_signal(
    *,
    spot: float = 0.0,
    active_magnet: Optional[Dict[str, Any]] = None,
    desk: Optional[Dict[str, Any]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
    order_flow: Optional[Dict[str, Any]] = None,
    symbol: str = "NIFTY",
    futures_security_id: str = "",
    near_magnet: bool = True,
) -> Dict[str, Any]:
    """Build advisory CE/PE/WAIT signal at the active CPR magnet."""
    mag = active_magnet if isinstance(active_magnet, dict) else {}
    lab = str(mag.get("label") or "").strip() or "—"
    role = _role_of(mag, spot)
    oi = _oi_bits(
        bias=(cpr_rules or {}).get("bias") if isinstance(cpr_rules, dict) else None,
        desk=desk,
        cpr_rules=cpr_rules,
    )
    flow = _flow_bits(
        order_flow=order_flow,
        symbol=symbol,
        futures_security_id=futures_security_id
        or str(
            ((order_flow or {}).get("futures_meta") or {}).get("security_id")
            if isinstance(order_flow, dict)
            else ""
        ),
    )
    vwap_side = _vwap_side(desk, cpr_rules, spot)
    atr_phase = _atr_phase_token(desk, cpr_rules)

    reasons: List[str] = []
    votes_ce = 0
    votes_pe = 0

    if not near_magnet or not mag or _num(mag.get("price")) <= 0:
        return {
            "available": True,
            "side": "WAIT",
            "label": lab,
            "role": role,
            "price": _num(mag.get("price")) or None,
            "oi_action": oi["oi_action"],
            "oi_local": oi["local"],
            "flow_tag": flow["tag"],
            "flow_lean": flow["lean"] or None,
            "vwap_side": vwap_side or None,
            "atr_phase": atr_phase or None,
            "reason": "away_from_magnet",
            "summary": f"{lab} · away from magnet → WAIT",
            "bits": ["away_from_magnet"],
            "oi": oi,
            "flow": flow,
            "advisory_only": True,
        }

    # Role + OI
    if role == "SUPPORT":
        if oi["bullish"] or oi["local"] == "PE_OI+":
            votes_ce += 1
            reasons.append(oi["oi_action"] if oi["bullish"] else "PE_OI+")
        if oi["bearish"] and oi["local"] == "CE_OI+":
            votes_pe += 1
            reasons.append("CE_OI+_at_support")
    elif role == "RESIST":
        if oi["bearish"] or oi["local"] == "CE_OI+":
            votes_pe += 1
            reasons.append(oi["oi_action"] if oi["bearish"] else "CE_OI+")
        if oi["bullish"] and oi["local"] == "PE_OI+":
            votes_ce += 1
            reasons.append("PE_OI+_at_resist")
    else:  # MID / pivot
        if oi["bullish"]:
            votes_ce += 1
            reasons.append(oi["oi_action"])
        elif oi["bearish"]:
            votes_pe += 1
            reasons.append(oi["oi_action"])

    # Flow lean
    if flow["lean"] == "CE":
        votes_ce += 1
        reasons.append(flow["tag"])
    elif flow["lean"] == "PE":
        votes_pe += 1
        reasons.append(flow["tag"])

    # VWAP soft gate (does not invent side alone)
    if vwap_side == "CE":
        if votes_ce > votes_pe:
            votes_ce += 1
            reasons.append("VWAP_ok")
        elif votes_pe > votes_ce:
            votes_pe -= 1
            reasons.append("VWAP_against")
    elif vwap_side == "PE":
        if votes_pe > votes_ce:
            votes_pe += 1
            reasons.append("VWAP_ok")
        elif votes_ce > votes_pe:
            votes_ce -= 1
            reasons.append("VWAP_against")

    # ATR climax soft damp
    if atr_phase in _CLIMAX_AGAINST:
        if votes_ce > votes_pe:
            votes_ce -= 1
            reasons.append(f"ATR_{atr_phase.lower()}")
        elif votes_pe > votes_ce:
            votes_pe -= 1
            reasons.append(f"ATR_{atr_phase.lower()}")

    if votes_ce > votes_pe and votes_ce > 0:
        side = "CE"
    elif votes_pe > votes_ce and votes_pe > 0:
        side = "PE"
    else:
        side = "WAIT"
        if not reasons:
            reasons.append("no_confluence")

    parts = [
        lab,
        oi["oi_action"],
        oi["local"] if oi["local"] != "flat" else None,
        flow["tag"] if flow["lean"] else None,
        "VWAP_ok" if "VWAP_ok" in reasons else ("VWAP_against" if "VWAP_against" in reasons else None),
        f"→ {side}",
    ]
    summary = " · ".join(p for p in parts if p)

    return {
        "available": True,
        "side": side,
        "label": lab,
        "role": role,
        "price": round(_num(mag.get("price")), 2) if _num(mag.get("price")) > 0 else None,
        "oi_action": oi["oi_action"],
        "oi_local": oi["local"],
        "flow_tag": flow["tag"],
        "flow_lean": flow["lean"] or None,
        "vwap_side": vwap_side or None,
        "atr_phase": atr_phase or None,
        "votes_ce": votes_ce,
        "votes_pe": votes_pe,
        "reason": reasons[0] if reasons else "neutral",
        "bits": reasons,
        "summary": summary,
        "oi": oi,
        "flow": flow,
        "advisory_only": True,
    }
