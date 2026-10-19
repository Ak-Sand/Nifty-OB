"""Live regime-aware confidence for cockpit Conf % and BUY / auto gates.

Blends strike-ranker reachability with MTF setup_score, then applies
session / RegimeDetector / MTF-permission multipliers.
Not a calibrated win-rate — an actionable gate score 0–100.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def sanitize_market_regime(regime: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Keep only JSON-safe scalar fields needed for live confidence.

    RegimeDetector returns numpy.bool_ / numpy.float64 which break FastAPI encoding.
    """
    if not isinstance(regime, dict) or not regime:
        return {}
    out: Dict[str, Any] = {}
    name = regime.get("regime")
    if name is not None:
        out["regime"] = str(name)
    if regime.get("regime_strength") is not None:
        out["regime_strength"] = _num(regime.get("regime_strength"))
    if regime.get("adx") is not None:
        out["adx"] = _num(regime.get("adx"))
    if "should_trade" in regime:
        out["should_trade"] = bool(regime.get("should_trade"))
    if "is_squeeze" in regime:
        out["is_squeeze"] = bool(regime.get("is_squeeze"))
    note = regime.get("regime_note")
    if note is not None:
        out["regime_note"] = str(note)
    return out


def live_conf_min() -> float:
    return _num(os.environ.get("LIVE_CONF_MIN", 60), 60.0)


def _ranker_pct(packet: Dict[str, Any]) -> float:
    best = packet.get("best") if isinstance(packet.get("best"), dict) else {}
    ck = packet.get("cockpit") if isinstance(packet.get("cockpit"), dict) else {}
    ticket = ck.get("ticket") if isinstance(ck.get("ticket"), dict) else {}

    p_before = _num(best.get("p_target_before_sl_est"))
    if p_before > 0:
        return round(p_before * 100.0, 2) if p_before <= 1.5 else round(p_before, 2)

    p_mid = _num(best.get("p_target_mid_est"))
    if p_mid > 0:
        return round(p_mid * 100.0, 2) if p_mid <= 1.5 else round(p_mid, 2)

    ticket_pct = _num(ticket.get("prob_target_pct"))
    if ticket_pct > 0:
        return ticket_pct
    return 0.0


def _setup_pct(packet: Dict[str, Any]) -> float:
    perm = packet.get("mtf_permission") if isinstance(packet.get("mtf_permission"), dict) else {}
    mtf = packet.get("mtf") if isinstance(packet.get("mtf"), dict) else {}
    if not perm and isinstance(mtf.get("permission"), dict):
        perm = mtf["permission"]
    ck = packet.get("cockpit") if isinstance(packet.get("cockpit"), dict) else {}
    return _num(
        packet.get("setup_score")
        or perm.get("setup_score")
        or ck.get("setup_score")
    )


def _resolve_side(packet: Dict[str, Any], side: Optional[str]) -> str:
    if side:
        return str(side).upper()
    best = packet.get("best") if isinstance(packet.get("best"), dict) else {}
    ck = packet.get("cockpit") if isinstance(packet.get("cockpit"), dict) else {}
    cand = ck.get("candidate") if isinstance(ck.get("candidate"), dict) else {}
    return str(
        packet.get("side")
        or cand.get("side")
        or best.get("side")
        or ""
    ).upper()


def _permission(packet: Dict[str, Any]) -> Dict[str, Any]:
    perm = packet.get("mtf_permission") if isinstance(packet.get("mtf_permission"), dict) else {}
    if perm:
        return perm
    mtf = packet.get("mtf") if isinstance(packet.get("mtf"), dict) else {}
    if isinstance(mtf.get("permission"), dict):
        return mtf["permission"]
    return {}


def _session_trend(packet: Dict[str, Any]) -> Dict[str, Any]:
    st = packet.get("session_trend")
    if isinstance(st, dict):
        return st
    mtf = packet.get("mtf") if isinstance(packet.get("mtf"), dict) else {}
    st = mtf.get("session_trend")
    return st if isinstance(st, dict) else {}


def _micro(packet: Dict[str, Any]) -> Dict[str, Any]:
    micro = packet.get("micro")
    if isinstance(micro, dict):
        return micro
    mtf = packet.get("mtf") if isinstance(packet.get("mtf"), dict) else {}
    micro = mtf.get("micro")
    return micro if isinstance(micro, dict) else {}


def _session_aligned(session_label: str, side: str) -> bool:
    lab = str(session_label or "").upper()
    side_u = str(side or "").upper()
    if side_u == "CE" and lab == "BULLISH":
        return True
    if side_u == "PE" and lab == "BEARISH":
        return True
    return False


