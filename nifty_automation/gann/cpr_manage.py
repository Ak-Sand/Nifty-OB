"""CPR-native post-entry manage / exit — no Gann trail.

Rules:
  - Target hit (next CPR magnet / EMA clip) → scale/flat (caller uses lot rules)
  - Magnet fail against side → exit / tighten
  - Entry FVG full mitigate against side → invalidate / exit or BE
  - After progress, trail SL to prior CPR magnet (index → premium via delta)
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from gann.level_lifecycle import _num, _fvg_mitigated


def _side_u(side: str) -> str:
    return str(side or "").upper()


def magnet_fail_against_side(
    *,
    side: str,
    spot: float,
    entry_magnet: Optional[Dict[str, Any]],
    atr_1m: float = 10.0,
) -> Tuple[bool, str]:
    """True when spot closes back through entry magnet against the trade."""
    m = entry_magnet if isinstance(entry_magnet, dict) else {}
    L = _num(m.get("price"))
    if L <= 0 or _num(spot) <= 0:
        return False, "no_magnet"
    buf = max(3.0, 0.35 * max(0.0, _num(atr_1m)))
    s = _side_u(side)
    lab = str(m.get("label") or "L")
    if s == "CE" and _num(spot) < L - buf:
        return True, f"magnet_fail {lab} CE (spot below)"
    if s == "PE" and _num(spot) > L + buf:
        return True, f"magnet_fail {lab} PE (spot above)"
    return False, "hold"


def fvg_invalidated(
    candles_1m: Optional[List[Dict[str, Any]]],
    *,
    side: str,
    fvg: Optional[Dict[str, Any]],
) -> Tuple[bool, str]:
    """True when entry FVG is fully mitigated against the trade side."""
    zone = fvg if isinstance(fvg, dict) else {}
    gap_lo = _num(zone.get("gap_lo") or zone.get("lo"))
    gap_hi = _num(zone.get("gap_hi") or zone.get("hi"))
    form_idx = int(zone.get("form_idx") or zone.get("b_idx") or -1)
    if gap_lo <= 0 or gap_hi <= 0:
        return False, "no_fvg"
    rows = list(candles_1m or [])
    if form_idx < 0:
        form_idx = max(0, len(rows) - 4)
    if _fvg_mitigated(rows, form_idx=form_idx, side=_side_u(side), gap_lo=gap_lo, gap_hi=gap_hi):
        return True, "fvg_mitigated"
    return False, "fvg_ok"


def prior_magnet(
    *,
    side: str,
    spot: float,
    magnets: Optional[List[Dict[str, Any]]],
    entry_magnet: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Nearest CPR/PD/weekly magnet behind the trade (trail floor on index)."""
    mags = [m for m in (magnets or []) if isinstance(m, dict) and _num(m.get("price")) > 0]
    if not mags:
        return None
    s = _side_u(side)
    entry_px = _num((entry_magnet or {}).get("price"))
    if s == "CE":
        behind = [
            m for m in mags
            if _num(m.get("price")) < _num(spot) - 1e-6
            and (entry_px <= 0 or _num(m.get("price")) <= entry_px + 1e-6)
        ]
        if not behind:
            behind = [m for m in mags if _num(m.get("price")) < _num(spot)]
        behind.sort(key=lambda m: -_num(m.get("price")))
        return behind[0] if behind else None
    behind = [
        m for m in mags
        if _num(m.get("price")) > _num(spot) + 1e-6
        and (entry_px <= 0 or _num(m.get("price")) >= entry_px - 1e-6)
    ]
    if not behind:
        behind = [m for m in mags if _num(m.get("price")) > _num(spot)]
    behind.sort(key=lambda m: _num(m.get("price")))
    return behind[0] if behind else None


def trail_sl_to_prior_magnet(
    *,
    side: str,
    spot: float,
    entry_premium: float,
    entry_index: float,
    delta: float,
    magnets: Optional[List[Dict[str, Any]]],
    entry_magnet: Optional[Dict[str, Any]] = None,
    current_sl: float = 0.0,
    be_buffer: float = 2.0,
    progress_pts: float = 0.0,
    min_progress_pts: float = 8.0,
) -> Dict[str, Any]:
    """After enough index progress, trail premium SL to prior CPR magnet mapping."""
    if _num(progress_pts) < _num(min_progress_pts):
        return {"trail_sl": None, "reason": "no_progress", "prior": None}
    prior = prior_magnet(side=side, spot=spot, magnets=magnets, entry_magnet=entry_magnet)
    if not prior:
        # Fallback: breakeven + buffer
        be = round(_num(entry_premium) + _num(be_buffer), 2)
        if _num(current_sl) > 0:
            be = max(be, _num(current_sl)) if _side_u(side) == "CE" else be
        return {"trail_sl": be, "reason": "be_fallback", "prior": None}
    d = max(0.15, min(0.85, _num(delta) if _num(delta) > 0 else 0.45))
    idx_give = abs(_num(entry_index) - _num(prior.get("price")))
    prem_give = round(idx_give * d, 2)
    trail = round(max(0.05, _num(entry_premium) - prem_give), 2)
    # Never loosen vs current SL for long premium
    if _num(current_sl) > 0:
        trail = max(trail, _num(current_sl))
    # Floor at BE once progressed
    trail = max(trail, round(_num(entry_premium) + _num(be_buffer), 2))
    return {
        "trail_sl": trail,
        "reason": f"trail_to_{prior.get('label')}",
        "prior": prior,
        "index_pts": round(idx_give, 2),
    }


