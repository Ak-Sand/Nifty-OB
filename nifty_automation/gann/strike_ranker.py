"""WHERE engine: rank option strikes by target feasibility vs expected move.

Pure functions. No Gann. CPR/orchestrator supplies side (CE|PE).
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

# Trading calendar: 252 days * 375 minutes
_TRADING_MINUTES_PER_YEAR = 252.0 * 375.0

TARGET_BANDS = {
    "NIFTY": (20.0, 25.0),
    "BANKNIFTY": (20.0, 25.0),
    "SENSEX": (40.0, 50.0),
}

STRIKE_SCAN_RADIUS = 5
MIN_DELTA = 0.12
MAX_FEAS = 1.25
FIT_EASY = 0.55
FIT_OK = 0.85


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _norm_cdf(x: float) -> float:
    """Standard normal CDF via erf."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _leg(row: Dict[str, Any], side: str) -> Dict[str, Any]:
    side_u = (side or "CE").upper()
    if side_u == "CE":
        return (row or {}).get("ce") or (row or {}).get("CE") or {}
    return (row or {}).get("pe") or (row or {}).get("PE") or {}


def _ltp(leg: Dict[str, Any]) -> float:
    for key in ("last_price", "LTP", "ltp", "close"):
        px = _num((leg or {}).get(key))
        if px > 0:
            return px
    return 0.0


def _iv_decimal(leg: Dict[str, Any]) -> float:
    raw = _num((leg or {}).get("implied_volatility") or (leg or {}).get("iv"))
    if raw <= 0:
        return 0.0
    # Dhan often sends percent (12.5); accept either
    return raw / 100.0 if raw > 1.5 else raw


def _delta(leg: Dict[str, Any]) -> float:
    greeks = (leg or {}).get("greeks") or {}
    return _num(greeks.get("delta") if greeks else (leg or {}).get("delta"))


def _gamma(leg: Dict[str, Any]) -> float:
    greeks = (leg or {}).get("greeks") or {}
    return max(0.0, _num(greeks.get("gamma") if greeks else (leg or {}).get("gamma")))


def _spread_pct(leg: Dict[str, Any], mid: float) -> float:
    bid = _num((leg or {}).get("top_bid_price") or (leg or {}).get("bid"))
    ask = _num((leg or {}).get("top_ask_price") or (leg or {}).get("ask"))
    if bid <= 0 or ask <= 0 or mid <= 0 or ask < bid:
        return 0.0
    return (ask - bid) / mid


def target_band(symbol: str) -> Tuple[float, float]:
    return TARGET_BANDS.get(str(symbol or "").upper(), (20.0, 25.0))


def minutes_left_in_session(now_minutes_ist: Optional[float] = None) -> float:
    """Minutes from now until 15:30 IST. Caps at full session after open."""
    if now_minutes_ist is None:
        from datetime import datetime, timedelta, timezone

        ist = timezone(timedelta(hours=5, minutes=30))
        now = datetime.now(ist)
        now_minutes_ist = now.hour * 60 + now.minute + now.second / 60.0
    open_m = 9 * 60 + 15
    close_m = 15 * 60 + 30
    cur = float(now_minutes_ist)
    if cur < open_m:
        return float(close_m - open_m)
    if cur >= close_m:
        return 1.0  # floor so EM never zero mid-calc after close
    return max(1.0, float(close_m - cur))


def year_fraction_from_minutes(minutes: float) -> float:
    return max(1e-8, float(minutes) / _TRADING_MINUTES_PER_YEAR)


def expected_move_pts(
    spot: float,
    atm_iv: float,
    *,
    minutes_left: Optional[float] = None,
) -> Dict[str, Any]:
    """1σ expected underlying move for remaining session window."""
    spot = _num(spot)
    iv = _num(atm_iv)
    if iv > 1.5:
        iv = iv / 100.0
    mins = minutes_left if minutes_left is not None else minutes_left_in_session()
    t = year_fraction_from_minutes(mins)
    em = spot * iv * math.sqrt(t) if spot > 0 and iv > 0 else 0.0
    return {
        "points": round(em, 2),
        "spot": round(spot, 2),
        "atm_iv": round(iv, 6),
        "minutes_left": round(float(mins), 2),
        "t_year": round(t, 10),
        "range_low": round(spot - em, 2) if em > 0 else None,
        "range_high": round(spot + em, 2) if em > 0 else None,
        "method": "atm_iv_1sigma",
    }


