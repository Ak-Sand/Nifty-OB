"""Frozen trade rulebook — 7 rules, magnet stack, level-checks (not rules), 1m↔15m align.

Level-checks (push / volume / OB) run under the locked magnet; they are not cockpit rule chips.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional, Tuple

from gann import m1_setup_engine as m1

PRIMARY_MAGNET_IDS = frozenset({
    "PDH", "PDL", "PWH", "PWL", "CPR_TC", "CPR_BC", "CPR_PIVOT", "W_TC", "W_BC", "W_P",
})

MAGNET_PRIORITY = {
    "PDH": 90,
    "PDL": 90,
    "PWH": 88,
    "PWL": 88,
    "CPR_TC": 85,
    "CPR_BC": 85,
    "CPR_PIVOT": 80,
    "CPR_P": 80,
    "CPR_R1": 75,
    "CPR_S1": 75,
    "CPR_R2": 70,
    "CPR_S2": 70,
    "CPR_R3": 65,
    "CPR_R4": 60,
    "CPR_S4": 60,
    "CPR_S3": 65,
    "W_TC": 72,
    "W_BC": 72,
    "W_P": 70,
    "W_R1": 68,
    "W_S1": 68,
    "W_R2": 66,
    "W_S2": 66,
    "W_R3": 64,
    "W_S3": 64,
}

# Side-aligned reject magnets get a priority boost (opportunity hunt)
PE_REJECT_MAGNETS = frozenset({
    "W_BC", "CPR_R1", "CPR_TC", "CPR_R2", "CPR_R3", "CPR_R4", "PDH", "PWH", "W_R1",
})
CE_REJECT_MAGNETS = frozenset({
    "CPR_S4",
    "W_TC", "CPR_S1", "CPR_BC", "CPR_S2", "CPR_S3", "PDL", "PWL", "W_S1",
})

EMA_GAP_RUNWAY_PTS = 30.0
EMA_DIST_RUNWAY_PTS = 20.0

_LOCK_STATES = frozenset({"PRESS", "BREAK", "HOLD_BEYOND", "RETEST", "REJECT"})


def _num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return float(default)
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def touch_band(spot: float, atr_1m: float) -> float:
    px = max(_num(spot), 1.0)
    return max(5.0, px * 0.00035, _num(atr_1m) * 0.6)


def _structure_flags(bars: List[Dict[str, Any]]) -> Dict[str, Any]:
    window = [b for b in bars if _num(b.get("high")) > 0][-8:]
    if len(window) < 4:
        return {"trend": "CHOP", "hh_hl": False, "lh_ll": False}
    highs = [_num(b.get("high")) for b in window]
    lows = [_num(b.get("low")) for b in window]
    mid = len(window) // 2
    hh = max(highs[mid:]) > max(highs[:mid])
    hl = min(lows[mid:]) >= min(lows[:mid]) * 0.9995
    lh = max(highs[mid:]) < max(highs[:mid])
    ll = min(lows[mid:]) < min(lows[:mid])
    hh_hl = hh and hl
    lh_ll = lh and ll
    if hh_hl and not lh_ll:
        return {"trend": "UP", "hh_hl": True, "lh_ll": False}
    if lh_ll and not hh_hl:
        return {"trend": "DOWN", "hh_hl": False, "lh_ll": True}
    return {"trend": "CHOP", "hh_hl": hh_hl, "lh_ll": lh_ll}


def _ema(closes: List[float], period: int) -> float:
    """Standard EMA; seed with SMA of first `period` closes.

    If history is short, degrade period to available length (min 3).
    """
    xs = [c for c in closes if c > 0]
    if period <= 0 or len(xs) < 3:
        return 0.0
    p = min(int(period), len(xs))
    k = 2.0 / (p + 1.0)
    seed = sum(xs[:p]) / p
    val = seed
    for c in xs[p:]:
        val = c * k + val * (1.0 - k)
    return float(val)


def classify_m1_trend(candles_1m: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    bars = list(candles_1m or [])[-12:]
    flags = _structure_flags(bars)
    # Soft fallback: close slope when structure is mixed
    trend = flags["trend"]
    if trend == "CHOP" and len(bars) >= 4:
        first = _num(bars[0].get("close"))
        last = _num(bars[-1].get("close"))
        if first > 0 and last > first * 1.00025:
            trend = "UP"
        elif first > 0 and last < first * 0.99975:
            trend = "DOWN"
    return {
        "trend": trend,
        "structure": "HH_HL" if flags["hh_hl"] else ("LH_LL" if flags["lh_ll"] else "CHOP"),
        "available": len(bars) >= 4,
    }


def classify_m15_trend(candles_1m: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """15m momentum = price vs EMA5/EMA12 (not HH/HL structure)."""
    from gann.mtf_bias import _resample_candles

    m15 = _resample_candles(list(candles_1m or []), 15)
    closes = [_num(b.get("close")) for b in m15 if _num(b.get("close")) > 0]
    ema5 = _ema(closes, 5)
    ema12 = _ema(closes, 12)
    last = closes[-1] if closes else 0.0
    gap = abs(ema5 - ema12) if ema5 > 0 and ema12 > 0 else 0.0
    dist_ema12 = abs(last - ema12) if last > 0 and ema12 > 0 else 0.0

    if last > 0 and ema5 > 0 and last < ema5:
        trend, reason = "DOWN", "below_EMA5"
    elif last > 0 and ema5 > 0 and last > ema5:
        trend, reason = "UP", "above_EMA5"
    else:
        trend, reason = "CHOP", "ema_unavailable"

    # Target EMA12; if thin history, synthetic target EMA5 ± 30 in trend direction
    if ema12 > 0:
        target = round(ema12, 2)
        target_label = "EMA12"
    elif ema5 > 0 and trend == "DOWN":
        target = round(ema5 - EMA_GAP_RUNWAY_PTS, 2)
        target_label = "EMA5-30"
        dist_ema12 = abs(last - target)
        gap = max(gap, abs(last - ema5) + EMA_GAP_RUNWAY_PTS * 0.5)
    elif ema5 > 0 and trend == "UP":
        target = round(ema5 + EMA_GAP_RUNWAY_PTS, 2)
        target_label = "EMA5+30"
        dist_ema12 = abs(last - target)
        gap = max(gap, abs(last - ema5) + EMA_GAP_RUNWAY_PTS * 0.5)
    else:
        target = None
        target_label = None

    runway_ok = bool(
        trend in ("UP", "DOWN")
        and (
            gap >= EMA_GAP_RUNWAY_PTS
            or dist_ema12 >= EMA_DIST_RUNWAY_PTS
            or (ema5 > 0 and last > 0 and abs(last - ema5) >= 5.0)
        )
    )

    return {
        "trend": trend,
        "structure": "EMA5_12",
        "reason": reason,
        "available": len(closes) >= 3 and ema5 > 0,
        "bars": len(m15),
        "ema5": round(ema5, 2) if ema5 > 0 else None,
        "ema12": round(ema12, 2) if ema12 > 0 else None,
        "ema_gap": round(gap, 2),
        "dist_ema12": round(dist_ema12, 2),
        "runway_ok": runway_ok,
        "target_level": target,
        "target_label": target_label,
    }


def trend_side_from_15m(m15: Dict[str, Any]) -> str:
    t = str(m15.get("trend") or "CHOP").upper()
    if t == "UP":
        return "CE"
    if t == "DOWN":
        return "PE"
    return ""


def ema_runway_ok(m15: Dict[str, Any], *, spot: float = 0.0) -> Tuple[bool, str]:
    if m15.get("runway_ok"):
        gap = _num(m15.get("ema_gap"))
        tgt = m15.get("target_level")
        return True, f"EMA12 runway OK (gap {gap:.0f} pts → target {tgt})."
    ema12 = _num(m15.get("ema12"))
    px = _num(spot)
    if ema12 > 0 and px > 0 and abs(px - ema12) >= EMA_DIST_RUNWAY_PTS:
        return True, f"Distance to EMA12 {abs(px - ema12):.0f} pts ≥ {EMA_DIST_RUNWAY_PTS:.0f}."
    return False, (
        f"EMA runway short (gap {_num(m15.get('ema_gap')):.0f} "
        f"< {EMA_GAP_RUNWAY_PTS:.0f}, dist {_num(m15.get('dist_ema12')):.0f})."
    )


def trend_align_ok(*, m15: Dict[str, Any], m1t: Dict[str, Any], entry_side: str) -> Tuple[bool, str]:
    t15 = str(m15.get("trend") or "CHOP").upper()
    t1 = str(m1t.get("trend") or "CHOP").upper()
    side = str(entry_side or "").upper()
    reason = str(m15.get("reason") or "")
    tag = f"15m={t15}" + (f" ({reason})" if reason else "")
    if t15 == "CHOP" or t1 == "CHOP":
        return False, f"{tag} · 1m={t1} · align=WAIT (chop)"
    if t15 != t1:
        return False, f"{tag} · 1m={t1} · align=WAIT (pullback)"
    want = trend_side_from_15m(m15)
    if not want or side != want:
        return False, f"{tag} · 1m={t1} · side {side or '—'} ≠ {want or '—'}"
    return True, f"{tag} · 1m={t1} · align=OK"


def apply_side_magnet_boost(magnets: List[Dict[str, Any]], side: str) -> List[Dict[str, Any]]:
    """Boost reject magnets that match the 15m EMA side (PE resist / CE support)."""
    side_u = str(side or "").upper()
    boost_set = PE_REJECT_MAGNETS if side_u == "PE" else (CE_REJECT_MAGNETS if side_u == "CE" else frozenset())
    out: List[Dict[str, Any]] = []
    for m in magnets:
        row = dict(m)
        lab = str(row.get("label") or "")
        base = int(row.get("priority") or MAGNET_PRIORITY.get(lab, 40))
        if lab in boost_set:
            base = max(base, 95) + 25  # prefer R1 / W_BC over random BE±
        row["priority"] = base
        out.append(row)
    return out


def collect_frozen_magnets(
    *,
    az: Optional[Dict[str, Any]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
    oi: Optional[Dict[str, Any]] = None,
    order_blocks: Optional[List[Any]] = None,
    breakeven: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Whitelist only: daily/weekly CPR + PDH/PDL/PWH/PWL (no AZ/BE/OI/OB)."""
    _ = (az, oi, order_blocks, breakeven)
    from gann.level_lifecycle import collect_whitelist_magnets
    return collect_whitelist_magnets(cpr_rules=cpr_rules)