def target_magnet_hit(
    *,
    side: str,
    spot: float,
    target_magnet: Optional[Dict[str, Any]],
    atr_1m: float = 10.0,
) -> Tuple[bool, str]:
    t = target_magnet if isinstance(target_magnet, dict) else {}
    T = _num(t.get("price"))
    if T <= 0:
        return False, "no_target"
    buf = max(2.0, 0.2 * max(0.0, _num(atr_1m)))
    s = _side_u(side)
    lab = str(t.get("label") or "T")
    if s == "CE" and _num(spot) >= T - buf:
        return True, f"target_hit {lab}"
    if s == "PE" and _num(spot) <= T + buf:
        return True, f"target_hit {lab}"
    return False, "seeking"


def evaluate_cpr_manage(
    *,
    side: str,
    spot: float,
    entry_index: float = 0.0,
    entry_premium: float = 0.0,
    premium_ltp: float = 0.0,
    delta: float = 0.45,
    atr_1m: float = 10.0,
    entry_magnet: Optional[Dict[str, Any]] = None,
    target_magnet: Optional[Dict[str, Any]] = None,
    magnets: Optional[List[Dict[str, Any]]] = None,
    candles_1m: Optional[List[Dict[str, Any]]] = None,
    fvg: Optional[Dict[str, Any]] = None,
    current_sl: float = 0.0,
    be_on_fvg_invalidate: bool = True,
) -> Dict[str, Any]:
    """CPR exit / trail advice.

    Never auto-flattens. Canonical premium SL on the stop engine is the only
    line that market-closes a trade. Magnet/FVG/target hits are advisory (or
    trail-tighten only) so a false PDH magnet_fail cannot steal the exit claim
    and block a real SL hit.
    """
    s = _side_u(side)
    out: Dict[str, Any] = {
        "action": "HOLD",
        "should_flatten": False,
        "should_scale": False,
        "advisory": False,
        "trail_sl": None,
        "reason": "hold",
        "detail": "",
        "engine": "cpr_pilot",
    }
    if s not in ("CE", "PE"):
        out["reason"] = "no_side"
        return out

    # Require a stamped entry magnet — never use an unrelated live active L.
    if not isinstance(entry_magnet, dict) or _num(entry_magnet.get("price")) <= 0:
        entry_magnet = None

    hit, hit_det = target_magnet_hit(
        side=s, spot=spot, target_magnet=target_magnet, atr_1m=atr_1m,
    )
    if hit:
        out["action"] = "EXIT_TARGET"
        out["should_flatten"] = False
        out["should_scale"] = True
        out["advisory"] = True
        out["reason"] = hit_det
        out["detail"] = hit_det
        return out

    fail, fail_det = magnet_fail_against_side(
        side=s, spot=spot, entry_magnet=entry_magnet, atr_1m=atr_1m,
    )
    if fail:
        # Tighten toward BE when premium still ≥ entry; never flatten here.
        out["action"] = "ADVISORY_MAGNET_FAIL"
        out["should_flatten"] = False
        out["advisory"] = True
        out["reason"] = fail_det
        out["detail"] = fail_det
        if _num(entry_premium) > 0 and _num(premium_ltp) >= _num(entry_premium):
            be = round(_num(entry_premium) + 1.0, 2)
            out["trail_sl"] = max(be, _num(current_sl)) if _num(current_sl) > 0 else be
            out["action"] = "TRAIL_BE_MAGNET_FAIL"
        return out

    inv, inv_det = fvg_invalidated(candles_1m, side=s, fvg=fvg)
    if inv:
        if be_on_fvg_invalidate and _num(entry_premium) > 0 and _num(premium_ltp) >= _num(entry_premium):
            be = round(_num(entry_premium) + 1.0, 2)
            out["action"] = "TRAIL_BE_FVG"
            out["trail_sl"] = max(be, _num(current_sl)) if _num(current_sl) > 0 else be
            out["reason"] = inv_det
            out["detail"] = "fvg_invalidate→BE"
            out["advisory"] = True
            return out
        out["action"] = "ADVISORY_FVG_INVALIDATE"
        out["should_flatten"] = False
        out["advisory"] = True
        out["reason"] = inv_det
        out["detail"] = inv_det
        return out

    progress = 0.0
    if _num(entry_index) > 0 and _num(spot) > 0:
        progress = (_num(spot) - _num(entry_index)) if s == "CE" else (_num(entry_index) - _num(spot))
    trail = trail_sl_to_prior_magnet(
        side=s,
        spot=spot,
        entry_premium=entry_premium,
        entry_index=entry_index or spot,
        delta=delta,
        magnets=magnets,
        entry_magnet=entry_magnet,
        current_sl=current_sl,
        progress_pts=progress,
    )
    if trail.get("trail_sl"):
        out["action"] = "TRAIL_CPR"
        out["trail_sl"] = trail["trail_sl"]
        out["reason"] = trail.get("reason") or "trail"
        out["detail"] = trail.get("reason") or ""
        out["prior_magnet"] = trail.get("prior")
        return out

    out["reason"] = "hold"
    return out