def required_index_move(premium_gain: float, delta: float, gamma: float = 0.0) -> float:
    """Index points needed for option premium to rise by premium_gain."""
    g = _num(premium_gain)
    d = abs(_num(delta))
    gam = max(0.0, _num(gamma))
    if g <= 0:
        return 0.0
    d_eff = max(d, 0.05)
    if gam <= 1e-12:
        return g / d_eff
    # 0.5*Γ x^2 + |Δ| x - G = 0
    disc = d_eff * d_eff + 2.0 * gam * g
    if disc < 0:
        return g / d_eff
    return (-d_eff + math.sqrt(disc)) / gam


def fit_label(feas: float) -> str:
    if feas <= 0 or feas >= 99:
        return "Hard"
    if feas < FIT_EASY:
        return "Easy"
    if feas <= FIT_OK:
        return "OK"
    return "Hard"


def conf_label(p_before: float) -> str:
    if p_before >= 0.62:
        return "High"
    if p_before >= 0.48:
        return "Med"
    return "Low"


def _p_tail(req: float, em: float) -> float:
    if em <= 0:
        return 0.0
    z = req / em
    return max(0.0, min(1.0, 1.0 - _norm_cdf(z)))


def _score_row(
    *,
    p_before: float,
    feas: float,
    liq_score: float,
    spread_pct: float,
    dist_steps: float = 0.0,
) -> float:
    # Soft ATM preference — deep ITM (many steps away) must not dominate on liquidity alone
    dist_pen = min(18.0, max(0.0, _num(dist_steps)) * 2.5)
    return round(
        100.0 * p_before
        - 15.0 * feas
        + 10.0 * liq_score
        - 10.0 * min(spread_pct, 0.5) * 10.0
        - dist_pen,
        2,
    )


def _parse_oc(oc_data: Optional[Dict[str, Any]]) -> Dict[float, Dict[str, Any]]:
    out: Dict[float, Dict[str, Any]] = {}
    for key, row in (oc_data or {}).items():
        try:
            out[float(key)] = row or {}
        except (TypeError, ValueError):
            continue
    return out


def atm_iv_from_oc(
    oc_data: Optional[Dict[str, Any]],
    spot: float,
    strike_round: float,
    side: str = "CE",
) -> float:
    parsed = _parse_oc(oc_data)
    if not parsed or spot <= 0:
        return 0.0
    atm = round(spot / strike_round) * strike_round
    row = parsed.get(float(atm))
    if not row:
        nearest = min(parsed.keys(), key=lambda k: abs(k - atm))
        row = parsed.get(nearest)
    leg = _leg(row or {}, side)
    iv = _iv_decimal(leg)
    if iv > 0:
        return iv
    # fallback opposite leg
    other = _leg(row or {}, "PE" if side.upper() == "CE" else "CE")
    return _iv_decimal(other)