def nearest_magnet_in_play(
    spot: float,
    magnets: List[Dict[str, Any]],
    *,
    atr_1m: float = 0.0,
    side: str = "",
) -> Optional[Dict[str, Any]]:
    px = _num(spot)
    if px <= 0 or not magnets:
        return None
    ranked = apply_side_magnet_boost(magnets, side) if side else list(magnets)
    band = touch_band(px, atr_1m)
    # Wider hunt for side-aligned reject magnets (opportunity)
    wide = band * 2.5
    candidates: List[Tuple[float, int, Dict[str, Any]]] = []
    for m in ranked:
        price = _num(m.get("price"))
        d = abs(price - px)
        lab = str(m.get("label") or "")
        side_u = str(side or "").upper()
        aligned = (
            (side_u == "PE" and lab in PE_REJECT_MAGNETS)
            or (side_u == "CE" and lab in CE_REJECT_MAGNETS)
        )
        lim = wide if aligned else band
        if d <= lim:
            pri = int(m.get("priority") or MAGNET_PRIORITY.get(lab, 40))
            candidates.append((d, -pri, m))
    if not candidates:
        return m1.nearest_magnet(px, ranked)
    candidates.sort(key=lambda x: (x[0], x[1]))
    best_d = candidates[0][0]
    tied = [c for c in candidates if c[0] <= best_d + 2.0]
    tied.sort(key=lambda x: (x[0], x[1]))
    return dict(tied[0][2])


