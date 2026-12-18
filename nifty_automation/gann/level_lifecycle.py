"""CPR/PD level lifecycle — active L fork, entry/target/SL for all whitelist levels.

Phases: IDLE → APPROACH → FORK_WATCH → ENTRY_CE/PE → IN_TRADE → FLAT

Direction at active L:
  HOLD  = 1m bounce/hold + flow → trade with bounce
  BREAK = 1m close through L + flow → trade the break
  WAIT  = chop / mixed flow
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

# Mandate: ≥40 index room → premium band [20, 25] (ATM ~0.5 delta)
INDEX_TARGET_PTS = float(os.environ.get("LEVEL_INDEX_TARGET_PTS", "40") or 40)
INDEX_TARGET_MIN = float(os.environ.get("LEVEL_INDEX_TARGET_MIN", "40") or 40)
INDEX_TARGET_MAX = float(os.environ.get("LEVEL_INDEX_TARGET_MAX", "50") or 50)
PREMIUM_TARGET_PTS = float(os.environ.get("LEVEL_PREMIUM_TARGET_PTS", "20") or 20)
PREMIUM_TARGET_MAX = float(os.environ.get("LEVEL_PREMIUM_TARGET_MAX", "25") or 25)
SL_BUFFER_PTS = float(os.environ.get("LEVEL_SL_BUFFER_PTS", "8") or 8)

# Extension magnets — ranging/exhausted days block BREAK here
_RANGE_EDGE_LABELS = frozenset({
    "CPR_S2", "CPR_S3", "CPR_R2", "CPR_R3", "PDL", "PDH", "S2", "S3", "R2", "R3",
})


def _clamp_premium_band(prem: float) -> float:
    """Hard band [PREMIUM_TARGET_PTS, PREMIUM_TARGET_MAX] — never thin 10–15."""
    lo = PREMIUM_TARGET_PTS
    hi = max(lo, PREMIUM_TARGET_MAX)
    return round(min(hi, max(lo, _num(prem))), 2)


def _ticket_meets_mandate(ticket: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
    """True when index room ≥40 and premium in [20, 25]."""
    if not isinstance(ticket, dict) or not ticket.get("ok"):
        return False, str((ticket or {}).get("reason") or "no ticket")
    idx = _num(ticket.get("index_pts"))
    prem = _num(ticket.get("premium_target_pts"))
    if idx < INDEX_TARGET_MIN:
        return False, f"index room {idx:.0f} < {INDEX_TARGET_MIN:.0f}"
    if prem < PREMIUM_TARGET_PTS:
        return False, f"prem {prem:.0f} < {PREMIUM_TARGET_PTS:.0f}"
    if prem > PREMIUM_TARGET_MAX:
        return False, f"prem {prem:.0f} > {PREMIUM_TARGET_MAX:.0f}"
    return True, "ok"

WHITELIST_KINDS = frozenset({"CPR", "WEEKLY", "DAY"})

MAGNET_PRIORITY = {
    "CPR_TC": 85,
    "CPR_BC": 85,
    "CPR_PIVOT": 80,
    "CPR_P": 80,
    "CPR_R1": 75,
    "CPR_S1": 75,
    "CPR_R2": 70,
    "CPR_S2": 70,
    "CPR_R3": 65,
    "CPR_S3": 65,
    "CPR_R4": 60,
    "CPR_S4": 60,
    "PDH": 90,
    "PDL": 90,
    "PWH": 88,
    "PWL": 88,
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

# Labels we keep after collection (drop AZ/BE/OI/OB)
ALLOWED_LABELS = frozenset(MAGNET_PRIORITY.keys())


def _num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return float(default)
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _merge_pts() -> float:
    try:
        from gann.m1_setup_engine import MERGE_PTS
        return float(MERGE_PTS)
    except Exception:
        return 3.0


def _add(
    out: List[Dict[str, Any]],
    px: float,
    label: str,
    kind: str,
    role: str,
) -> None:
    if px <= 0 or label not in ALLOWED_LABELS:
        return
    merge = _merge_pts()
    # Only skip true duplicates of the same label (keep CPR_BC and W_BC both).
    if any(
        str(m.get("label") or "") == label and abs(_num(m.get("price")) - px) <= merge
        for m in out
    ):
        return
    out.append({
        "price": round(px, 2),
        "label": label,
        "kind": kind,
        "role": role,
        "priority": int(MAGNET_PRIORITY.get(label, 40)),
    })


def _mtf_current_cpr(cpr_rules: Dict[str, Any], which: str) -> Dict[str, Any]:
    """Pull day/week.current CPR from live mtf packet when nested cpr is missing."""
    mtf = cpr_rules.get("mtf") if isinstance(cpr_rules.get("mtf"), dict) else {}
    block = mtf.get(which) if isinstance(mtf.get(which), dict) else {}
    cur = block.get("current") if isinstance(block.get("current"), dict) else {}
    return cur if isinstance(cur, dict) else {}


def collect_whitelist_magnets(
    *,
    cpr_rules: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Daily+weekly CPR (P/TC/BC + S1–S4/R1–R4) and PDH/PDL/PWH/PWL only."""
    out: List[Dict[str, Any]] = []
    cpr_rules = cpr_rules if isinstance(cpr_rules, dict) else {}
    daily = cpr_rules.get("daily") if isinstance(cpr_rules.get("daily"), dict) else {}
    cpr = (
        cpr_rules.get("cpr")
        if isinstance(cpr_rules.get("cpr"), dict)
        else daily.get("cpr") if isinstance(daily.get("cpr"), dict) else daily
    )
    if not isinstance(cpr, dict) or not cpr:
        for key in ("s1", "r1", "pivot", "tc", "bc", "s3", "r3", "s4", "r4"):
            if _num(cpr_rules.get(key)) > 0:
                cpr = cpr_rules
                break
    if not isinstance(cpr, dict):
        cpr = {}
    # Live API often only has mtf.day.current with full r1–r3
    mtf_day = _mtf_current_cpr(cpr_rules, "day")
    if mtf_day:
        merged = dict(mtf_day)
        merged.update({k: v for k, v in cpr.items() if _num(v) > 0})
        cpr = merged
    try:
        from gann.cpr import ensure_r4_s4
        cpr = ensure_r4_s4(cpr)
    except Exception:
        pass

    structure = cpr_rules.get("structure") if isinstance(cpr_rules.get("structure"), dict) else {}
    key_levels = structure.get("key_levels") if isinstance(structure.get("key_levels"), dict) else {}

    daily_map = (
        ("pivot", "CPR_PIVOT", "MID"),
        ("tc", "CPR_TC", "RESIST"),
        ("bc", "CPR_BC", "SUPPORT"),
        ("s1", "CPR_S1", "SUPPORT"),
        ("s2", "CPR_S2", "SUPPORT"),
        ("s3", "CPR_S3", "SUPPORT"),
        ("s4", "CPR_S4", "SUPPORT"),
        ("r1", "CPR_R1", "RESIST"),
        ("r2", "CPR_R2", "RESIST"),
        ("r3", "CPR_R3", "RESIST"),
        ("r4", "CPR_R4", "RESIST"),
    )
    for key, label, role in daily_map:
        _add(out, _num(cpr.get(key)), label, "CPR", role)

    name_map = {
        "S1": ("CPR_S1", "SUPPORT"),
        "S2": ("CPR_S2", "SUPPORT"),
        "S3": ("CPR_S3", "SUPPORT"),
        "S4": ("CPR_S4", "SUPPORT"),
        "R1": ("CPR_R1", "RESIST"),
        "R2": ("CPR_R2", "RESIST"),
        "R3": ("CPR_R3", "RESIST"),
        "R4": ("CPR_R4", "RESIST"),
        "P": ("CPR_PIVOT", "MID"),
        "TC": ("CPR_TC", "RESIST"),
        "BC": ("CPR_BC", "SUPPORT"),
        "wS1": ("W_S1", "SUPPORT"),
        "wS2": ("W_S2", "SUPPORT"),
        "wS3": ("W_S3", "SUPPORT"),
        "wR1": ("W_R1", "RESIST"),
        "wR2": ("W_R2", "RESIST"),
        "wR3": ("W_R3", "RESIST"),
        "wBC": ("W_BC", "SUPPORT"),
        "wTC": ("W_TC", "RESIST"),
        "wP": ("W_P", "MID"),
        "PDH": ("PDH", "RESIST"),
        "PDL": ("PDL", "SUPPORT"),
        "WH": ("PWH", "RESIST"),
        "WL": ("PWL", "SUPPORT"),
    }
    for name, (label, role) in name_map.items():
        kind = "DAY" if label in ("PDH", "PDL") else ("WEEKLY" if label.startswith(("W_", "PWH", "PWL")) else "CPR")
        _add(out, _num(key_levels.get(name)), label, kind, role)

    pdh = _num(
        cpr.get("source_high") or cpr.get("pdh")
        or cpr_rules.get("pdh") or cpr_rules.get("source_high")
        or key_levels.get("PDH")
    )
    pdl = _num(
        cpr.get("source_low") or cpr.get("pdl")
        or cpr_rules.get("pdl") or cpr_rules.get("source_low")
        or key_levels.get("PDL")
    )
    _add(out, pdh, "PDH", "DAY", "RESIST")
    _add(out, pdl, "PDL", "DAY", "SUPPORT")

    weekly = cpr_rules.get("weekly") if isinstance(cpr_rules.get("weekly"), dict) else {}
    weekly_cpr = cpr_rules.get("weekly_cpr") if isinstance(cpr_rules.get("weekly_cpr"), dict) else weekly
    if not isinstance(weekly_cpr, dict):
        weekly_cpr = {}
    mtf_week = _mtf_current_cpr(cpr_rules, "week")
    if mtf_week:
        merged_w = dict(mtf_week)
        merged_w.update({k: v for k, v in weekly_cpr.items() if _num(v) > 0})
        weekly_cpr = merged_w
    for key, label, role in (
        ("tc", "W_TC", "RESIST"),
        ("bc", "W_BC", "SUPPORT"),
        ("pivot", "W_P", "MID"),
        ("s1", "W_S1", "SUPPORT"),
        ("s2", "W_S2", "SUPPORT"),
        ("s3", "W_S3", "SUPPORT"),
        ("r1", "W_R1", "RESIST"),
        ("r2", "W_R2", "RESIST"),
        ("r3", "W_R3", "RESIST"),
        ("source_high", "PWH", "RESIST"),
        ("source_low", "PWL", "SUPPORT"),
        ("wh", "PWH", "RESIST"),
        ("wl", "PWL", "SUPPORT"),
        ("pwh", "PWH", "RESIST"),
        ("pwl", "PWL", "SUPPORT"),
    ):
        _add(out, _num(weekly_cpr.get(key)), label, "WEEKLY", role)

    out.sort(key=lambda m: (_num(m.get("price")), -int(m.get("priority") or 0)))
    return out