def rank_strikes(
    *,
    symbol: str,
    spot: float,
    side: str,
    oc_data: Optional[Dict[str, Any]] = None,
    strike_round: float = 50.0,
    minutes_left: Optional[float] = None,
    atm_iv: Optional[float] = None,
    limit: int = 3,
) -> Dict[str, Any]:
    """Rank ATM±5 strikes on one side for target band reachability."""
    side_u = (side or "").upper()
    sym = str(symbol or "").upper()
    spot = _num(spot)
    strike_round = _num(strike_round, 50.0) or 50.0
    lo_t, hi_t = target_band(sym)
    mid_t = (lo_t + hi_t) / 2.0
    sl_loss = 0.6 * mid_t

    empty = {
        "available": False,
        "side": side_u,
        "symbol": sym,
        "target_lo": lo_t,
        "target_hi": hi_t,
        "target_mid": mid_t,
        "sl_premium_loss": round(sl_loss, 2),
        "expected_move": {},
        "top": [],
        "candidates": [],
        "reason": "invalid_inputs",
    }
    if side_u not in ("CE", "PE") or spot <= 0:
        return empty

    parsed = _parse_oc(oc_data)
    if not parsed:
        empty["reason"] = "no_option_chain"
        return empty

    atm = round(spot / strike_round) * strike_round
    iv = _num(atm_iv) if atm_iv is not None else atm_iv_from_oc(oc_data, spot, strike_round, side_u)
    em_block = expected_move_pts(spot, iv, minutes_left=minutes_left)
    em = _num(em_block.get("points"))
    if em <= 0:
        empty["reason"] = "no_expected_move"
        empty["expected_move"] = em_block
        return empty

    # Liquidity normalization
    oi_vals: List[float] = []
    vol_vals: List[float] = []
    for off in range(-STRIKE_SCAN_RADIUS, STRIKE_SCAN_RADIUS + 1):
        k = atm + off * strike_round
        leg = _leg(parsed.get(float(k), {}), side_u)
        oi_vals.append(_num(leg.get("oi") or leg.get("OI")))
        vol_vals.append(_num(leg.get("volume")))
    max_oi = max(oi_vals) if oi_vals else 1.0
    max_vol = max(vol_vals) if vol_vals else 1.0
    max_oi = max(max_oi, 1.0)
    max_vol = max(max_vol, 1.0)

    candidates: List[Dict[str, Any]] = []
    for off in range(-STRIKE_SCAN_RADIUS, STRIKE_SCAN_RADIUS + 1):
        strike = round(atm + off * strike_round, 2)
        row = parsed.get(float(strike))
        if not row:
            # try int key
            row = parsed.get(float(int(strike)))
        if not row:
            continue
        leg = _leg(row, side_u)
        prem = _ltp(leg)
        delta = _delta(leg)
        abs_d = abs(delta)
        gamma = _gamma(leg)
        if prem <= 0 or abs_d < MIN_DELTA:
            continue

        req_mid = required_index_move(mid_t, abs_d, gamma)
        req_lo = required_index_move(lo_t, abs_d, gamma)
        req_hi = required_index_move(hi_t, abs_d, gamma)
        req_sl = required_index_move(sl_loss, abs_d, gamma)
        feas = req_mid / em if em > 0 else 99.0
        if feas > MAX_FEAS:
            continue

        p_lo = _p_tail(req_lo, em)
        p_hi = _p_tail(req_hi, em)
        p_mid = _p_tail(req_mid, em)
        p_sl = _p_tail(req_sl, em)
        p_before = p_mid / (p_mid + p_sl + 1e-9)

        oi = _num(leg.get("oi") or leg.get("OI"))
        vol = _num(leg.get("volume"))
        liq = 0.5 * (oi / max_oi) + 0.5 * (vol / max_vol)
        spread = _spread_pct(leg, prem)
        score = _score_row(
            p_before=p_before,
            feas=feas,
            liq_score=liq,
            spread_pct=spread,
            dist_steps=abs(strike - spot) / max(strike_round, 1.0),
        )
        fit = fit_label(feas)
        conf = conf_label(p_before)

        candidates.append({
            "strike": strike,
            "side": side_u,
            "premium": round(prem, 2),
            "delta": round(delta, 4),
            "gamma": round(gamma, 6),
            "iv": round(_iv_decimal(leg), 6),
            "oi": int(oi),
            "volume": int(vol),
            "spread_pct": round(spread, 4),
            "dist": round(abs(strike - spot), 2),
            "dist_ratio": round(abs(strike - spot) / em, 3),
            "required_move_mid": round(req_mid, 2),
            "required_move_lo": round(req_lo, 2),
            "required_move_hi": round(req_hi, 2),
            "required_move_sl": round(req_sl, 2),
            "feasibility": round(feas, 3),
            "fit": fit,
            "p_target_lo_est": round(p_lo, 3),
            "p_target_hi_est": round(p_hi, 3),
            "p_target_mid_est": round(p_mid, 3),
            "p_sl_est": round(p_sl, 3),
            "p_target_before_sl_est": round(p_before, 3),
            "confidence": conf,
            "score": score,
            "atm": atm,
        })

    candidates.sort(key=lambda r: (-r["score"], r["feasibility"], -r["oi"]))
    top = candidates[: max(1, int(limit))]
    return {
        "available": bool(top),
        "side": side_u,
        "symbol": sym,
        "atm": atm,
        "target_lo": lo_t,
        "target_hi": hi_t,
        "target_mid": mid_t,
        "sl_premium_loss": round(sl_loss, 2),
        "expected_move": em_block,
        "top": top,
        "candidates": candidates,
        "reason": "ok" if top else "no_viable_strikes",
        "estimates_disclaimer": "normal_tail_estimates_for_ranking_only",
    }