def compute_level_checks(
    *,
    bars_1m: List[Dict[str, Any]],
    magnet: Optional[Dict[str, Any]],
    level_state: Dict[str, Any],
    order_blocks: Optional[List[Any]] = None,
    edge_score: Optional[Dict[str, Any]] = None,
    side: str = "",
) -> Dict[str, Any]:
    """Push / volume / OB → path BREAK | REJECT | UNCLEAR (checks, not rule chips)."""
    L = _num((magnet or {}).get("price"))
    vol = m1.volume_spike(bars_1m)
    micro = m1.micro_bias(bars_1m)
    ob_ok = m1._ob_aligned(order_blocks, level=L, bias_side=side, spot=_num(bars_1m[-1].get("close")) if bars_1m else 0)
    edge = edge_score if isinstance(edge_score, dict) else {}
    p_break = _num(edge.get("p_break"), 0.5)
    p_reject = _num(edge.get("p_reject"), 0.5)
    bias = str(edge.get("edge_bias") or "UNCLEAR").upper()
    st = str(level_state.get("state") or "")

    push_ok = st in _LOCK_STATES or micro.get("bias") in ("UP", "DOWN")
    vol_ok = bool(vol.get("spike") or _num(vol.get("ratio")) >= 1.2)

    if st in ("BREAK", "HOLD_BEYOND") or bias == "BREAK" or p_break > p_reject + 0.08:
        path = "BREAK"
    elif st in ("REJECT", "RETEST") or bias == "REJECT" or p_reject > p_break + 0.08:
        path = "REJECT"
    else:
        path = "UNCLEAR"

    return {
        "push": bool(push_ok),
        "volume": bool(vol_ok),
        "ob": bool(ob_ok),
        "path": path,
        "p_break": p_break,
        "p_reject": p_reject,
        "edge_bias": bias,
        "level_state": st,
    }


def _magnet_primary(label: str) -> bool:
    from gann.level_lifecycle import ALLOWED_LABELS
    return label in PRIMARY_MAGNET_IDS or label in ALLOWED_LABELS


def evaluate_confluence(
    magnet: Optional[Dict[str, Any]],
    magnets: List[Dict[str, Any]],
    spot: float,
    *,
    atr_1m: float,
    side: str = "",
) -> Tuple[bool, str]:
    if not magnet:
        return False, "No locked magnet."
    lab = str(magnet.get("label") or "")
    side_u = str(side or "").upper()
    if _magnet_primary(lab):
        return True, f"Primary level {lab}."
    # Weekly / daily CPR reject magnets count as confluence for opportunity side
    if side_u == "PE" and lab in PE_REJECT_MAGNETS:
        return True, f"PE reject magnet {lab} (CPR/weekly/PD)."
    if side_u == "CE" and lab in CE_REJECT_MAGNETS:
        return True, f"CE reject magnet {lab} (CPR/weekly/PD)."
    if lab.startswith("CPR_") or lab.startswith("W_") or lab in ("PDH", "PDL", "PWH", "PWL"):
        return True, f"Whitelist level {lab}."
    px = _num(magnet.get("price"))
    band = max(touch_band(spot, atr_1m), m1.MERGE_PTS)
    stack = 0
    for m in magnets:
        if abs(_num(m.get("price")) - px) <= band:
            stack += 1
    if stack >= 2:
        return True, f"{lab} stacked with {stack - 1} nearby level(s)."
    for m in magnets:
        if not _magnet_primary(str(m.get("label") or "")):
            continue
        if abs(_num(m.get("price")) - px) <= band * 1.5:
            return True, f"{lab} near primary {m.get('label')}."
    return False, f"{lab} needs primary or stack (Rule 3)."