def filter_whitelist(magnets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop AZ/BE/OI/OB and normalize WH/WL → PWH/PWL."""
    out: List[Dict[str, Any]] = []
    for m in magnets or []:
        if not isinstance(m, dict):
            continue
        lab = str(m.get("label") or "")
        if lab in ("WH", "WL"):
            lab = "PWH" if lab == "WH" else "PWL"
        if lab in ("AZ_HIGH", "AZ_LOW", "AZ↑", "AZ↓", "BE_PLUS", "BE_MINUS"):
            continue
        if lab.startswith("OI_") or lab.startswith("OB_"):
            continue
        if lab not in ALLOWED_LABELS:
            continue
        row = dict(m)
        row["label"] = lab
        row["priority"] = int(MAGNET_PRIORITY.get(lab, row.get("priority") or 40))
        out.append(row)
    out.sort(key=lambda x: _num(x.get("price")))
    return out


def touch_band(spot: float, atr_1m: float = 0.0) -> float:
    px = max(_num(spot), 1.0)
    return max(5.0, px * 0.00035, _num(atr_1m) * 0.6)


# CPR / PD geometry — confluence + width modes (ATR-scaled)
GEOM_CONFLUENCE_K = float(os.environ.get("CPR_GEOM_CONFLUENCE_K", "0.5") or 0.5)
GEOM_WIDE_GAP_K = float(os.environ.get("CPR_GEOM_WIDE_GAP_K", "1.0") or 1.0)


def _magnet_price_by_label(magnets: List[Dict[str, Any]], label: str) -> float:
    want = str(label or "")
    for m in magnets or []:
        if str(m.get("label") or "") == want:
            return _num(m.get("price"))
    return 0.0


def score_session_geometry(
    magnets: List[Dict[str, Any]],
    *,
    width_class: str = "",
    atr_phase: str = "",
    atr_15m: float = 0.0,
) -> Dict[str, Any]:
    """Width + PDH/PDL vs R1/S1 geometry for HP confluence / extension / range."""
    atr = max(_num(atr_15m), 8.0)
    r1 = _magnet_price_by_label(magnets, "CPR_R1")
    s1 = _magnet_price_by_label(magnets, "CPR_S1")
    r2 = _magnet_price_by_label(magnets, "CPR_R2")
    s2 = _magnet_price_by_label(magnets, "CPR_S2")
    pdh = _magnet_price_by_label(magnets, "PDH")
    pdl = _magnet_price_by_label(magnets, "PDL")
    w = str(width_class or "").upper()
    ph = str(atr_phase or "")

    r1_pdh_gap = abs(r1 - pdh) if r1 > 0 and pdh > 0 else 0.0
    s1_pdl_gap = abs(s1 - pdl) if s1 > 0 and pdl > 0 else 0.0
    hp_r1_pdh = bool(r1 > 0 and pdh > 0 and r1_pdh_gap <= GEOM_CONFLUENCE_K * atr)
    hp_s1_pdl = bool(s1 > 0 and pdl > 0 and s1_pdl_gap <= GEOM_CONFLUENCE_K * atr)
    wide_gap_up = bool(r1 > 0 and pdh > 0 and r1_pdh_gap > GEOM_WIDE_GAP_K * atr)
    wide_gap_dn = bool(s1 > 0 and pdl > 0 and s1_pdl_gap > GEOM_WIDE_GAP_K * atr)

    if w == "NARROW":
        mode = "narrow_ext"
    elif wide_gap_up or wide_gap_dn:
        mode = "range_tight"
    else:
        mode = "band_cpr_pd"

    hp = False
    if mode == "narrow_ext" and ("Contract" in ph or ph == "Contraction"):
        hp = True
    if mode == "band_cpr_pd" and (hp_r1_pdh or hp_s1_pdl):
        hp = True
    if mode == "range_tight" and ("Expand" in ph or ph == "Expansion"):
        hp = True
    if hp_r1_pdh or hp_s1_pdl:
        hp = True

    tag = {
        "narrow_ext": "narrow→R2/S2",
        "range_tight": "range-tight",
        "band_cpr_pd": "R1≈PDH/S1≈PDL" if (hp_r1_pdh or hp_s1_pdl) else "CPR–PD band",
    }.get(mode, mode)
    if hp:
        tag = f"HP {tag}"

    return {
        "mode": mode,
        "tag": tag,
        "hp": hp,
        "hp_r1_pdh": hp_r1_pdh,
        "hp_s1_pdl": hp_s1_pdl,
        "wide_gap_up": wide_gap_up,
        "wide_gap_dn": wide_gap_dn,
        "r1_pdh_gap": round(r1_pdh_gap, 2),
        "s1_pdl_gap": round(s1_pdl_gap, 2),
        "atr": round(atr, 2),
        "width_class": w or None,
        "atr_phase": ph or None,
        "r1": r1 or None,
        "s1": s1 or None,
        "r2": r2 or None,
        "s2": s2 or None,
        "pdh": pdh or None,
        "pdl": pdl or None,
    }


def apply_geometry_priority(
    magnets: List[Dict[str, Any]],
    geometry: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Boost R1≈PDH / S1≈PDL (HP) and R2/S2 on narrow extension days."""
    geo = geometry if isinstance(geometry, dict) else {}
    mode = str(geo.get("mode") or "")
    out: List[Dict[str, Any]] = []
    for m in magnets or []:
        row = dict(m)
        lab = str(row.get("label") or "")
        pri = int(row.get("priority") or MAGNET_PRIORITY.get(lab, 40))
        tag = ""
        if geo.get("hp_r1_pdh") and lab in ("CPR_R1", "PDH"):
            pri += 25
            tag = "hp_confluence"
        if geo.get("hp_s1_pdl") and lab in ("CPR_S1", "PDL"):
            pri += 25
            tag = "hp_confluence"
        if mode == "narrow_ext" and lab in ("CPR_R2", "CPR_S2"):
            pri += 15
            tag = tag or "next_ext"
        if mode == "range_tight" and lab in ("CPR_R1", "PDH", "CPR_S1", "PDL"):
            pri += 10
            tag = tag or "range_edge"
        row["priority"] = pri
        if tag:
            row["geometry"] = tag
        out.append(row)
    return out


def _find_magnet(magnets: List[Dict[str, Any]], label: str) -> Optional[Dict[str, Any]]:
    want = str(label or "")
    for m in magnets or []:
        if str(m.get("label") or "") == want and _num(m.get("price")) > 0:
            return dict(m)
    return None


def prefer_geometry_neighbors(
    up: Optional[Dict[str, Any]],
    down: Optional[Dict[str, Any]],
    magnets: List[Dict[str, Any]],
    geometry: Optional[Dict[str, Any]],
    *,
    entry: float = 0.0,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Narrow → R2/S2; Normal/Wide band → R1/PDH or S1/PDL; range → nearer PD/R1 edge."""
    geo = geometry if isinstance(geometry, dict) else {}
    mode = str(geo.get("mode") or "")
    px = _num(entry)
    up_out, down_out = up, down

    def _above(lab: str) -> Optional[Dict[str, Any]]:
        m = _find_magnet(magnets, lab)
        if m and (px <= 0 or _num(m.get("price")) > px):
            return m
        return None

    def _below(lab: str) -> Optional[Dict[str, Any]]:
        m = _find_magnet(magnets, lab)
        if m and (px <= 0 or _num(m.get("price")) < px):
            return m
        return None

    if mode == "narrow_ext":
        up_out = _above("CPR_R2") or _above("CPR_R1") or up_out
        down_out = _below("CPR_S2") or _below("CPR_S1") or down_out
    elif mode == "range_tight":
        # Bounce path: prior magnets back into CPR (S2→S1→BC / R2→R1→TC)
        # Prefer farther of these that still gives ≥ INDEX_TARGET_MIN room when possible
        cands_up = [m for m in (
            _above("CPR_S1"), _above("CPR_BC"), _above("CPR_PIVOT"),
            _above("CPR_R1"), _above("PDH"),
        ) if m]
        cands_dn = [m for m in (
            _below("CPR_R1"), _below("CPR_TC"), _below("CPR_PIVOT"),
            _below("CPR_S1"), _below("PDL"),
        ) if m]
        if cands_up and px > 0:
            roomy = [m for m in cands_up if _num(m.get("price")) - px >= INDEX_TARGET_MIN]
            up_out = min(roomy or cands_up, key=lambda m: _num(m.get("price")) - px)
        elif cands_up:
            up_out = cands_up[0]
        if cands_dn and px > 0:
            roomy = [m for m in cands_dn if px - _num(m.get("price")) >= INDEX_TARGET_MIN]
            down_out = min(roomy or cands_dn, key=lambda m: px - _num(m.get("price")))
        elif cands_dn:
            down_out = cands_dn[0]
    else:
        # band_cpr_pd — CPR zone ↔ R1&PDH / S1&PDL
        up_out = _above("PDH") or _above("CPR_R1") or up_out
        down_out = _below("PDL") or _below("CPR_S1") or down_out

    return up_out, down_out


def vwap_confirms_side(
    *,
    side: str,
    vwap_side: str = "",
    spot: float = 0.0,
    vwap: float = 0.0,
) -> Tuple[bool, str]:
    """Hard confirm replacing FVG: VWAP must agree with trade side when known."""
    side_u = str(side or "").upper()
    if side_u not in ("CE", "PE"):
        return False, "no side"
    vs = str(vwap_side or "").upper()
    if vs in ("CE", "PE"):
        if vs == side_u:
            return True, f"VWAP agrees {side_u}"
        return False, f"VWAP against ({vs})"
    vw = _num(vwap)
    sp = _num(spot)
    if vw <= 0 or sp <= 0:
        return False, "VWAP n/a"
    if side_u == "CE" and sp >= vw:
        return True, "spot>=VWAP"
    if side_u == "PE" and sp < vw:
        return True, "spot<VWAP"
    return False, "spot fights VWAP"


def pick_active_level(
    spot: float,
    magnets: List[Dict[str, Any]],
    *,
    atr_1m: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """Nearest whitelist level inside touch band; priority breaks ties."""
    px = _num(spot)
    if px <= 0:
        return None
    band = touch_band(px, atr_1m)
    cands: List[Tuple[float, int, Dict[str, Any]]] = []
    for m in magnets or []:
        price = _num(m.get("price"))
        if price <= 0:
            continue
        dist = abs(price - px)
        if dist <= band * 2.5:  # approach + at-L
            pri = int(m.get("priority") or MAGNET_PRIORITY.get(str(m.get("label") or ""), 40))
            cands.append((dist, -pri, m))
    if not cands:
        return None
    cands.sort(key=lambda t: (t[0], t[1]))
    return dict(cands[0][2])


def chase_max_pts() -> float:
    """Max index distance past L to still treat as already-through chase."""
    return max(INDEX_TARGET_MAX * 3.0, 120.0)


def pick_chase_level(
    spot: float,
    magnets: List[Dict[str, Any]],
    *,
    side: str,
    atr_1m: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """Nearest magnet already broken through in 15m side direction (within chase window).

    Used when spot has left the touch band but frozen still owns a CPR break.
    """
    side_u = str(side or "").upper()
    px = _num(spot)
    if px <= 0 or side_u not in ("CE", "PE"):
        return None
    max_dist = chase_max_pts()
    cands: List[Tuple[float, int, Dict[str, Any]]] = []
    for m in magnets or []:
        price = _num(m.get("price"))
        if price <= 0:
            continue
        dist = abs(px - price)
        if dist > max_dist:
            continue
        if not break_already_through(px, price, side_u, atr_1m=atr_1m):
            continue
        pri = int(m.get("priority") or MAGNET_PRIORITY.get(str(m.get("label") or ""), 40))
        cands.append((dist, -pri, m))
    if not cands:
        return None
    cands.sort(key=lambda t: (t[0], t[1]))
    out = dict(cands[0][2])
    out["chase"] = True
    return out


def neighbors(
    spot: float,
    magnets: List[Dict[str, Any]],
    *,
    active: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Next listed level above and below spot (prefer relative to active L price)."""
    px = _num(active.get("price") if active else spot) or _num(spot)
    above: Optional[Dict[str, Any]] = None
    below: Optional[Dict[str, Any]] = None
    best_up = 1e18
    best_dn = 1e18
    active_lab = str((active or {}).get("label") or "")
    active_px = _num((active or {}).get("price"))
    for m in magnets or []:
        price = _num(m.get("price"))
        if price <= 0:
            continue
        if active_px > 0 and abs(price - active_px) <= _merge_pts() and str(m.get("label") or "") == active_lab:
            continue
        if price > px and (price - px) < best_up:
            best_up = price - px
            above = dict(m)
        if price < px and (px - price) < best_dn:
            best_dn = px - price
            below = dict(m)
    return above, below


def phase_from_distance(
    spot: float,
    active: Optional[Dict[str, Any]],
    *,
    atr_1m: float = 0.0,
) -> str:
    if not active:
        return "IDLE"
    dist = abs(_num(spot) - _num(active.get("price")))
    band = touch_band(spot, atr_1m)
    if dist <= band:
        return "FORK_WATCH"
    if dist <= band * 2.5:
        return "APPROACH"
    return "IDLE"


def break_already_through(
    spot: float,
    level: float,
    side: str,
    *,
    atr_1m: float = 0.0,
) -> bool:
    """True when spot is clearly through L in break direction."""
    L = _num(level)
    px = _num(spot)
    if L <= 0 or px <= 0:
        return False
    buf = max(SL_BUFFER_PTS * 0.5, _num(atr_1m) * 0.15, 5.0)
    side_u = str(side or "").upper()
    if side_u == "CE":
        return px >= L + buf
    if side_u == "PE":
        return px <= L - buf
    return False


def flow_supports_side(
    *,
    side: str,
    oi: Optional[Dict[str, Any]] = None,
    order_flow: Optional[Dict[str, Any]] = None,
    cvd: Optional[Dict[str, Any]] = None,
    volume: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """OI / order-delta / volume confirm for bounce-or-break side.

    Requires at least one confirming vote. Thin data does NOT auto-pass.
    """
    side_u = str(side or "").upper()
    if side_u not in ("CE", "PE"):
        return False, "no_side"

    votes_for = 0
    votes_against = 0
    bits: List[str] = []

    oi = oi if isinstance(oi, dict) else {}
    # Common shapes: dominant, ce_oi_change, pe_oi_change, bias
    dom = str(oi.get("dominant") or oi.get("bias") or oi.get("flow") or "").upper()
    ce_ch = _num(oi.get("ce_oi_change") or oi.get("ce_change"))
    pe_ch = _num(oi.get("pe_oi_change") or oi.get("pe_change"))
    if dom in ("CE", "PE", "CALL", "PUT"):
        dom_side = "CE" if dom in ("CE", "CALL") else "PE"
        if dom_side == side_u:
            votes_for += 1
            bits.append(f"oi:{dom_side}")
        else:
            votes_against += 1
            bits.append(f"oi_against:{dom_side}")
    elif ce_ch != 0 or pe_ch != 0:
        # PE buildup resists upside; CE buildup resists downside — simple heuristic
        if side_u == "CE" and pe_ch >= ce_ch:
            votes_for += 1
            bits.append("oi:pe_support")
        elif side_u == "PE" and ce_ch >= pe_ch:
            votes_for += 1
            bits.append("oi:ce_resist")
        elif side_u == "CE" and ce_ch > pe_ch * 1.25:
            votes_against += 1
            bits.append("oi:ce_buildup")
        elif side_u == "PE" and pe_ch > ce_ch * 1.25:
            votes_against += 1
            bits.append("oi:pe_buildup")

    oflow = order_flow if isinstance(order_flow, dict) else {}
    hint = str(
        oflow.get("side_hint")
        or oflow.get("bias")
        or oflow.get("flow_hint")
        or oflow.get("delta_bias")
        or oflow.get("side")
        or oflow.get("signal")
        or oflow.get("move")
        or ""
    ).upper()
    if (
        "BULL" in hint
        or "STACKED_BUY" in hint
        or hint in ("CE", "BUY", "UP", "LONG")
        or "BUY CE" in hint
    ):
        if side_u == "CE":
            votes_for += 1
            bits.append("delta:up")
        else:
            votes_against += 1
            bits.append("delta:up_against")
    elif (
        "BEAR" in hint
        or "STACKED_SELL" in hint
        or hint in ("PE", "SELL", "DOWN", "SHORT")
        or "BUY PE" in hint
    ):
        if side_u == "PE":
            votes_for += 1
            bits.append("delta:down")
        else:
            votes_against += 1
            bits.append("delta:down_against")

    vol = volume if isinstance(volume, dict) else {}
    if vol:
        spike = bool(vol.get("spike") or vol.get("ok"))
        ratio = _num(vol.get("ratio") or vol.get("volume_ratio"))
        vol_side = str(vol.get("side") or vol.get("bias") or "").upper()
        vol_ok = spike or ratio >= 1.2
        if vol_ok:
            if vol_side in ("", "ANY", "BOTH") or vol_side == side_u or (
                side_u == "CE" and ("BULL" in vol_side or vol_side in ("UP", "BUY"))
            ) or (
                side_u == "PE" and ("BEAR" in vol_side or vol_side in ("DOWN", "SELL"))
            ):
                votes_for += 1
                bits.append(f"vol:{ratio or 'spike'}")
            elif vol_side in ("CE", "PE") and vol_side != side_u:
                votes_against += 1
                bits.append(f"vol_against:{vol_side}")
            else:
                # Volume spike without opposing side — count as confirm
                votes_for += 1
                bits.append(f"vol:{ratio or 'spike'}")

    cvd = cvd if isinstance(cvd, dict) else {}
    if cvd:
        ok = cvd.get("ok")
        tag = str(cvd.get("tag") or cvd.get("reason") or "")
        if ok is True:
            votes_for += 1
            bits.append(f"cvd:{tag or 'ok'}")
        elif ok is False:
            votes_against += 1
            bits.append(f"cvd_fail:{tag or 'no'}")

    if votes_for == 0 and votes_against == 0:
        return False, "flow_thin_block (need OI / order-delta / volume)"
    if votes_for == 0:
        return False, "flow_no_confirm (" + ",".join(bits) + ")"
    if votes_against > votes_for:
        return False, "flow_against (" + ",".join(bits) + ")"
    return True, "flow_ok (" + ",".join(bits) + ")"


def side_from_15m_trend(trend_15m: str) -> str:
    """15m is the base: UP→CE, DOWN→PE, else empty (no trade)."""
    t = str(trend_15m or "").upper()
    if t == "UP":
        return "CE"
    if t == "DOWN":
        return "PE"
    return ""


def week_location_permission(
    cpr_rules: Optional[Dict[str, Any]] = None,
    *,
    spot: float = 0.0,
) -> Dict[str, Any]:
    """Weekly CPR location → prefer side + damp continuation when inside wCPR.

    ASC + ABOVE_wTC → prefer CE; DESC + BELOW_wBC → prefer PE;
    INSIDE_wCPR → damp continuation (block chase BREAK place_ok).
    """
    cr = cpr_rules if isinstance(cpr_rules, dict) else {}
    mtf = cr.get("mtf") if isinstance(cr.get("mtf"), dict) else {}
    week = mtf.get("week") if isinstance(mtf.get("week"), dict) else {}
    week_slope = str(week.get("slope") or "").upper()
    spot_vs = str(week.get("spot_vs_week") or "").upper()
    if not spot_vs or spot_vs == "UNAVAILABLE":
        cur = week.get("current") if isinstance(week.get("current"), dict) else {}
        tc = _num(cur.get("tc") or cur.get("TC"))
        bc = _num(cur.get("bc") or cur.get("BC"))
        px = _num(spot)
        if px > 0 and tc > 0 and bc > 0:
            if px > tc:
                spot_vs = "ABOVE_WTC"
            elif px < bc:
                spot_vs = "BELOW_WBC"
            else:
                spot_vs = "INSIDE_WCPR"
        else:
            spot_vs = "UNAVAILABLE"
    # Normalize spelling
    if spot_vs in ("ABOVE_WTC", "ABOVE_TC"):
        spot_vs = "ABOVE_wTC"
    elif spot_vs in ("BELOW_WBC", "BELOW_BC"):
        spot_vs = "BELOW_wBC"
    elif spot_vs in ("INSIDE_WCPR", "INSIDE_CPR"):
        spot_vs = "INSIDE_wCPR"

    prefer = ""
    damp = False
    if spot_vs == "ABOVE_wTC" and week_slope == "ASCENDING":
        prefer = "CE"
    elif spot_vs == "BELOW_wBC" and week_slope == "DESCENDING":
        prefer = "PE"
    elif spot_vs == "INSIDE_wCPR":
        damp = True
    # Mild preference from slope alone when location unavailable
    if not prefer and week_slope == "ASCENDING":
        prefer = "CE"
    elif not prefer and week_slope == "DESCENDING":
        prefer = "PE"

    slope_short = (
        "ASC" if week_slope == "ASCENDING" else
        "DESC" if week_slope == "DESCENDING" else
        (week_slope[:4] if week_slope else "—")
    )
    line = f"Week {slope_short}"
    if spot_vs and spot_vs != "UNAVAILABLE":
        line += f" · {spot_vs}"
    return {
        "spot_vs_week": spot_vs,
        "week_slope": week_slope or "OVERLAP",
        "prefer_side": prefer,
        "damp_continuation": damp,
        "week_line": line,
        "available": spot_vs != "UNAVAILABLE" or bool(week_slope),
    }


def allocate_regime_sides(
    cpr_rules: Optional[Dict[str, Any]] = None,
    *,
    spot: float = 0.0,
) -> Dict[str, Any]:
    """Daily+weekly CPR character → trend_side vs mean_reversion_side (sides flip with regime)."""
    cr = cpr_rules if isinstance(cpr_rules, dict) else {}
    mtf = cr.get("mtf") if isinstance(cr.get("mtf"), dict) else {}
    day = mtf.get("day") if isinstance(mtf.get("day"), dict) else {}
    week = mtf.get("week") if isinstance(mtf.get("week"), dict) else {}
    wloc = week_location_permission(cr, spot=spot)

    day_slope = str(day.get("slope") or "").upper()
    week_slope = str(week.get("slope") or wloc.get("week_slope") or "").upper()
    day_width = str(day.get("width") or cr.get("day_type") or "NORMAL").upper()
    week_width = str(week.get("width") or "NORMAL").upper()

    trend = str(
        day.get("permission_side")
        or week.get("permission_side")
        or ""
    ).upper()
    if trend not in ("CE", "PE"):
        if day_slope == "ASCENDING" or (day_slope not in ("DESCENDING",) and week_slope == "ASCENDING"):
            trend = "CE"
        elif day_slope == "DESCENDING" or week_slope == "DESCENDING":
            trend = "PE"
        else:
            trend = ""
    # Weekly location can reinforce prefer side when day is overlap
    if trend not in ("CE", "PE") and wloc.get("prefer_side") in ("CE", "PE"):
        trend = str(wloc["prefer_side"])
    mr = "PE" if trend == "CE" else ("CE" if trend == "PE" else "")
    return {
        "trend_side": trend,
        "mean_reversion_side": mr,
        "day_slope": day_slope or "OVERLAP",
        "week_slope": week_slope or "OVERLAP",
        "day_width": day_width if day_width in ("NARROW", "NORMAL", "WIDE") else "NORMAL",
        "week_width": week_width if week_width in ("NARROW", "NORMAL", "WIDE") else "NORMAL",
        "day_character": str(day.get("character") or ""),
        "week_bias": str(week.get("permission") or wloc.get("spot_vs_week") or ""),
        "spot_vs_week": wloc.get("spot_vs_week") or "",
        "week_prefer_side": wloc.get("prefer_side") or "",
        "damp_continuation": bool(wloc.get("damp_continuation")),
        "week_line": wloc.get("week_line") or "",
        "available": bool(trend),
    }


def _bar_vol(b: Dict[str, Any]) -> float:
    return _num(b.get("volume") or b.get("vol"))


def _median_vol(vals: List[float]) -> float:
    xs = sorted(v for v in vals if v > 0)
    if not xs:
        return 0.0
    return xs[len(xs) // 2]


def _fvg_min_height(atr_1m: float) -> float:
    return max(3.0, 0.35 * max(0.0, _num(atr_1m)))


def _fvg_break_linked(
    *,
    side: str,
    L: float,
    gap_lo: float,
    gap_hi: float,
    b: Dict[str, Any],
) -> bool:
    """Impulse B crosses L in direction, or gap sits beyond L in break direction."""
    if L <= 0:
        return True
    b_hi, b_lo = _num(b.get("high")), _num(b.get("low"))
    if side == "CE":
        # B spans through L (low at/below L, high above) or gap sits at/above L
        crosses = b_hi > L and b_lo <= L + 1e-6
        gap_beyond = gap_lo >= L - 1e-6
        return bool(crosses or gap_beyond)
    crosses = b_lo < L and b_hi >= L - 1e-6
    gap_beyond = gap_hi <= L + 1e-6
    return bool(crosses or gap_beyond)


def _fvg_mitigated(
    rows: List[Dict[str, Any]],
    *,
    form_idx: int,
    side: str,
    gap_lo: float,
    gap_hi: float,
) -> bool:
    """True if a later bar fully fills the gap (partial tag OK)."""
    for j in range(form_idx + 1, len(rows)):
        hi, lo = _num(rows[j].get("high")), _num(rows[j].get("low"))
        if side == "CE":
            if lo <= gap_lo + 1e-9:
                return True
        else:
            if hi >= gap_hi - 1e-9:
                return True
    return False


def _fvg_vol_ok(
    rows: List[Dict[str, Any]],
    *,
    b_idx: int,
) -> Tuple[bool, float, bool]:
    """Returns (ok, ratio, volume_present). Soft-pass when volume series missing."""
    vols = [_bar_vol(rows[k]) for k in range(max(0, b_idx - 10), b_idx)]
    b_vol = _bar_vol(rows[b_idx])
    present = b_vol > 0 and any(v > 0 for v in vols)
    if not present:
        return True, 0.0, False
    med = _median_vol(vols)
    if med <= 0:
        return True, 0.0, False
    ratio = b_vol / med
    return bool(ratio >= 1.2), round(ratio, 2), True


def scan_fvg_zone(
    bars: Optional[List[Dict[str, Any]]],
    *,
    direction: str = "",
    near_level: float = 0.0,
    max_dist: float = 80.0,
    atr_1m: float = 0.0,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Scan 1m FVGs with harden gates. Returns (best_valid, reject_code).

    reject_code: '' | none | too_small | not_on_break | needs_vol | filled
    """
    rows = [b for b in (bars or []) if _num(b.get("high")) > 0][-20:]
    if len(rows) < 3:
        return None, "none"
    d = str(direction or "").upper()
    L = _num(near_level)
    min_h = _fvg_min_height(atr_1m)
    best: Optional[Dict[str, Any]] = None
    last_reject = "none"

    for i in range(2, len(rows)):
        a, b, c = rows[i - 2], rows[i - 1], rows[i]
        a_hi, a_lo = _num(a.get("high")), _num(a.get("low"))
        c_hi, c_lo = _num(c.get("high")), _num(c.get("low"))
        bull = c_lo > a_hi
        bear = c_hi < a_lo
        if d in ("UP", "CE", "BULL") and not bull:
            continue
        if d in ("DOWN", "PE", "BEAR") and not bear:
            continue
        if d not in ("UP", "CE", "BULL", "DOWN", "PE", "BEAR", ""):
            continue
        if not bull and not bear:
            continue
        if bull:
            gap_lo, gap_hi = a_hi, c_lo
            side = "CE"
        else:
            gap_lo, gap_hi = c_hi, a_lo
            side = "PE"
        height = gap_hi - gap_lo
        mid = (gap_lo + gap_hi) / 2.0
        if L > 0 and abs(mid - L) > max_dist and abs(gap_lo - L) > max_dist and abs(gap_hi - L) > max_dist:
            continue
        if height < min_h:
            last_reject = "too_small"
            continue
        break_linked = _fvg_break_linked(side=side, L=L, gap_lo=gap_lo, gap_hi=gap_hi, b=b)
        if not break_linked:
            last_reject = "not_on_break"
            continue
        vol_ok, vol_ratio, _vol_present = _fvg_vol_ok(rows, b_idx=i - 1)
        if not vol_ok:
            last_reject = "needs_vol"
            continue
        if _fvg_mitigated(rows, form_idx=i, side=side, gap_lo=gap_lo, gap_hi=gap_hi):
            last_reject = "filled"
            continue
        best = {
            "side": side,
            "gap_low": round(gap_lo, 2),
            "gap_high": round(gap_hi, 2),
            "mid": round(mid, 2),
            "height": round(height, 2),
            "bars_ago": len(rows) - 1 - i,
            "impulse_mid": round((_num(b.get("high")) + _num(b.get("low"))) / 2.0, 2),
            "mitigated": False,
            "break_linked": True,
            "vol_ok": True,
            "vol_ratio": vol_ratio,
            "min_height": round(min_h, 2),
        }
        last_reject = ""
    return best, last_reject


def detect_fvg_zone(
    bars: Optional[List[Dict[str, Any]]],
    *,
    direction: str = "",
    near_level: float = 0.0,
    max_dist: float = 80.0,
    atr_1m: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """Latest valid 1m 3-candle FVG (unmitigated, break-linked, min height, B vol)."""
    best, _ = scan_fvg_zone(
        bars,
        direction=direction,
        near_level=near_level,
        max_dist=max_dist,
        atr_1m=atr_1m,
    )
    return best


def fvg_status_message(reject: str, *, lab: str, side: str) -> str:
    """Legacy helper — Magnet no longer gates on FVG; always VWAP wait copy."""
    _ = reject  # keep signature for callers/tests
    return f"Wait — {lab} needs VWAP agree for {side}"


def _resample_tf(bars: Optional[List[Dict[str, Any]]], minutes: int) -> List[Dict[str, Any]]:
    try:
        from gann.mtf_bias import _resample_candles
        return _resample_candles(list(bars or []), int(minutes))
    except Exception:
        return []


def ema_confirms_side(
    m15: Optional[Dict[str, Any]],
    *,
    side: str,
    spot: float,
) -> Tuple[bool, str]:
    """Legacy helper — EMA is soft-only now; always returns ok=True when data missing.

    Kept for tests/callers; prefer VWAP/OI conviction from cpr_desk.
    """
    m = m15 if isinstance(m15, dict) else {}
    side_u = str(side or "").upper()
    ema5 = _num(m.get("ema5"))
    ema12 = _num(m.get("ema12"))
    px = _num(spot)
    if ema5 <= 0 or px <= 0 or side_u not in ("CE", "PE"):
        return True, "EMA soft skip (unavailable)"
    band = max(8.0, abs(ema5 - ema12) * 0.35 if ema12 > 0 else 12.0)
    if side_u == "CE":
        if px >= ema5 - band:
            return True, f"EMA5 soft CE (spot {px:.0f} vs EMA5 {ema5:.0f})"
        return True, f"EMA5 soft against CE (spot {px:.0f} < EMA5 {ema5:.0f})"
    if px <= ema5 + band:
        return True, f"EMA5 soft PE (spot {px:.0f} vs EMA5 {ema5:.0f})"
    return True, f"EMA5 soft against PE (spot {px:.0f} > EMA5 {ema5:.0f})"


def _extract_desk_inputs(
    cpr_rules: Optional[Dict[str, Any]],
    *,
    spot: float,
    bars_1m: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Pull daily/weekly CPR + ATR bars + bias feeds from cpr_rules."""
    rules = cpr_rules if isinstance(cpr_rules, dict) else {}
    if isinstance(rules.get("cpr_desk"), dict) and rules["cpr_desk"].get("available"):
        return {"desk": rules["cpr_desk"], "built": False}

    mtf = rules.get("mtf") if isinstance(rules.get("mtf"), dict) else {}
    day = mtf.get("day") if isinstance(mtf.get("day"), dict) else {}
    week = mtf.get("week") if isinstance(mtf.get("week"), dict) else {}
    daily_cpr = day.get("current") if isinstance(day.get("current"), dict) else {}
    if not daily_cpr:
        daily = rules.get("daily") if isinstance(rules.get("daily"), dict) else {}
        daily_cpr = daily.get("cpr") if isinstance(daily.get("cpr"), dict) else (
            rules.get("cpr") if isinstance(rules.get("cpr"), dict) else daily
        )
    weekly_cpr = week.get("current") if isinstance(week.get("current"), dict) else {}
    prior = day.get("prior") if isinstance(day.get("prior"), dict) else {}

    daily_bars = rules.get("daily_bars") if isinstance(rules.get("daily_bars"), list) else []
    m15_bars = rules.get("m15_bars") if isinstance(rules.get("m15_bars"), list) else []
    m5_bars = rules.get("m5_bars") if isinstance(rules.get("m5_bars"), list) else []
    if not m15_bars and bars_1m:
        m15_bars = _resample_tf(bars_1m, 15)
    if not m5_bars and bars_1m:
        m5_bars = _resample_tf(bars_1m, 5)

    bias = rules.get("bias") if isinstance(rules.get("bias"), dict) else {}
    oc = rules.get("option_chain") if isinstance(rules.get("option_chain"), dict) else {}
    if not oc:
        oc = rules.get("oc_features") if isinstance(rules.get("oc_features"), dict) else {}

    room = _num(rules.get("cpr_room"))
    if room <= 0 and isinstance(daily_cpr, dict):
        tc, bc = _num(daily_cpr.get("tc")), _num(daily_cpr.get("bc"))
        r1, s1 = _num(daily_cpr.get("r1")), _num(daily_cpr.get("s1"))
        spot_n = _num(spot)
        if spot_n > 0:
            above = [p for p in (tc, r1) if p > spot_n]
            below = [p for p in (bc, s1) if 0 < p < spot_n]
            if above:
                room = min(above) - spot_n
            elif below:
                room = spot_n - max(below)

    try:
        from gann.cpr_desk import build_cpr_desk

        desk = build_cpr_desk(
            spot=_num(spot),
            daily_cpr=daily_cpr if isinstance(daily_cpr, dict) else {},
            weekly_cpr=weekly_cpr if isinstance(weekly_cpr, dict) else {},
            prior_daily_cpr=prior if isinstance(prior, dict) else {},
            day_slope=str(day.get("slope") or ""),
            week_slope=str(week.get("slope") or ""),
            daily_bars=daily_bars,
            m15_bars=m15_bars,
            m5_bars=m5_bars,
            session_high=_num(rules.get("session_high") or bias.get("session_high")),
            session_low=_num(rules.get("session_low") or bias.get("session_low")),
            delta=_num(rules.get("delta") or bias.get("delta"), 0.5),
            cpr_room=room,
            minutes_since_open=_num(rules.get("minutes_since_open"), 90.0),
            vwap=_num(rules.get("vwap") or bias.get("vwap")),
            max_pain=_num(oc.get("max_pain") or bias.get("max_pain")),
            oi_action=str(bias.get("oi_action") or ""),
            ce_oi_change=_num(oc.get("oi_buildup_ce") or bias.get("ce_oi_change")),
            pe_oi_change=_num(oc.get("oi_buildup_pe") or bias.get("pe_oi_change")),
            price_change=_num(bias.get("price_change") or rules.get("price_change")),
        )
    except Exception:
        desk = {"available": False}

    return {"desk": desk, "built": True, "m15_bars": m15_bars, "m5_bars": m5_bars}


def _apply_ema_target(
    ticket: Dict[str, Any],
    *,
    side: str,
    entry: float,
    m15: Optional[Dict[str, Any]],
    up: Optional[Dict[str, Any]],
    down: Optional[Dict[str, Any]],
    active: Dict[str, Any],
    leg: str,
) -> Dict[str, Any]:
    """Prefer 15m EMA target; clip to next magnet; MR fail-scalp can use mid prior span."""
    out = dict(ticket or {})
    if not out.get("ok"):
        return out
    side_u = str(side or "").upper()
    m = m15 if isinstance(m15, dict) else {}
    ema_tgt = _num(m.get("target_level"))
    ema_lab = str(m.get("target_label") or "EMA")
    entry_px = _num(entry) or _num(out.get("entry_index"))
    L = _num(active.get("price"))

    candidates: List[Tuple[float, str]] = []
    if side_u == "CE" and ema_tgt > entry_px:
        candidates.append((ema_tgt, ema_lab))
    if side_u == "PE" and ema_tgt > 0 and ema_tgt < entry_px:
        candidates.append((ema_tgt, ema_lab))

    nxt = up if side_u == "CE" else down
    nxt_px = _num((nxt or {}).get("price"))
    if side_u == "CE" and nxt_px > entry_px:
        candidates.append((nxt_px, str((nxt or {}).get("label") or "up")))
    if side_u == "PE" and 0 < nxt_px < entry_px:
        candidates.append((nxt_px, str((nxt or {}).get("label") or "down")))

    # Fail/scalp: ~45% of span from active L toward prior magnet (R3→R2 / S3→S2)
    if str(leg or "").upper() in ("MEAN_REVERSION", "MR", "FAIL"):
        prior = down if side_u == "PE" else up
        prior_px = _num((prior or {}).get("price"))
        if side_u == "PE" and L > 0 and 0 < prior_px < L:
            mid = round(L - (L - prior_px) * 0.45, 2)
            if mid < entry_px:
                candidates.append((mid, f"mid_{active.get('label')}_{(prior or {}).get('label')}"))
        if side_u == "CE" and L > 0 and prior_px > L:
            mid = round(L + (prior_px - L) * 0.45, 2)
            if mid > entry_px:
                candidates.append((mid, f"mid_{active.get('label')}_{(prior or {}).get('label')}"))

    if not candidates:
        return out
    # Nearest valid target in trade direction
    if side_u == "CE":
        candidates = [(p, lab) for p, lab in candidates if p > entry_px]
        candidates.sort(key=lambda t: t[0])
    else:
        candidates = [(p, lab) for p, lab in candidates if 0 < p < entry_px]
        candidates.sort(key=lambda t: -t[0])
    if not candidates:
        return out
    target, tgt_label = candidates[0]
    # Prefer EMA label when EMA is among the closest (±8 pts)
    for p, lab in candidates:
        if abs(p - target) <= 8.0 and "EMA" in str(lab).upper():
            target, tgt_label = p, lab
            break
    index_pts = abs(target - entry_px)
    d = abs(_num(out.get("delta"), 0.5)) or 0.5
    if index_pts < INDEX_TARGET_MIN:
        out["ok"] = False
        out["reason"] = f"no_index_room — {index_pts:.0f}pts (need {INDEX_TARGET_MIN:.0f})"
        out["target_index"] = None
        out["index_pts"] = round(index_pts, 2)
        return out
    out["target_index"] = round(target, 2)
    out["target_label"] = tgt_label
    out["index_pts"] = round(index_pts, 2)
    out["premium_target_pts"] = _clamp_premium_band(index_pts * d)
    out["ema_target"] = round(ema_tgt, 2) if ema_tgt > 0 else None
    return out


def _clamp_premium_to_cpr(
    *,
    premium_pts: float,
    entry_premium: float,
    side: str,
    premium_cpr: Optional[Dict[str, Any]],
) -> Tuple[float, str]:
    """If premium CPR next level is within 0.7–1.3× of delta-implied pts, prefer it."""
    if not isinstance(premium_cpr, dict) or entry_premium <= 0 or premium_pts <= 0:
        return round(premium_pts, 2), ""
    try:
        from gann.cpr import classify_price
    except Exception:
        return round(premium_pts, 2), ""
    ctx = classify_price(entry_premium, premium_cpr)
    if not ctx.get("available"):
        return round(premium_pts, 2), ""
    next_px = _num(ctx.get("next_price"))
    if next_px <= 0:
        return round(premium_pts, 2), ""
    dist = abs(next_px - entry_premium)
    if dist <= 0:
        return round(premium_pts, 2), ""
    lo, hi = premium_pts * 0.7, premium_pts * 1.3
    if lo <= dist <= hi:
        return round(dist, 2), str(ctx.get("next_level") or "prem_cpr")
    return round(premium_pts, 2), ""


def classify_1m_at_level(
    bars: List[Dict[str, Any]],
    *,
    level: float,
    atr_1m: float = 0.0,
) -> Dict[str, Any]:
    """HOLD (bounce), BREAK_UP, BREAK_DOWN, or WAIT from last closed 1m bar."""
    L = _num(level)
    if L <= 0 or len(bars) < 1:
        return {"decision": "WAIT", "side": "", "detail": "no_bars_or_level"}

    # Prefer last closed bar if last is still forming
    import time as _time
    now = _time.time()
    use = list(bars)
    try:
        from gann import m1_setup_engine as m1
        if use and m1._bar_time(use[-1]) > now - 50 and len(use) >= 2:
            use = use[:-1]
        b = use[-1]
    except Exception:
        b = bars[-1]

    o = _num(b.get("open"))
    h = _num(b.get("high"))
    l = _num(b.get("low"))
    c = _num(b.get("close"))
    buf = max(3.0, _num(atr_1m) * 0.12)

    # Break through
    if c > L + buf and (c - o) >= max((h - l) * 0.25, 0.5):
        return {"decision": "BREAK", "side": "CE", "detail": f"1m close {c:.1f} > L+buf {L + buf:.1f}"}
    if c < L - buf and (o - c) >= max((h - l) * 0.25, 0.5):
        return {"decision": "BREAK", "side": "PE", "detail": f"1m close {c:.1f} < L-buf {L - buf:.1f}"}

    # Hold / bounce: wick through L, close back
    if l < L - buf * 0.5 and c > L + buf * 0.25:
        return {"decision": "HOLD", "side": "CE", "detail": f"1m wick below L close {c:.1f} back above"}
    if h > L + buf * 0.5 and c < L - buf * 0.25:
        return {"decision": "HOLD", "side": "PE", "detail": f"1m wick above L close {c:.1f} back below"}

    return {"decision": "WAIT", "side": "", "detail": "1m chop at L"}


def size_target_sl(
    *,
    side: str,
    entry_index: float,
    active: Dict[str, Any],
    up: Optional[Dict[str, Any]],
    down: Optional[Dict[str, Any]],
    path: str,
    delta: float = 0.5,
    entry_premium: float = 0.0,
    premium_cpr: Optional[Dict[str, Any]] = None,
    sl_pad: float = 0.0,
    premium_target_cap: float = 0.0,
) -> Dict[str, Any]:
    """Index target toward next liquidity magnet; mandate ≥40 idx / premium [20,25].

    Short neighbor (<40) → ok=False (WAIT). Never invent thin 12–15pt tickets.
    premium_target_cap ignored when below PREMIUM_TARGET_PTS (no soft 15 caps).
    """
    side_u = str(side or "").upper()
    L = _num(active.get("price")) if isinstance(active, dict) else 0.0
    entry = _num(entry_index) or L
    path_u = str(path or "").upper()
    d = abs(_num(delta, 0.5)) or 0.5
    pad = _num(sl_pad) if _num(sl_pad) > 0 else SL_BUFFER_PTS
    nxt: Optional[Dict[str, Any]] = None

    def _fail(reason: str, *, nxt_lab: str = "") -> Dict[str, Any]:
        return {
            "ok": False,
            "reason": reason,
            "entry_index": round(entry, 2),
            "target_index": None,
            "sl_index": None,
            "index_pts": 0,
            "index_sl_pts": 0,
            "premium_target_pts": PREMIUM_TARGET_PTS,
            "premium_sl_pts": 0,
            "delta": round(d, 4),
            "target_label": "",
            "active_label": str((active or {}).get("label") or "") if isinstance(active, dict) else "",
            "active_price": L,
            "next_label": nxt_lab,
            "sl_pad": round(pad, 2),
        }

    if side_u == "CE":
        nxt = up
        raw_tgt = _num((nxt or {}).get("price"))
        nxt_lab = str((nxt or {}).get("label") or "")
        if raw_tgt <= entry:
            # No magnet above — use mandate slice only if we invent room
            target = round(entry + INDEX_TARGET_PTS, 2)
            tgt_label = f"+{INDEX_TARGET_PTS:.0f}pts"
            dist = INDEX_TARGET_PTS
        else:
            dist = raw_tgt - entry
            if dist < INDEX_TARGET_MIN:
                return _fail(
                    f"no_index_room — {nxt_lab or 'up'} only {dist:.0f}pts (need {INDEX_TARGET_MIN:.0f})",
                    nxt_lab=nxt_lab,
                )
            if dist > INDEX_TARGET_MAX:
                target = round(entry + INDEX_TARGET_PTS, 2)
                tgt_label = f"+{INDEX_TARGET_PTS:.0f}pts"
            else:
                target = raw_tgt
                tgt_label = nxt_lab or f"+{dist:.0f}"
        sl = round(min(L, entry) - pad, 2) if L > 0 else round(entry - pad, 2)
        if path_u == "BREAK" and L > 0:
            sl = round(L - pad, 2)
    elif side_u == "PE":
        nxt = down
        raw_tgt = _num((nxt or {}).get("price"))
        nxt_lab = str((nxt or {}).get("label") or "")
        if raw_tgt <= 0 or raw_tgt >= entry:
            target = round(entry - INDEX_TARGET_PTS, 2)
            tgt_label = f"-{INDEX_TARGET_PTS:.0f}pts"
            dist = INDEX_TARGET_PTS
        else:
            dist = entry - raw_tgt
            if dist < INDEX_TARGET_MIN:
                return _fail(
                    f"no_index_room — {nxt_lab or 'down'} only {dist:.0f}pts (need {INDEX_TARGET_MIN:.0f})",
                    nxt_lab=nxt_lab,
                )
            if dist > INDEX_TARGET_MAX:
                target = round(entry - INDEX_TARGET_PTS, 2)
                tgt_label = f"-{INDEX_TARGET_PTS:.0f}pts"
            else:
                target = raw_tgt
                tgt_label = nxt_lab or f"-{dist:.0f}"
        sl = round(max(L, entry) + pad, 2) if L > 0 else round(entry + pad, 2)
        if path_u == "BREAK" and L > 0:
            sl = round(L + pad, 2)
    else:
        return _fail("no side")

    index_pts = abs(target - entry)
    if index_pts < INDEX_TARGET_MIN:
        return _fail(f"no_index_room — {index_pts:.0f}pts (need {INDEX_TARGET_MIN:.0f})")

    index_sl_pts = abs(entry - sl)
    prem_tgt = _clamp_premium_band(index_pts * d)
    prem_sl = round(max(3.0, index_sl_pts * d), 2)
    cpr_tag = ""
    if _num(entry_premium) > 0 and isinstance(premium_cpr, dict):
        prem_tgt, cpr_tag = _clamp_premium_to_cpr(
            premium_pts=prem_tgt,
            entry_premium=_num(entry_premium),
            side=side_u,
            premium_cpr=premium_cpr,
        )
        prem_tgt = _clamp_premium_band(prem_tgt)
    # Only honor cap when it still meets the mandate floor (kill soft 15)
    if _num(premium_target_cap) >= PREMIUM_TARGET_PTS:
        prem_tgt = min(prem_tgt, _num(premium_target_cap))
        prem_tgt = _clamp_premium_band(prem_tgt)
    return {
        "ok": True,
        "reason": "ok",
        "entry_index": round(entry, 2),
        "target_index": target,
        "sl_index": sl,
        "index_pts": round(index_pts, 2),
        "index_sl_pts": round(index_sl_pts, 2),
        "premium_target_pts": prem_tgt,
        "premium_sl_pts": prem_sl,
        "delta": round(d, 4),
        "premium_cpr_tag": cpr_tag,
        "target_label": tgt_label,
        "active_label": str((active or {}).get("label") or "") if isinstance(active, dict) else "",
        "active_price": L,
        "next_label": str((nxt or {}).get("label") or "") if side_u in ("CE", "PE") else "",
        "sl_pad": round(pad, 2),
    }


def evaluate_lifecycle(
    *,
    spot: float,
    candles_1m: Optional[List[Dict[str, Any]]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
    magnets: Optional[List[Dict[str, Any]]] = None,
    atr_1m: float = 0.0,
    oi: Optional[Dict[str, Any]] = None,
    order_flow: Optional[Dict[str, Any]] = None,
    cvd: Optional[Dict[str, Any]] = None,
    volume: Optional[Dict[str, Any]] = None,
    trend_15m: str = "",
    m15: Optional[Dict[str, Any]] = None,
    open_position: bool = False,
    delta: float = 0.5,
    entry_premium: float = 0.0,
    premium_cpr: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Full lifecycle snapshot for cockpit + place gate.

    Regime (daily/weekly CPR) allocates trend vs mean-reversion sides.
    Magnet place_ok: active magnet + 1m HOLD/BREAK + **VWAP agree** + flow + desk eligibility.
    Soft bias = VWAP/OI/max pain (no EMA hard gate). Playbooks: Magnet / Breakout / Rejection.
    """
    mags = filter_whitelist(magnets) if magnets else collect_whitelist_magnets(cpr_rules=cpr_rules)
    bars = list(candles_1m or [])
    desk_pack = _extract_desk_inputs(cpr_rules, spot=_num(spot), bars_1m=bars)
    desk = desk_pack.get("desk") if isinstance(desk_pack.get("desk"), dict) else {}
    m5_bars = desk_pack.get("m5_bars") if isinstance(desk_pack.get("m5_bars"), list) else _resample_tf(bars, 5)
    m15_bars = desk_pack.get("m15_bars") if isinstance(desk_pack.get("m15_bars"), list) else _resample_tf(bars, 15)

    regime = allocate_regime_sides(cpr_rules, spot=_num(spot))
    # Desk prefer / damp overrides coarse week damp when available
    if desk.get("prefer_side") in ("CE", "PE"):
        regime = dict(regime)
        regime["week_prefer_side"] = desk.get("prefer_side")
        if desk.get("damp_chase"):
            regime["damp_continuation"] = True
    trend_side = str(regime.get("trend_side") or desk.get("prefer_side") or "")
    mr_side = str(regime.get("mean_reversion_side") or "")
    damp_cont = bool(regime.get("damp_continuation") or desk.get("damp_chase"))

    m15_pkt: Dict[str, Any] = dict(m15) if isinstance(m15, dict) else {}
    if not m15_pkt and bars:
        try:
            from gann.frozen_rulebook import classify_m15_trend
            m15_pkt = classify_m15_trend(bars)
        except Exception:
            m15_pkt = {}
    t15 = str(trend_15m or m15_pkt.get("trend") or "").upper()
    ema_side = side_from_15m_trend(t15)
    conv = desk.get("conviction") if isinstance(desk.get("conviction"), dict) else {}
    vwap_side = str(conv.get("vwap_side") or "")
    vwap_px = _num(conv.get("vwap"))
    if vwap_px <= 0 and isinstance(cpr_rules, dict):
        vwap_px = _num(cpr_rules.get("vwap"))
    # Chase / approach base: desk prefer → regime → VWAP → 15m structure
    base_side = trend_side or (vwap_side if vwap_side in ("CE", "PE") else "") or ema_side
    playbook = str(desk.get("playbook") or "Magnet")
    elig = desk.get("premium_eligibility") if isinstance(desk.get("premium_eligibility"), dict) else {}
    sl_pad = _num(desk.get("sl_pad_index"))

    daily_desk = desk.get("daily") if isinstance(desk.get("daily"), dict) else {}
    atr_day = desk.get("atr_day") if isinstance(desk.get("atr_day"), dict) else {}
    atr_15 = desk.get("atr_15m") if isinstance(desk.get("atr_15m"), dict) else {}
    atr_15_px = _num(atr_15.get("atr")) or max(_num(atr_1m) * 3.0, 12.0)
    _phase_raw = str(
        atr_day.get("phase")
        or daily_desk.get("phase")
        or daily_desk.get("atr_phase")
        or ""
    )
    # atr_phase label may be "Stable 1.00x" — keep leading word
    atr_phase_token = _phase_raw.split()[0] if _phase_raw else ""
    geometry = score_session_geometry(
        mags,
        width_class=str(desk.get("width_class") or daily_desk.get("width_class") or ""),
        atr_phase=atr_phase_token,
        atr_15m=atr_15_px,
    )
    mags = apply_geometry_priority(mags, geometry)

    active = pick_active_level(spot, mags, atr_1m=atr_1m)
    chase = False
    if not active and base_side:
        active = pick_chase_level(spot, mags, side=base_side, atr_1m=atr_1m)
        chase = bool(active and active.get("chase"))
    if active:
        active = dict(active)
        kind = str(active.get("kind") or "").upper()
        if kind == "WEEKLY" or str(active.get("label") or "").startswith(("W_", "PWH", "PWL")):
            active["tag"] = "WEEKLY"
            active["kind"] = "WEEKLY"
    phase = phase_from_distance(spot, active, atr_1m=atr_1m)
    if chase and active:
        phase = "FORK_WATCH"
    up, down = neighbors(spot, mags, active=active)
    up, down = prefer_geometry_neighbors(
        up, down, mags, geometry, entry=_num(spot) or _num((active or {}).get("price")),
    )
    # Weekly active → prefer next weekly magnet as target neighbor
    if active and active.get("tag") == "WEEKLY":
        side_hint = base_side or trend_side
        weekly_mags = [m for m in mags if str(m.get("kind") or "").upper() == "WEEKLY"
                       or str(m.get("label") or "").startswith(("W_", "PWH", "PWL"))]
        if side_hint == "CE" and weekly_mags:
            above = sorted(
                [m for m in weekly_mags if _num(m.get("price")) > _num(spot)],
                key=lambda m: _num(m.get("price")),
            )
            if above:
                up = above[0]
        elif side_hint == "PE" and weekly_mags:
            below = sorted(
                [m for m in weekly_mags if _num(m.get("price")) < _num(spot)],
                key=lambda m: -_num(m.get("price")),
            )
            if below:
                down = below[0]

    act_lab = str((active or {}).get("label") or "")
    week_line = str(regime.get("week_line") or "")
    if act_lab:
        week_line = f"{week_line} · L={act_lab}".strip(" ·") if week_line else f"L={act_lab}"

    empty = {
        "phase": phase if active else "IDLE",
        "active": active,
        "up_magnet": up,
        "down_magnet": down,
        "path": "",
        "side": "",
        "decision": "WAIT",
        "flow_ok": False,
        "flow_detail": "",
        "place_ok": False,
        "trend_15m": t15,
        "base_side": base_side,
        "regime": regime,
        "m15": {
            "ema5": m15_pkt.get("ema5"),
            "ema12": m15_pkt.get("ema12"),
            "trend": m15_pkt.get("trend") or t15,
            "target_level": m15_pkt.get("target_level"),
            "target_label": m15_pkt.get("target_label"),
        },
        "fvg": None,
        "fvg_reject": None,
        "leg": "",
        "status_line": "Wait — no nearby CPR/PD level" if not active else "Wait — approaching level",
        "trigger": "No nearby CPR/PD level" if not active else f"Approaching {active.get('label')}",
        "ticket": None,
        "magnets": mags,
        "chase": chase,
        "week_line": week_line,
        "damp_continuation": damp_cont,
        "cpr_desk": desk,
        "playbook": playbook,
        "premium_eligibility": elig,
        "conviction": conv,
        "session_geometry": geometry,
        "vwap_ok": None,
        "vwap_detail": "",
    }

    if open_position:
        empty["phase"] = "IN_TRADE"
        empty["trigger"] = "In trade — manage target / SL"
        empty["decision"] = "IN_TRADE"
        empty["status_line"] = "Manage — in trade to premium target / SL"
        return empty

    # Eligibility thin → wait (unless capped Relief path with target_cap > 0)
    if desk.get("available") and elig and not elig.get("ok") and _num(elig.get("target_premium_cap")) <= 0:
        empty["status_line"] = f"Waiting — {elig.get('reason') or 'vol too thin for ₹20'}"
        empty["trigger"] = empty["status_line"]
        empty["decision"] = "WAIT"
        return empty

    # Breakout / Rejection playbooks can arm without magnet APPROACH
    if playbook == "Breakout" and not open_position:
        try:
            from gann.cpr_desk import breakout_trigger
            daily_cpr = ((cpr_rules or {}).get("mtf") or {}).get("day", {}).get("current") or {}
            if not daily_cpr and isinstance(cpr_rules, dict):
                daily_cpr = (cpr_rules.get("cpr") or cpr_rules.get("daily") or {})
            ok_b, side_b, det_b = breakout_trigger(
                m15_bars=m15_bars,
                daily_cpr=daily_cpr if isinstance(daily_cpr, dict) else {},
                prefer_side=str(desk.get("prefer_side") or base_side or ""),
                m5_climax=desk.get("atr_5m") if isinstance(desk.get("atr_5m"), dict) else None,
            )
            if not ok_b:
                empty["status_line"] = str(desk.get("wait_why") or "Waiting — 15m close beyond TC/BC")
                empty["trigger"] = det_b or empty["status_line"]
                empty["decision"] = "WAIT"
                empty["side"] = side_b or ""
                return empty
            # Fall through to ticket with synthetic BREAK path at TC/BC
            if not active:
                lab = "TC" if side_b == "CE" else "BC"
                px = _num((daily_cpr or {}).get("tc" if side_b == "CE" else "bc"))
                if px > 0:
                    active = {"label": lab, "price": px, "kind": "CPR", "tag": "CPR"}
                    empty["active"] = active
            side = side_b
            path = "BREAK"
            decision = "BREAK"
            leg = "TREND"
            L = _num((active or {}).get("price"))
            fvg, fvg_reject = scan_fvg_zone(
                m5_bars or bars, direction=side, near_level=L, atr_1m=atr_1m,
            )
            flow_ok, flow_det = flow_supports_side(
                side=side, oi=oi, order_flow=order_flow, cvd=cvd, volume=volume,
            )
            ticket = size_target_sl(
                side=side, entry_index=spot, active=active or {}, up=up, down=down,
                path=path, delta=delta, entry_premium=entry_premium, premium_cpr=premium_cpr,
                sl_pad=sl_pad, premium_target_cap=_num(elig.get("target_premium_cap")),
            )
            mandate_ok, mandate_det = _ticket_meets_mandate(ticket)
            place_ok = bool(flow_ok and mandate_ok and elig.get("ok", True))
            if conv.get("damp") and place_ok and side != str(desk.get("prefer_side") or side):
                place_ok = False
            if place_ok:
                status = f"Start — BUY {side} (Breakout)"
            elif not mandate_ok:
                status = f"Waiting — {mandate_det}"
            elif not flow_ok:
                status = f"Waiting — {det_b}"
            else:
                status = str(desk.get("wait_why") or det_b)
            return {
                **empty,
                "phase": "ENTRY_CE" if place_ok and side == "CE" else (
                    "ENTRY_PE" if place_ok and side == "PE" else "FORK_WATCH"
                ),
                "path": path,
                "side": side,
                "leg": leg,
                "decision": decision,
                "flow_ok": flow_ok,
                "flow_detail": flow_det,
                "place_ok": place_ok,
                "fvg": fvg,
                "fvg_reject": fvg_reject or None,
                "status_line": status if place_ok else (
                    "Waiting — vol too thin for ₹20" if not elig.get("ok", True) else status
                ),
                "trigger": det_b,
                "ticket": ticket,
                "ema_detail": "EMA not used",
            }
        except Exception:
            pass

    if playbook == "Rejection" and not open_position:
        try:
            from gann.cpr_desk import rejection_trigger
            daily_cpr = ((cpr_rules or {}).get("mtf") or {}).get("day", {}).get("current") or {}
            if not daily_cpr and isinstance(cpr_rules, dict):
                daily_cpr = (cpr_rules.get("cpr") or cpr_rules.get("daily") or {})
            ok_r, side_r, det_r = rejection_trigger(
                spot=_num(spot),
                daily_cpr=daily_cpr if isinstance(daily_cpr, dict) else {},
                m5_climax=desk.get("atr_5m") if isinstance(desk.get("atr_5m"), dict) else None,
                prefer_side=str(desk.get("prefer_side") or ""),
            )
            if not ok_r:
                empty["status_line"] = str(desk.get("wait_why") or "Waiting — rejection at R1/S1")
                empty["trigger"] = det_r or empty["status_line"]
                empty["decision"] = "WAIT"
                return empty
            if not active:
                lab = "R1" if side_r == "PE" else "S1"
                px = _num((daily_cpr or {}).get("r1" if side_r == "PE" else "s1"))
                if px > 0:
                    active = {"label": lab, "price": px, "kind": "CPR", "tag": "CPR"}
                    empty["active"] = active
            side = side_r
            path = "HOLD"
            decision = "HOLD"
            leg = "MEAN_REVERSION"
            L = _num((active or {}).get("price"))
            flow_ok, flow_det = flow_supports_side(
                side=side, oi=oi, order_flow=order_flow, cvd=cvd, volume=volume,
            )
            ticket = size_target_sl(
                side=side, entry_index=spot, active=active or {}, up=up, down=down,
                path=path, delta=delta, entry_premium=entry_premium, premium_cpr=premium_cpr,
                sl_pad=sl_pad, premium_target_cap=_num(elig.get("target_premium_cap")),
            )
            mandate_ok, mandate_det = _ticket_meets_mandate(ticket)
            place_ok = bool(flow_ok and mandate_ok and elig.get("ok", True))
            if place_ok:
                status = f"Start — BUY {side} (Rejection)"
            elif not mandate_ok:
                status = f"Waiting — {mandate_det}"
            else:
                status = det_r
            return {
                **empty,
                "phase": "ENTRY_CE" if place_ok and side == "CE" else (
                    "ENTRY_PE" if place_ok and side == "PE" else "FORK_WATCH"
                ),
                "path": path,
                "side": side,
                "leg": leg,
                "decision": decision,
                "flow_ok": flow_ok,
                "flow_detail": flow_det,
                "place_ok": place_ok,
                "status_line": status,
                "trigger": det_r if place_ok else (mandate_det if not mandate_ok else det_r),
                "ticket": ticket,
                "ema_detail": "EMA not used",
            }
        except Exception:
            pass

    if not active:
        if desk.get("wait_why"):
            empty["status_line"] = str(desk.get("wait_why"))
            empty["trigger"] = empty["status_line"]
        return empty

    lab = str(active.get("label") or "L")
    L = _num(active.get("price"))
    up_lab = str((up or {}).get("label") or "up")
    dn_lab = str((down or {}).get("label") or "down")
    empty["regime"] = regime

    if not base_side and not mr_side:
        empty["phase"] = "FORK_WATCH" if phase != "APPROACH" else "APPROACH"
        empty["trigger"] = f"At {lab} — no CPR regime / 15m side yet"
        empty["status_line"] = "Wait — daily/weekly CPR side not set"
        empty["decision"] = "WAIT"
        return empty

    if phase == "APPROACH" and not chase:
        empty["phase"] = "APPROACH"
        empty["trigger"] = (
            f"Approaching {lab} @{L:.0f} — trend {trend_side or '—'} / MR {mr_side or '—'}"
        )
        empty["decision"] = "WAIT"
        empty["status_line"] = f"Wait — approaching {lab} (trend {trend_side or ema_side or '—'})"
        empty["side"] = ""
        return empty

    one = classify_1m_at_level(bars, level=L, atr_1m=atr_1m)
    decision = str(one.get("decision") or "WAIT").upper()
    path_side = str(one.get("side") or "").upper()
    path = decision if decision in ("HOLD", "BREAK") else ""

    # Chase: already through L in trend direction
    if decision == "WAIT" or chase:
        chase_side = trend_side or ema_side
        if chase_side == "CE" and break_already_through(spot, L, "CE", atr_1m=atr_1m):
            decision, path_side, path = "BREAK", "CE", "BREAK"
            one = {"decision": "BREAK", "side": "CE", "detail": "already through L (CE chase)"}
        elif chase_side == "PE" and break_already_through(spot, L, "PE", atr_1m=atr_1m):
            decision, path_side, path = "BREAK", "PE", "BREAK"
            one = {"decision": "BREAK", "side": "PE", "detail": "already through L (PE chase)"}

    if decision == "WAIT" or path_side not in ("CE", "PE"):
        empty["phase"] = "FORK_WATCH"
        empty["decision"] = "WAIT"
        empty["trigger"] = (
            f"At {lab} — wait 1m hold/break (trend {trend_side or '—'} / MR {mr_side or '—'}; "
            f"↑{up_lab} / ↓{dn_lab})"
        )
        empty["status_line"] = f"Wait — at {lab}, bounce or break + VWAP agree"
        empty["path"] = ""
        empty["side"] = ""
        return empty

    # Allow trend OR mean-reversion side (regime flip); refuse unknown third side
    allowed = {s for s in (trend_side, mr_side, ema_side) if s in ("CE", "PE")}
    if path_side not in allowed:
        empty["phase"] = "FORK_WATCH"
        empty["decision"] = "WAIT"
        empty["path"] = path
        empty["side"] = ""
        empty["trigger"] = (
            f"At {lab} — 1m {path} {path_side} not in regime "
            f"(trend {trend_side or '—'} / MR {mr_side or '—'})"
        )
        empty["status_line"] = f"Wait — regime blocks {path_side}"
        empty["detail"] = one.get("detail") or ""
        empty["bar_1m"] = one
        return empty

    side = path_side
    leg = "TREND" if side == trend_side else ("MEAN_REVERSION" if side == mr_side else "EMA")

    # Magnet confirm: VWAP agree (FVG no longer gates entry; keep telemetry null)
    empty["fvg"] = None
    empty["fvg_reject"] = None
    vwap_ok, vwap_det = vwap_confirms_side(
        side=side, vwap_side=vwap_side, spot=_num(spot), vwap=vwap_px,
    )
    empty["vwap_ok"] = vwap_ok
    empty["vwap_detail"] = vwap_det
    if not vwap_ok:
        empty["phase"] = "FORK_WATCH"
        empty["decision"] = "WAIT"
        empty["path"] = path
        empty["side"] = side
        empty["leg"] = leg
        empty["trigger"] = f"At {lab} — {side} {path} needs VWAP agree ({vwap_det})"
        empty["status_line"] = f"Wait — {side} needs VWAP agree at {lab}"
        empty["bar_1m"] = one
        return empty

    # Soft bias only — never hard-block place_ok on EMA
    _ema_ok, ema_det = ema_confirms_side(m15_pkt, side=side, spot=spot)

    vol = volume
    if vol is None and bars:
        try:
            from gann import m1_setup_engine as m1
            vol = m1.volume_spike(bars)
        except Exception:
            vol = None

    flow_ok, flow_det = flow_supports_side(
        side=side, oi=oi, order_flow=order_flow, cvd=cvd, volume=vol,
    )
    ticket = size_target_sl(
        side=side,
        entry_index=spot,
        active=active,
        up=up,
        down=down,
        path=path,
        delta=delta,
        entry_premium=entry_premium,
        premium_cpr=premium_cpr,
        sl_pad=sl_pad,
        premium_target_cap=_num(elig.get("target_premium_cap")),
    )
    # Prefer next magnet / structure — skip EMA target preference
    ticket = _apply_ema_target(
        ticket,
        side=side,
        entry=spot,
        m15={},  # do not prefer EMA targets
        up=up,
        down=down,
        active=active,
        leg=leg,
    )

    mandate_ok, mandate_det = _ticket_meets_mandate(ticket)
    place_ok = bool(flow_ok and mandate_ok)
    if place_ok and elig and not elig.get("ok") and _num(elig.get("target_premium_cap")) <= 0:
        place_ok = False
    # Soft conviction damp: only when weakly against prefer on chase BREAK
    prefer = str(desk.get("prefer_side") or regime.get("week_prefer_side") or "")
    if place_ok and conv.get("damp") and chase and path == "BREAK" and prefer in ("CE", "PE") and side != prefer:
        place_ok = False

    # Ranging / day-exhausted at S2/R2 extension — block all BREAK; HOLD only with mandate room
    geo_mode = str((geometry or {}).get("mode") or "")
    day_exhausted = bool(elig.get("day_exhausted") or desk.get("day_exhausted"))
    lab_u = str(lab or "").upper().replace("CPR_", "")
    at_ext = any(x in str(lab or "").upper() for x in _RANGE_EDGE_LABELS) or lab_u in (
        "S2", "S3", "R2", "R3", "PDL", "PDH",
    )
    range_block = bool(at_ext and (day_exhausted or geo_mode == "range_tight"))
    if place_ok and range_block and path == "BREAK":
        place_ok = False
        mandate_det = f"range at {lab} — no BREAK, need HOLD with 40+ room"

    prem = _num((ticket or {}).get("premium_target_pts"), PREMIUM_TARGET_PTS)
    nxt_lab = str((ticket or {}).get("next_label") or (ticket or {}).get("target_label") or "")
    leg_tag = "MR" if leg == "MEAN_REVERSION" else leg
    if path == "HOLD":
        trig = (
            f"{side} {leg_tag} hold at {lab} → {nxt_lab or ticket.get('target_label') or ''} "
            f"~{ticket.get('index_pts') or INDEX_TARGET_PTS:.0f} idx / ~{prem:.0f} prem"
        )
    else:
        trig = (
            f"{side} {leg_tag} break {lab} → {nxt_lab or ticket.get('target_label') or ''} "
            f"~{ticket.get('index_pts') or INDEX_TARGET_PTS:.0f} idx / ~{prem:.0f} prem"
        )

    if not flow_ok:
        trig = f"At {lab} — {side} VWAP ok but flow against ({flow_det})"
        place_ok = False
    elif not mandate_ok:
        trig = f"At {lab} — {mandate_det}"
        place_ok = False
    elif range_block and path == "BREAK":
        trig = f"At {lab} — {mandate_det}"

    # Inside weekly CPR / desk damp: damp continuation BREAK (chase or at-touch on range days)
    if place_ok and damp_cont and path == "BREAK" and leg == "TREND" and (chase or range_block):
        place_ok = False
        trig = f"At {lab} — continuation damped for {side}"
        week_line = f"{week_line} · damp CE chase" if side == "CE" else f"{week_line} · damp PE chase"

    if place_ok and prefer in ("CE", "PE") and chase and path == "BREAK" and side != prefer and leg == "TREND":
        place_ok = False
        trig = f"At {lab} — plan prefers {prefer}, blocks {side} chase"

    # Intraday status only — week CPR belongs in muted Week meta, never in wait why.
    if place_ok:
        status = f"Start — BUY {side} (Magnet)"
    elif not mandate_ok:
        nxt = nxt_lab or "next magnet"
        if "no_index_room" in mandate_det or "index room" in mandate_det:
            status = f"Waiting — need 40+ index room to {nxt}"
        elif "prem" in mandate_det:
            status = "Waiting — premium band 20–25"
        else:
            status = f"Waiting — {mandate_det}"
    elif range_block and path == "BREAK":
        status = f"Waiting — range at {lab}, need 40+ room"
    elif elig and not elig.get("ok") and _num(elig.get("target_premium_cap")) <= 0:
        status = f"Waiting — {elig.get('reason') or 'vol too thin for ₹20'}"
    elif damp_cont and path == "BREAK" and "damp" in str(trig or "").lower():
        status = "Wait — continuation damped"
    elif "prefers" in str(trig or "").lower() or "blocks" in str(trig or "").lower():
        status = f"Wait — bias blocks {side}"
    elif not flow_ok:
        status = f"Wait — {side} path, flow not confirmed"
    else:
        status = f"Wait — {side} path, confirm at level"

    fvg = None  # Magnet no longer requires FVG; keep key for lock/UI compat
    return {
        "phase": "ENTRY_CE" if place_ok and side == "CE" else (
            "ENTRY_PE" if place_ok and side == "PE" else "FORK_WATCH"
        ),
        "active": active,
        "up_magnet": up,
        "down_magnet": down,
        "path": path,
        "side": side,
        "leg": leg,
        "decision": decision,
        "detail": one.get("detail") or "",
        "flow_ok": flow_ok,
        "flow_detail": flow_det,
        "place_ok": place_ok,
        "trend_15m": t15,
        "base_side": base_side,
        "regime": regime,
        "m15": {
            "ema5": m15_pkt.get("ema5"),
            "ema12": m15_pkt.get("ema12"),
            "trend": m15_pkt.get("trend") or t15,
            "target_level": m15_pkt.get("target_level"),
            "target_label": m15_pkt.get("target_label"),
        },
        "fvg": fvg,
        "fvg_reject": None,
        "vwap_ok": vwap_ok,
        "vwap_detail": vwap_det,
        "ema_detail": ema_det,
        "status_line": status,
        "trigger": trig,
        "ticket": ticket,
        "magnets": mags,
        "bar_1m": one,
        "chase": chase,
        "week_line": week_line,
        "damp_continuation": damp_cont,
        "cpr_desk": desk,
        "playbook": playbook,
        "premium_eligibility": elig,
        "conviction": conv,
        "session_geometry": geometry,
    }


def plain_lifecycle_trigger(life: Optional[Dict[str, Any]]) -> str:
    if not isinstance(life, dict):
        return ""
    return str(life.get("trigger") or "")
