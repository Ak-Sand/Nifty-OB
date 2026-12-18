"""Intraday micro-trend engine (opportunity layer).

States: MICRO_UP | MICRO_DOWN | MICRO_CHOP | MICRO_TRANSITION
Plus strength 0–100 (rule score, not calibrated probability).

Uses 5m structure / VWAP / momentum / volume / optional option premium tape.
Does not invent HTF side — permission comes from mtf_bias.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _vwap(candles: List[Dict[str, Any]]) -> float:
    num = 0.0
    den = 0.0
    for c in candles:
        h, l, cl = _num(c.get("high")), _num(c.get("low")), _num(c.get("close"))
        typ = (h + l + cl) / 3.0 if h > 0 and l > 0 else cl
        vol = max(_num(c.get("volume")), 1.0)
        if typ <= 0:
            continue
        num += typ * vol
        den += vol
    return num / den if den > 0 else 0.0


def _structure_flags(candles: List[Dict[str, Any]]) -> Dict[str, Any]:
    bars = candles[-8:]
    if len(bars) < 4:
        return {"hh_hl": False, "lh_ll": False, "label": "THIN"}
    highs = [_num(b.get("high")) for b in bars]
    lows = [_num(b.get("low")) for b in bars]
    mid = len(bars) // 2
    hh = max(highs[mid:]) > max(highs[:mid])
    hl = min(lows[mid:]) >= min(lows[:mid]) * 0.9995
    lh = max(highs[mid:]) < max(highs[:mid])
    ll = min(lows[mid:]) < min(lows[:mid])
    hh_hl = hh and hl
    lh_ll = lh and ll
    label = "HH_HL" if hh_hl and not lh_ll else ("LH_LL" if lh_ll and not hh_hl else "MIXED")
    return {"hh_hl": hh_hl, "lh_ll": lh_ll, "label": label}


def _momentum(candles: List[Dict[str, Any]]) -> float:
    """Signed short-term return in percent."""
    if len(candles) < 3:
        return 0.0
    a = _num(candles[-6].get("close") if len(candles) >= 6 else candles[0].get("close"))
    b = _num(candles[-1].get("close"))
    if a <= 0:
        return 0.0
    return (b - a) / a * 100.0


def _volume_thrust(candles: List[Dict[str, Any]]) -> Dict[str, Any]:
    bars = candles[-8:]
    if len(bars) < 4:
        return {"up_vol": 0.0, "down_vol": 0.0, "expand_up": False, "expand_down": False}
    up_vol = 0.0
    down_vol = 0.0
    bodies_up = []
    bodies_dn = []
    for b in bars:
        o, c = _num(b.get("open")), _num(b.get("close"))
        v = _num(b.get("volume"))
        body = abs(c - o)
        if c >= o:
            up_vol += v
            bodies_up.append(body)
        else:
            down_vol += v
            bodies_dn.append(body)
    avg_v = (up_vol + down_vol) / max(len(bars), 1)
    last = bars[-1]
    last_up = _num(last.get("close")) >= _num(last.get("open"))
    last_v = _num(last.get("volume"))
    expand_up = last_up and last_v >= avg_v * 1.1 and up_vol >= down_vol
    expand_down = (not last_up) and last_v >= avg_v * 1.1 and down_vol >= up_vol
    return {
        "up_vol": up_vol,
        "down_vol": down_vol,
        "expand_up": expand_up,
        "expand_down": expand_down,
    }


def _body_quality(candles: List[Dict[str, Any]]) -> float:
    """Average body/range of last bars — higher = more decisive."""
    scores = []
    for b in candles[-5:]:
        h, l = _num(b.get("high")), _num(b.get("low"))
        o, c = _num(b.get("open")), _num(b.get("close"))
        rng = max(h - l, 1e-6)
        scores.append(abs(c - o) / rng)
    return sum(scores) / len(scores) if scores else 0.0


def _premium_lean(tape: Optional[Dict[str, Any]]) -> str:
    tape = tape or {}
    ce = _num(tape.get("ce_fast_pct") or tape.get("ce_premium_chg_pct"))
    pe = _num(tape.get("pe_fast_pct") or tape.get("pe_premium_chg_pct"))
    if ce >= pe + 0.6 and ce > 0:
        return "CE"
    if pe >= ce + 0.6 and pe > 0:
        return "PE"
    return "FLAT"


def evaluate_micro_trend(
    *,
    candles: Optional[List[Dict[str, Any]]] = None,
    tape: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Classify intraday micro trend + strength."""
    bars = [c for c in (candles or []) if _num(c.get("close")) > 0]
    bars = bars[-24:]
    if len(bars) < 4:
        return {
            "state": "MICRO_CHOP",
            "strength": 0,
            "label": "CHOP",
            "available": False,
            "reason": "insufficient bars",
        }

    struct = _structure_flags(bars)
    mom = _momentum(bars)
    vol = _volume_thrust(bars)
    vwap = _vwap(bars)
    last = _num(bars[-1].get("close"))
    vwap_side = "FLAT"
    if vwap > 0:
        if last > vwap * 1.0002:
            vwap_side = "ABOVE"
        elif last < vwap * 0.9998:
            vwap_side = "BELOW"
    body_q = _body_quality(bars)
    prem = _premium_lean(tape)

    bull_pts = 0
    bear_pts = 0
    if struct["hh_hl"]:
        bull_pts += 28
    if struct["lh_ll"]:
        bear_pts += 28
    if mom > 0.05:
        bull_pts += min(20, int(abs(mom) * 40))
    if mom < -0.05:
        bear_pts += min(20, int(abs(mom) * 40))
    if vwap_side == "ABOVE":
        bull_pts += 14
    if vwap_side == "BELOW":
        bear_pts += 14
    if vol["expand_up"]:
        bull_pts += 12
    if vol["expand_down"]:
        bear_pts += 12
    if body_q >= 0.45:
        if mom >= 0:
            bull_pts += 8
        else:
            bear_pts += 8
    if prem == "CE":
        bull_pts += 10
    elif prem == "PE":
        bear_pts += 10

    edge = bull_pts - bear_pts
    strength = int(max(bull_pts, bear_pts))
    strength = max(0, min(100, strength))

    if abs(edge) < 12 and not struct["hh_hl"] and not struct["lh_ll"]:
        state = "MICRO_CHOP"
        label = "CHOP"
    elif abs(edge) < 18 and (struct["label"] == "MIXED" or vwap_side == "FLAT"):
        state = "MICRO_TRANSITION"
        label = "TRANSITION"
    elif edge > 0:
        state = "MICRO_UP"
        label = "UP"
    else:
        state = "MICRO_DOWN"
        label = "DOWN"

    # Strength dampen on chop/transition
    if state == "MICRO_CHOP":
        strength = min(strength, 40)
    elif state == "MICRO_TRANSITION":
        strength = min(strength, 55)

    return {
        "state": state,
        "label": label,
        "strength": strength,
        "available": True,
        "vwap_side": vwap_side,
        "structure": struct["label"],
        "momentum_pct": round(mom, 4),
        "premium_lean": prem,
        "bull_pts": bull_pts,
        "bear_pts": bear_pts,
        "reason": f"{label} · strength {strength}",
    }