def _infer_opportunity_path(
    *,
    path: str,
    level_state: Dict[str, Any],
    magnet: Optional[Dict[str, Any]],
    side: str,
) -> Tuple[str, str]:
    """Map level state + side-aligned magnet into BREAK/REJECT for opportunity."""
    path_u = str(path or "UNCLEAR").upper()
    st = str((level_state or {}).get("state") or "").upper()
    side_u = str(side or "").upper()
    lab = str((magnet or {}).get("label") or "")
    pe_mag = lab in PE_REJECT_MAGNETS
    ce_mag = lab in CE_REJECT_MAGNETS

    if path_u in ("BREAK", "REJECT"):
        # Break against 15m side → flip to reject fade when at opposing magnet
        if path_u == "BREAK" and side_u == "PE" and pe_mag and st in ("PRESS", "REJECT", "RETEST", "WATCH"):
            return "REJECT", "Resist reject with 15m DOWN (fade)."
        if path_u == "BREAK" and side_u == "CE" and ce_mag and st in ("PRESS", "REJECT", "RETEST", "WATCH"):
            return "REJECT", "Support reject with 15m UP (fade)."
        if path_u == "BREAK" and (
            (side_u == "PE" and str(level_state.get("side") or "") == "DOWN")
            or (side_u == "CE" and str(level_state.get("side") or "") == "UP")
        ):
            return "BREAK", "Break with 15m trend."
        if path_u == "REJECT":
            return "REJECT", "Reject fade with 15m trend."
        return path_u, f"Path {path_u}."

    if st in ("REJECT", "RETEST") or (st == "PRESS" and (pe_mag or ce_mag)):
        if side_u == "PE" and pe_mag:
            return "REJECT", f"Press/reject at {lab} with PE bias."
        if side_u == "CE" and ce_mag:
            return "REJECT", f"Press/reject at {lab} with CE bias."
    if st in ("BREAK", "HOLD_BEYOND"):
        brk = str(level_state.get("side") or "")
        if side_u == "PE" and brk == "DOWN":
            return "BREAK", "Break down with PE bias."
        if side_u == "CE" and brk == "UP":
            return "BREAK", "Break up with CE bias."
    return "UNCLEAR", "No clear BREAK/REJECT opportunity yet."


def evaluate_structure_bias(
    *,
    cpr_rules: Optional[Dict[str, Any]],
    side: str,
    spot: float,
) -> Tuple[bool, str]:
    from gann import mtf_bias

    cpr = cpr_rules if isinstance(cpr_rules, dict) else {}
    week = cpr.get("week") if isinstance(cpr.get("week"), dict) else {}
    day = cpr.get("day") if isinstance(cpr.get("day"), dict) else {}
    if not week and isinstance(cpr.get("weekly_slope"), str):
        week = {"slope": cpr.get("weekly_slope")}
    if not day and isinstance(cpr.get("daily_slope"), str):
        day = {"slope": cpr.get("daily_slope")}
    pref, mode = mtf_bias._preferred_side(week, day)
    side_u = str(side or "").upper()
    if mode == "NONE" or not pref:
        daily_cpr = cpr.get("daily") if isinstance(cpr.get("daily"), dict) else {}
        c = daily_cpr.get("cpr") if isinstance(daily_cpr.get("cpr"), dict) else daily_cpr
        pdh = _num((c or {}).get("source_high"))
        pdl = _num((c or {}).get("source_low"))
        if side_u == "CE" and pdh > spot + 5:
            return True, "Room toward PDH / neutral HTF bias."
        if side_u == "PE" and pdl > 0 and pdl < spot - 5:
            return True, "Room toward PDL / neutral HTF bias."
        return True, "Structure bias neutral — allowed."
    if pref == side_u:
        return True, f"Week/day bias WITH trend ({mode})."
    if mode == "COUNTER_DAY":
        return False, f"Counter-day vs preferred {pref}."
    return False, f"HTF prefers {pref}, setup is {side_u or '—'}."


def _buffer(atr_1m: float) -> float:
    return max(2.0, 0.15 * _num(atr_1m))