def _session_conflicts(session_label: str, side: str) -> bool:
    lab = str(session_label or "").upper()
    side_u = str(side or "").upper()
    if side_u == "CE" and lab == "BEARISH":
        return True
    if side_u == "PE" and lab == "BULLISH":
        return True
    return False


def _regime_multiplier(
    packet: Dict[str, Any],
    *,
    side: str,
    market_regime: Optional[Dict[str, Any]],
) -> Tuple[float, List[str]]:
    """Product of regime/session/MTF multipliers, clamped to [0.40, 1.15]."""
    factors: List[str] = []
    mult = 1.0

    perm = _permission(packet)
    mtf_regime = str(perm.get("regime") or "").upper()
    score_mode = str(perm.get("score_mode") or perm.get("mode") or "").upper()

    if mtf_regime in ("CHOP", "BLOCKED", "RANGE_BIAS", "COUNTER"):
        mult *= 0.55
        factors.append(f"mtf_{mtf_regime.lower()}:0.55")

    reg = market_regime if isinstance(market_regime, dict) else {}
    if not reg:
        pkt_reg = packet.get("market_regime")
        reg = pkt_reg if isinstance(pkt_reg, dict) else {}
    det_name = str(reg.get("regime") or "").upper()
    det_strength = _num(reg.get("regime_strength"))

    if det_name in ("RANGING", "SQUEEZE"):
        mult *= 0.70
        factors.append(f"det_{det_name.lower()}:0.70")

    sess = _session_trend(packet)
    sess_label = str(sess.get("label") or "").upper()

    if (
        det_name in ("TRENDING_UP", "TRENDING_DOWN")
        and det_strength >= 50
        and _session_aligned(sess_label, side)
    ):
        mult *= 1.10
        factors.append("det_trend_aligned:1.10")

    micro = _micro(packet)
    micro_state = str(micro.get("state") or "").upper()
    micro_ok = (
        (side == "CE" and micro_state == "MICRO_UP")
        or (side == "PE" and micro_state == "MICRO_DOWN")
        or micro_state in ("", "MICRO_TRANSITION")
    )
    if mtf_regime in ("WITH_TREND", "BE_EXPANSION", "SUPPORT_RECLAIM") and micro_ok:
        mult *= 1.05
        factors.append(f"mtf_{mtf_regime.lower()}_micro:1.05")

    if side and sess_label:
        if sess_label == "NEUTRAL" or _session_conflicts(sess_label, side):
            mult *= 0.75
            factors.append(f"session_{sess_label.lower()}:0.75")

    if mtf_regime == "COUNTER_DAY" or score_mode == "COUNTER_DAY":
        mult *= 0.85
        factors.append("counter_day:0.85")

    mult = max(0.40, min(1.15, mult))
    return round(mult, 4), factors


def compute_live_confidence(
    packet: Optional[Dict[str, Any]] = None,
    *,
    side: Optional[str] = None,
    market_regime: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return live_confidence_pct + debug fields for UI / auto gates."""
    pkt = packet if isinstance(packet, dict) else {}
    side_u = _resolve_side(pkt, side)
    ranker = _ranker_pct(pkt)
    setup = _setup_pct(pkt)

    if ranker > 0 and setup > 0:
        base = 0.55 * ranker + 0.45 * setup
        blend = "ranker+setup"
    elif ranker > 0:
        base = ranker
        blend = "ranker"
    elif setup > 0:
        base = setup
        blend = "setup"
    else:
        base = 0.0
        blend = "none"

    mult, factors = _regime_multiplier(pkt, side=side_u, market_regime=market_regime)
    live = int(max(0, min(100, round(base * mult))))

    return {
        "live_confidence_pct": live,
        "base_pct": round(base, 2),
        "ranker_pct": round(ranker, 2),
        "setup_score": round(setup, 2),
        "regime_mult": mult,
        "blend": blend,
        "side": side_u or None,
        "factors": factors,
        "min_floor": live_conf_min(),
        "passes_floor": live >= live_conf_min(),
    }


def attach_live_confidence(
    packet: Dict[str, Any],
    *,
    side: Optional[str] = None,
    market_regime: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Mutate packet with live_confidence_pct + live_confidence detail."""
    sanitized = sanitize_market_regime(
        market_regime if isinstance(market_regime, dict) else packet.get("market_regime")
    )
    if sanitized:
        packet["market_regime"] = sanitized
    detail = compute_live_confidence(
        packet,
        side=side or packet.get("side"),
        market_regime=packet.get("market_regime") or sanitized,
    )
    packet["live_confidence_pct"] = detail["live_confidence_pct"]
    packet["live_confidence"] = detail
    return packet