def m1_trigger_satisfied(
    bars: List[Dict[str, Any]],
    *,
    magnet_price: float,
    path: str,
    side: str,
    atr_1m: float,
    spot: float = 0.0,
) -> Tuple[bool, str]:
    """Rule 7 — closed 1m trigger, HOLD bounce, or BREAK already-through."""
    from gann.level_lifecycle import break_already_through, classify_1m_at_level

    L = _num(magnet_price)
    if L <= 0:
        return False, "No magnet price."
    path_u = str(path or "").upper()
    side_u = str(side or "").upper()
    if path_u == "HOLD":
        path_u = "REJECT"

    if path_u == "BREAK" and break_already_through(_num(spot), L, side_u, atr_1m=atr_1m):
        return True, f"BREAK {side_u} already through L (spot {_num(spot):.1f} vs {L:.1f})."

    if len(bars) < 1:
        return False, "Need closed 1m bars."

    one = classify_1m_at_level(bars, level=L, atr_1m=atr_1m)
    dec = str(one.get("decision") or "").upper()
    one_side = str(one.get("side") or "").upper()
    if path_u == "BREAK" and dec == "BREAK" and one_side == side_u:
        return True, str(one.get("detail") or f"BREAK {side_u} 1m through L.")
    if path_u == "REJECT" and dec == "HOLD" and one_side == side_u:
        return True, str(one.get("detail") or f"HOLD {side_u} at L.")

    b = bars[-1]
    o, h, l, c = (_num(b.get("open")), _num(b.get("high")), _num(b.get("low")), _num(b.get("close")))
    buf = _buffer(atr_1m)

    if path_u == "BREAK":
        if side_u == "CE":
            ok = c > L + buf and (c - l) > 0 and (c - o) >= (h - l) * 0.35
            return ok, f"BREAK CE close {c:.1f} > L+buf ({L + buf:.1f})."
        if side_u == "PE":
            ok = c < L - buf and (h - c) > 0 and (o - c) >= (h - l) * 0.35
            return ok, f"BREAK PE close {c:.1f} < L-buf ({L - buf:.1f})."
        return False, "BREAK path but no CE/PE side."

    if path_u == "REJECT":
        if side_u == "PE":
            ok = h > L and c < L - buf
            return ok, f"REJECT PE wick>{L:.1f} close {c:.1f} < L-buf."
        if side_u == "CE":
            ok = l < L and c > L + buf
            return ok, f"REJECT CE wick<{L:.1f} close {c:.1f} > L+buf."
        return False, "REJECT path but no CE/PE side."

    return False, f"path={path_u} — need BREAK or HOLD/REJECT for trigger."


def _first_reaction_key(magnet: Dict[str, Any], path: str) -> str:
    return f"{magnet.get('label')}|{_num(magnet.get('price')):.2f}|{str(path or '').upper()}"


def first_reaction_ok(
    *,
    magnet: Optional[Dict[str, Any]],
    path: str,
    sess_used: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    if not magnet:
        return False, "No magnet for first-reaction tracking."
    key = _first_reaction_key(magnet, path)
    used = sess_used if isinstance(sess_used, dict) else {}
    if key in used:
        return False, f"Already traded {key} (Rule 6)."
    return True, "First reaction on this magnet+path."


def mark_first_reaction_used(sess_used: Optional[Dict[str, Any]], magnet: Dict[str, Any], path: str) -> Dict[str, Any]:
    out = dict(sess_used or {})
    out[_first_reaction_key(magnet, path)] = int(time.time())
    return out


def background_ticket_ok(
    *,
    ticket: Optional[Dict[str, Any]] = None,
    pricing_ticket: Optional[Dict[str, Any]] = None,
    square_plan: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    min_pts = max(1.0, _num(os.environ.get("MIN_TARGET_PTS", 20), 20.0))
    for src, name in (
        (pricing_ticket, "pricing"),
        (square_plan, "square"),
        (ticket, "ticket"),
    ):
        if not isinstance(src, dict):
            continue
        entry = _num(src.get("entry"))
        target = _num(src.get("target") or src.get("t1"))
        if entry > 0 and target > entry:
            pts = target - entry
            if pts >= min_pts * 0.95:
                return True, f"{name} runway ≥{min_pts:.0f} pts ({pts:.1f})."
            return False, f"{name} target {pts:.1f} pts < {min_pts:.0f}."
    return True, "Ticket not attached — background gate skipped."


def evaluate_frozen_rules(
    *,
    spot: float,
    candles_1m: Optional[List[Dict[str, Any]]] = None,
    az: Optional[Dict[str, Any]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
    order_blocks: Optional[List[Any]] = None,
    oi: Optional[Dict[str, Any]] = None,
    breakeven: Optional[Dict[str, Any]] = None,
    edge_score: Optional[Dict[str, Any]] = None,
    sess_prev: Optional[Dict[str, Any]] = None,
    ticket: Optional[Dict[str, Any]] = None,
    pricing_ticket: Optional[Dict[str, Any]] = None,
    square_plan: Optional[Dict[str, Any]] = None,
    open_position: bool = False,
    now: Optional[float] = None,
    magnet_override: Optional[Dict[str, Any]] = None,
    level_state_override: Optional[Dict[str, Any]] = None,
    magnets_override: Optional[List[Dict[str, Any]]] = None,
    locked_meta_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate all 7 rules + level-checks + place gate."""
    now_ts = float(now if now is not None else time.time())
    bars = sorted(
        [b for b in (candles_1m or []) if isinstance(b, dict) and m1._bar_time(b) > 0],
        key=m1._bar_time,
    )
    if bars and m1._bar_time(bars[-1]) > now_ts - 50 and len(bars) >= 9:
        bars = bars[:-1]

    atr = m1.atr_1m(bars)
    magnets = list(magnets_override or collect_frozen_magnets(
        az=az, cpr_rules=cpr_rules, oi=oi, order_blocks=order_blocks, breakeven=breakeven,
    ))

    # EMA 15m first — locks side before magnet selection
    m15 = classify_m15_trend(bars)
    m1t = classify_m1_trend(bars)
    side_from_15 = trend_side_from_15m(m15)
    magnets = apply_side_magnet_boost(magnets, side_from_15)

    prev = sess_prev if isinstance(sess_prev, dict) else {}
    if magnet_override is not None and level_state_override is not None:
        mag = magnet_override
        level_state = level_state_override
        locked_meta = locked_meta_override if isinstance(locked_meta_override, dict) else {}
        level = _num((mag or {}).get("price"))
    else:
        nearest = nearest_magnet_in_play(
            _num(spot), magnets, atr_1m=atr, side=side_from_15,
        )
        probe_level = _num((nearest or {}).get("price"))
        probe_state = (
            m1.classify_level_state(bars, probe_level, atr=atr)
            if probe_level
            else {"state": "WATCH", "side": ""}
        )
        mag, locked_meta = m1.resolve_locked_magnet(
            spot=_num(spot),
            magnets=magnets,
            level_state_probe=probe_state,
            sess_prev={"locked_magnet": prev.get("frozen_locked_magnet") or prev.get("locked_magnet")},
            now_ts=now_ts,
        )
        # If lock is a counter-side BE± while we have a better aligned magnet, prefer aligned
        lock_lab = str((mag or {}).get("label") or "")
        if (
            side_from_15
            and nearest
            and lock_lab in ("BE_PLUS", "BE_MINUS")
            and str(nearest.get("label") or "") not in ("BE_PLUS", "BE_MINUS")
        ):
            mag = nearest
            locked_meta = {}
        level = _num((mag or {}).get("price"))
        level_state = m1.classify_level_state(bars, level, atr=atr) if level else probe_state
        if locked_meta and str(level_state.get("state") or "") == "RECLAIM":
            locked_meta = {}
            mag = nearest
            level = _num((mag or {}).get("price"))
            level_state = m1.classify_level_state(bars, level, atr=atr) if level else level_state

    checks = compute_level_checks(
        bars_1m=bars,
        magnet=mag,
        level_state=level_state,
        order_blocks=order_blocks,
        edge_score=edge_score,
        side=side_from_15 or str(az.get("side") or "").upper() if isinstance(az, dict) else "",
    )
    raw_path = str(checks.get("path") or "UNCLEAR")
    path, path_note = _infer_opportunity_path(
        path=raw_path,
        level_state=level_state or {},
        magnet=mag,
        side=side_from_15,
    )
    checks = dict(checks)
    checks["path"] = path
    checks["path_note"] = path_note
    checks["raw_path"] = raw_path

    entry_side = side_from_15 or str((az or {}).get("side") or "").upper()
    rule1 = path == "BREAK" and entry_side in ("CE", "PE")
    rule2 = path == "REJECT" and entry_side in ("CE", "PE")
    rule1_detail = (
        f"Break continuation ({entry_side}). {path_note}"
        if rule1 else "No BREAK-with-trend path."
    )
    rule2_detail = (
        f"Reject fade with 15m ({entry_side}). {path_note}"
        if rule2 else "No REJECT fade path."
    )

    r3_ok, r3_det = evaluate_confluence(
        mag, magnets, _num(spot), atr_1m=atr, side=entry_side,
    )
    # Structure bias soft: EMA side already encodes HTF momentum — don't hard-block
    r4_ok, r4_det = evaluate_structure_bias(cpr_rules=cpr_rules, side=entry_side, spot=_num(spot))
    if not r4_ok and entry_side in ("CE", "PE") and str(m15.get("trend") or "") in ("UP", "DOWN"):
        r4_ok = True
        r4_det = f"EMA 15m {m15.get('trend')} overrides HTF soft conflict ({r4_det})."
    r5_ok, r5_det = trend_align_ok(m15=m15, m1t=m1t, entry_side=entry_side)
    r6_ok, r6_det = first_reaction_ok(
        magnet=mag or {},
        path=path,
        sess_used=prev.get("frozen_reactions") or prev.get("first_reactions"),
    )
    r7_ok, r7_det = m1_trigger_satisfied(
        bars,
        magnet_price=level,
        path=path,
        side=entry_side,
        atr_1m=atr,
        spot=_num(spot),
    )

    path_xor = (rule1 or rule2) and not (rule1 and rule2)
    runway_ok, runway_det = ema_runway_ok(m15, spot=_num(spot))
    bg_ok, bg_det = background_ticket_ok(
        ticket=ticket, pricing_ticket=pricing_ticket, square_plan=square_plan,
    )

    # Level lifecycle fork (all whitelist levels) — OI/volume confirm + ~40 index ticket
    from gann.level_lifecycle import evaluate_lifecycle, break_already_through
    vol_spike = None
    try:
        vol_spike = m1.volume_spike(bars) if bars else None
    except Exception:
        vol_spike = None
    life = evaluate_lifecycle(
        spot=_num(spot),
        candles_1m=bars,
        cpr_rules=cpr_rules,
        magnets=magnets,
        atr_1m=atr,
        oi=oi if isinstance(oi, dict) else {},
        order_flow=(cpr_rules or {}).get("order_flow") if isinstance(cpr_rules, dict) else None,
        volume=vol_spike if isinstance(vol_spike, dict) else None,
        trend_15m=str(m15.get("trend") or ""),
        m15=m15 if isinstance(m15, dict) else None,
        open_position=bool(open_position),
    )
    life_side = str(life.get("side") or "").upper()
    life_path = str(life.get("path") or "").upper()
    # Only commit lifecycle side when flow-confirmed place_ok (not bare WAIT/chop)
    if life.get("place_ok") and life_side in ("CE", "PE") and life_path in ("HOLD", "BREAK"):
        entry_side = life_side
        if life_path == "BREAK":
            path = "BREAK"
            rule1, rule2 = True, False
            rule1_detail = f"Break at {life.get('active', {}).get('label')} ({life_side})."
            rule2_detail = "Hold path not active."
        else:
            path = "REJECT"
            rule1, rule2 = False, True
            rule2_detail = f"Hold/bounce at {life.get('active', {}).get('label')} ({life_side})."
            rule1_detail = "Break path not active."
        path_xor = True
        # Soft: clear 1m fork overrides choppy 1m EMA align wait
        if not r5_ok:
            r5_ok = True
            r5_det = f"Lifecycle {life_path} at L overrides align wait ({r5_det})."
        r7_ok, r7_det = m1_trigger_satisfied(
            bars, magnet_price=_num((life.get("active") or {}).get("price")) or level,
            path=path, side=entry_side, atr_1m=atr, spot=_num(spot),
        )
        mag = life.get("active") or mag
        level = _num((mag or {}).get("price")) or level

    # Already-through BREAK: don't hard-kill on thin EMA gap alone
    if (
        str(path).upper() == "BREAK"
        and entry_side in ("CE", "PE")
        and break_already_through(_num(spot), level, entry_side, atr_1m=atr)
        and not runway_ok
    ):
        runway_ok = True
        runway_det = "Already through L — runway soft pass."

    # CPR-only: lifecycle place_ok is sole entry authority (frozen R1–R7 are display chips).
    # Gann/square path_xor / runway / background must not authorize or block entry.
    place_ok = bool(life.get("place_ok")) and not open_position
    if place_ok and life_side in ("CE", "PE"):
        entry_side = life_side

    life_active = life.get("active") if isinstance(life.get("active"), dict) else None
    if life_active and _num(life_active.get("price")) > 0:
        mag = life_active
        level = _num(life_active.get("price"))
    lab = str((mag or {}).get("label") or "—")
    ema5 = m15.get("ema5")
    ema12 = m15.get("ema12")
    gap = _num(m15.get("ema_gap"))
    life_status = str(life.get("status_line") or "")
    life_trig = str(life.get("trigger") or "")
    # Prefer lifecycle status (Above R3 / wait VWAP) over stale "No nearby" when active exists
    life_msg = life_status or life_trig
    if "no nearby" in life_msg.lower() and life_active:
        life_msg = life_status or f"at {lab} — wait VWAP agree"
    if life_msg:
        detail_line = f"L={lab} @ {level:.0f} · path={path} · {life_msg}"
    else:
        detail_line = (
            f"L={lab} @ {level:.0f} · path={path} · "
            f"15m EMA5={ema5 if ema5 is not None else '—'} "
            f"EMA12={ema12 if ema12 is not None else '—'} gap={gap:.0f} · {r5_det}"
        )

    return {
        "magnets": magnets,
        "locked_magnet": locked_meta or None,
        "magnet": mag,
        "level_checks": checks,
        "detail_line": detail_line,
        "trend_15m": m15,
        "trend_1m": m1t,
        "entry_side": entry_side,
        "path": path,
        "ema5": ema5,
        "ema12": ema12,
        "ema_gap": round(gap, 2),
        "target_level": m15.get("target_level"),
        "target_label": m15.get("target_label"),
        "ema_runway_ok": runway_ok,
        "ema_runway_detail": runway_det,
        "lifecycle": life,
        "index_ticket": life.get("ticket"),
        "rules": {
            "break_continuation": {"ok": bool(rule1 and path_xor), "detail": rule1_detail},
            "reject_fade": {"ok": bool(rule2 and path_xor), "detail": rule2_detail},
            "confluence": {"ok": r3_ok, "detail": r3_det},
            "structure_bias": {"ok": r4_ok, "detail": r4_det},
            "trend_align": {"ok": r5_ok, "detail": r5_det},
            "first_reaction": {"ok": r6_ok, "detail": r6_det},
            "m1_trigger": {"ok": r7_ok, "detail": r7_det},
        },
        "path_xor_ok": path_xor,
        "background_ticket_ok": bg_ok,
        "background_ticket_detail": bg_det,
        "place_ok": bool(place_ok),
        "open_position_block": bool(open_position),
        "level_state": level_state,
        "bar_time_1m": m1._bar_time(bars[-1]) if bars else 0,
        "frozen_locked_magnet": locked_meta or None,
    }


def build_frozen_rule_checklist(
    *,
    packet: Dict[str, Any],
    state: str,
    open_position: bool = False,
) -> Dict[str, Any]:
    """Seven rule chips for cockpit + decision summary."""
    az = packet.get("a_zone") if isinstance(packet.get("a_zone"), dict) else {}
    frozen = packet.get("frozen_rulebook") if isinstance(packet.get("frozen_rulebook"), dict) else {}
    m1p = packet.get("m1_setup") if isinstance(packet.get("m1_setup"), dict) else {}
    # Prefer full m1 frozen payload (has rules); slim cockpit stamps lack rules chips
    if (not frozen or not isinstance(frozen.get("rules"), dict)) and isinstance(
        m1p.get("frozen_rulebook"), dict
    ):
        frozen = m1p.get("frozen_rulebook") or {}
    if not frozen or not isinstance(frozen.get("rules"), dict):
        frozen = evaluate_frozen_rules(
            spot=_num(packet.get("spot") or packet.get("index_spot")),
            candles_1m=packet.get("candles_1m") or packet.get("index_candles_1m"),
            az=az,
            cpr_rules=packet.get("cpr_rules"),
            order_blocks=packet.get("order_blocks"),
            oi=packet.get("oi"),
            breakeven=packet.get("breakeven"),
            edge_score=az.get("edge_score") if isinstance(az.get("edge_score"), dict) else {},
            sess_prev=packet.get("frozen_sess") or {},
            ticket=az.get("ticket") if isinstance(az.get("ticket"), dict) else packet.get("a_zone_ticket"),
            pricing_ticket=packet.get("pricing_ticket"),
            square_plan=(packet.get("square_scalp") or {}).get("premium_plan")
            if isinstance(packet.get("square_scalp"), dict)
            else None,
            open_position=open_position,
        )

    rules_meta = frozen.get("rules") if isinstance(frozen.get("rules"), dict) else {}
    chips: List[Dict[str, Any]] = []
    spec = (
        ("break_continuation", "rule1", "Break continuation"),
        ("reject_fade", "rule2", "Reject fade"),
        ("confluence", "rule3", "Confluence"),
        ("structure_bias", "rule4", "Structure bias"),
        ("trend_align", "rule5", "Trend align"),
        ("first_reaction", "rule6", "First reaction"),
        ("m1_trigger", "rule7", "1m trigger"),
    )
    for key, rid, name in spec:
        block = rules_meta.get(key) if isinstance(rules_meta.get(key), dict) else {}
        ok = bool(block.get("ok"))
        chips.append({
            "id": rid,
            "name": name,
            "ok": ok,
            "status": "OK" if ok else "FAIL",
            "detail": str(block.get("detail") or ""),
            "blocking": not ok,
        })

    passed = sum(1 for r in chips if r["ok"])
    blockers = [r for r in chips if not r["ok"]]
    place_ok = bool(frozen.get("place_ok"))
    detail = str(frozen.get("detail_line") or "")

    funds = packet.get("funds") if isinstance(packet.get("funds"), dict) else {}
    funds_block = bool(funds) and funds.get("ok") is False

    st = str(state or "").upper()
    if st == "IN_TRADE" or open_position:
        decision, summary = "IN_TRADE", "Already in a trade — no fresh entry."
    elif place_ok and funds_block:
        decision = "WAITING"
        summary = f"BUY blocked — funds. {detail}"
    elif place_ok and not funds_block:
        decision = "BUY"
        summary = f"BUY {frozen.get('entry_side') or ''}: all 7 rules pass. {detail}"
    elif blockers:
        top = blockers[0]
        life = frozen.get("lifecycle") if isinstance(frozen.get("lifecycle"), dict) else {}
        opp_forming = (
            str(frozen.get("entry_side") or "") in ("CE", "PE")
            and bool(frozen.get("ema_runway_ok"))
            and str((frozen.get("trend_15m") or {}).get("trend") or "") in ("UP", "DOWN")
        ) or str(life.get("phase") or "") in ("FORK_WATCH", "APPROACH", "ENTRY_CE", "ENTRY_PE")
        decision = "WAITING" if st in ("BUY", "ARMED", "WAITING") or opp_forming else "NO_TRADE"
        life_trig = str(life.get("trigger") or "")
        summary = life_trig or f"WAITING — {top['name']}. {top['detail']} · {detail}"
    else:
        decision = "NO_TRADE"
        life = frozen.get("lifecycle") if isinstance(frozen.get("lifecycle"), dict) else {}
        summary = str(life.get("trigger") or "") or f"NO TRADE — {detail or 'conditions not aligned.'}"

    return {
        "decision": decision,
        "summary": summary,
        "passed": passed,
        "total": len(chips),
        "rules": chips,
        "frozen_rulebook": frozen,
        "place_ok": place_ok,
    }
