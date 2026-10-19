"""Pricing-native ticket oracle — entry / target / SL from live premium + index runway.

Structure engines (m1 / magnets) decide *if* and *which side*.
This module decides *premium levels* via Δ/γ expansion (not Gann squares).

Soft tags (CHEAP / FAIR / RICH, thin_runway, low_rr) are advisory only unless
the caller promotes them.
"""

from __future__ import annotations

import math
import os
from typing import Any, Dict, List, Optional, Tuple


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return float(default)


def _env_str(name: str, default: str) -> str:
    return str(os.getenv(name, default) or default).strip()


def ticket_engine() -> str:
    """Legacy helper — prefer ACTIVE_SETUP_ENGINE via gann.engines.resolve_engine_name."""
    try:
        from gann.engines import resolve_engine_name

        return resolve_engine_name()
    except Exception:
        v = _env_str("TICKET_ENGINE", "").lower() or _env_str("ACTIVE_SETUP_ENGINE", "gann_square").lower()
        if v in ("pricing", "pricing_native", "px"):
            return "pricing_native"
        return "gann_square"


def min_expected_dp() -> float:
    return max(1.0, _env_float("PRICING_MIN_DP", 12.0))


def t1_frac() -> float:
    return min(0.95, max(0.35, _env_float("PRICING_T1_FRAC", 0.65)))


def min_rr() -> float:
    return max(0.3, _env_float("PRICING_MIN_RR", 0.8))


def slip_pts() -> float:
    return max(0.0, _env_float("PRICING_SLIP_PTS", 1.0))


def min_need_pts() -> float:
    """Minimum index runway (pts) before magnet distance is trusted alone."""
    return max(5.0, _env_float("PRICING_MIN_NEED_PTS", 20.0))


def hard_econ_gates() -> bool:
    """When True, thin_runway / low_rr make the ticket unavailable (not just soft)."""
    return _env_str("PRICING_HARD_ECON", "1").lower() in ("1", "true", "yes", "on")


def _num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return float(default)
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes_premium(
    *,
    spot: float,
    strike: float,
    iv: float,
    t_years: float,
    side: str,
    rate: float = 0.06,
) -> float:
    """European BS mid. iv is decimal (0.14 = 14%). Returns 0 if inputs invalid."""
    s, k = _num(spot), _num(strike)
    sigma = _num(iv)
    t = max(_num(t_years), 1e-6)
    if s <= 0 or k <= 0 or sigma <= 0:
        return 0.0
    # IV sometimes passed as percent
    if sigma > 1.5:
        sigma = sigma / 100.0
    r = _num(rate, 0.06)
    sqrt_t = math.sqrt(t)
    d1 = (math.log(s / k) + (r + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    side_u = str(side or "").upper()
    if side_u == "PE":
        return max(0.0, k * math.exp(-r * t) * _norm_cdf(-d2) - s * _norm_cdf(-d1))
    return max(0.0, s * _norm_cdf(d1) - k * math.exp(-r * t) * _norm_cdf(d2))


def expected_premium_move(
    *,
    need_pts: float,
    delta: float,
    gamma: float = 0.0,
) -> float:
    """Forward premium ΔP ≈ need×|Δ| + ½γ need² (index pts → premium pts)."""
    need = max(0.0, _num(need_pts))
    d = abs(_num(delta))
    if d < 0.05:
        d = 0.05
    g = max(0.0, _num(gamma))
    return round(need * d + 0.5 * g * need * need, 2)


def invalidation_index_pts(
    *,
    atr_1m: float = 0.0,
    magnet_buffer: float = 0.0,
    room_pts: float = 0.0,
) -> float:
    """Index give-back that invalidates thesis → maps to premium SL."""
    atr = max(0.0, _num(atr_1m))
    buf = max(0.0, _num(magnet_buffer))
    # Prefer explicit buffer, else ~1.5× ATR, floor 8 pts, cap by half room
    base = buf if buf > 0 else (1.5 * atr if atr > 0 else 12.0)
    base = max(8.0, base)
    room = _num(room_pts)
    if room > 0:
        base = min(base, max(8.0, room * 0.5))
    return round(base, 2)


def richness_tag(
    *,
    ltp: float,
    bid: float = 0.0,
    ask: float = 0.0,
    fair: float = 0.0,
) -> Tuple[str, float, str]:
    """Return (CHEAP|FAIR|RICH, score −1..+1, reason). Soft only."""
    px = _num(ltp)
    if px <= 0:
        return "FAIR", 0.0, "no_ltp"
    b, a = _num(bid), _num(ask)
    f = _num(fair)

    # Prefer bid/ask location in spread
    if b > 0 and a > b:
        mid = 0.5 * (b + a)
        width = a - b
        loc = (px - b) / width  # 0 at bid, 1 at ask
        vs_mid = (px - mid) / mid if mid > 0 else 0.0
        if loc >= 0.72 or vs_mid >= 0.04:
            return "RICH", min(1.0, loc), "near_ask"
        if loc <= 0.28 or vs_mid <= -0.04:
            return "CHEAP", max(-1.0, loc - 0.5), "near_bid"
        return "FAIR", (loc - 0.5), "mid_spread"

    if f > 0:
        vs = (px - f) / f
        if vs >= 0.06:
            return "RICH", min(1.0, vs * 5), "above_fair"
        if vs <= -0.06:
            return "CHEAP", max(-1.0, vs * 5), "below_fair"
        return "FAIR", vs, "near_fair"

    return "FAIR", 0.0, "no_band"


def build_ticket(
    *,
    ltp: float,
    need_pts: float,
    delta: float,
    gamma: float = 0.0,
    side: str = "",
    strike: float = 0.0,
    spot: float = 0.0,
    bid: float = 0.0,
    ask: float = 0.0,
    iv: float = 0.0,
    dte_days: float = 1.0,
    atr_1m: float = 0.0,
    magnet_buffer: float = 0.0,
    room_pts: float = 0.0,
    symbol: str = "",
    lot_size: int = 0,
) -> Dict[str, Any]:
    """Build pricing-native premium ticket.

    Entry = live LTP / mid. Target / SL from expected ΔP and invalidation.
    thin_runway / low_rr are hard blocks when PRICING_HARD_ECON=1 (default).
    RICH/CHEAP stay advisory.
    """
    entry = _num(ltp)
    b, a = _num(bid), _num(ask)
    # Prefer mid when book present (less chase than lifting ask)
    if b > 0 and a > b:
        entry_hint = round(0.5 * (b + a), 2)
    else:
        entry_hint = round(entry, 2) if entry > 0 else 0.0
    if entry_hint <= 0 and entry > 0:
        entry_hint = round(entry, 2)

    need = max(0.0, _num(need_pts))
    d = abs(_num(delta)) or 0.5
    g = max(0.0, _num(gamma))
    exp_dp = expected_premium_move(need_pts=need, delta=d, gamma=g)
    exp_dp = round(max(0.0, exp_dp - slip_pts()), 2)

    inv_idx = invalidation_index_pts(
        atr_1m=atr_1m, magnet_buffer=magnet_buffer, room_pts=room_pts
    )
    sl_pts = round(max(3.0, inv_idx * d + 0.5 * g * inv_idx * inv_idx), 2)

    t1_f = t1_frac()
    t1_pts = round(exp_dp * t1_f, 2)
    target_pts = round(exp_dp, 2)

    entry_n = entry_hint if entry_hint > 0 else entry
    t1 = round(entry_n + t1_pts, 2) if entry_n > 0 else 0.0
    target = round(entry_n + target_pts, 2) if entry_n > 0 else 0.0
    sl = round(max(0.05, entry_n - sl_pts), 2) if entry_n > 0 else 0.0

    risk = max(0.01, entry_n - sl) if entry_n > 0 and sl > 0 else 0.01
    reward = max(0.0, target - entry_n)
    rr = round(reward / risk, 2) if risk > 0 else 0.0

    # Fair mid via BS when possible
    t_years = max(_num(dte_days, 1.0), 0.15) / 365.0
    fair = black_scholes_premium(
        spot=spot, strike=strike, iv=iv, t_years=t_years, side=side
    )
    tag, rich_score, rich_reason = richness_tag(ltp=entry, bid=b, ask=a, fair=fair)

    alerts: List[str] = []
    soft: Dict[str, Any] = {
        "thin_runway": False,
        "low_rr": False,
        "rich": tag == "RICH",
        "cheap": tag == "CHEAP",
    }
    min_dp = min_expected_dp()
    if exp_dp < min_dp:
        soft["thin_runway"] = True
        alerts.append(f"thin_runway ΔP={exp_dp}<{min_dp}")
    if rr < min_rr() and (target_pts > 0 or exp_dp > 0 or entry_n > 0):
        soft["low_rr"] = True
        alerts.append(f"low_rr {rr}<{min_rr()}")
    if tag == "RICH":
        alerts.append(f"rich_premium ({rich_reason})")
    elif tag == "CHEAP":
        alerts.append(f"cheap_premium ({rich_reason})")

    econ_block = bool(hard_econ_gates() and (soft["thin_runway"] or soft["low_rr"]))
    levels_ok = bool(entry_n > 0 and need > 0 and exp_dp > 0 and target > entry_n)
    available = bool(levels_ok and not econ_block)

    commentary = (
        f"Pricing {tag}: E≈{entry_n:.1f} → T1 {t1:.1f} / T {target:.1f} · "
        f"SL {sl:.1f} · ΔP +{exp_dp:.1f} on {need:.0f} idx pts "
        f"(δ={d:.2f} γ={g:.4f}) · RR {rr:.2f}."
    )
    if econ_block:
        commentary += " BLOCKED: " + ", ".join(
            a for a in alerts if a.startswith("thin_runway") or a.startswith("low_rr")
        ) + "."
        soft_rest = [a for a in alerts if not (a.startswith("thin_runway") or a.startswith("low_rr"))]
        if soft_rest:
            commentary += " Soft: " + ", ".join(soft_rest) + "."
    elif alerts:
        commentary += " Soft: " + ", ".join(alerts) + "."

    return {
        "engine": "pricing_native",
        "available": available,
        "symbol": str(symbol or "").upper(),
        "side": str(side or "").upper(),
        "strike": round(_num(strike), 2) if _num(strike) > 0 else None,
        "entry": round(entry_n, 2),
        "mark": round(entry, 2) if entry > 0 else round(entry_n, 2),
        "bid": round(b, 2) if b > 0 else None,
        "ask": round(a, 2) if a > 0 else None,
        "t1": t1,
        "target": target,
        "sl": sl,
        "target_pts": target_pts,
        "t1_pts": t1_pts,
        "sl_pts": sl_pts,
        "rr": rr,
        "expected_dp": exp_dp,
        "need_pts": round(need, 2),
        "delta": round(d, 4),
        "gamma": round(g, 6),
        "iv": round(_num(iv), 6) if _num(iv) > 0 else None,
        "fair": round(fair, 2) if fair > 0 else None,
        "richness": tag,
        "richness_score": round(rich_score, 3),
        "richness_reason": rich_reason,
        "invalidation_index_pts": inv_idx,
        "soft": soft,
        "alerts": alerts,
        "commentary": commentary,
        "lot_size": int(lot_size or 0) or None,
        "recommended_lots": 1,
        "setup_label": "Pricing Δ/γ runway",
        "blocks_entry": econ_block,
    }


def resolve_need_pts(
    *,
    spot: float = 0.0,
    locked_magnet: Optional[Dict[str, Any]] = None,
    room_pts: float = 0.0,
    m1_required_pts: float = 0.0,
    bub_need_pts: float = 0.0,
    side: str = "",
) -> float:
    """Index runway for pricing — meaningful magnet distance, else structure fallbacks.

    Tiny magnet gaps (spot already on magnet) must not win over m1/room runway —
    that produced E≈T tickets (ΔP after slip near zero).
    """
    mag = locked_magnet if isinstance(locked_magnet, dict) else {}
    mag_px = _num(mag.get("price") or mag.get("level"))
    s = _num(spot)
    side_u = str(side or "").upper()
    mag_need = 0.0
    if mag_px > 0 and s > 0:
        if side_u == "CE" and mag_px >= s:
            mag_need = mag_px - s
        elif side_u == "PE" and mag_px <= s:
            mag_need = s - mag_px
        else:
            mag_need = abs(mag_px - s)

    room = _num(room_pts)
    m1_req = _num(m1_required_pts)
    bub = _num(bub_need_pts)
    fallbacks = [c for c in (room, m1_req, bub) if c >= 5.0]
    best_fb = max(fallbacks) if fallbacks else max(room, m1_req, bub, 0.0)
    floor = min_need_pts()

    # Trust magnet alone only when it clears the min index runway
    if mag_need >= floor:
        return round(mag_need, 2)
    # Otherwise take the best structure runway (avoid 3pt magnet → 0.3 ΔP)
    if best_fb >= 5.0:
        return round(best_fb, 2)
    if mag_need >= 5.0:
        return round(mag_need, 2)
    return round(max(mag_need, best_fb), 2)


def attach_to_plan(ticket: Dict[str, Any]) -> Dict[str, Any]:
    """Shape compatible with square_scalp premium_plan / cockpit strip."""
    t = ticket if isinstance(ticket, dict) else {}
    return {
        "strike": t.get("strike"),
        "side": t.get("side"),
        "entry": t.get("entry"),
        "target": t.get("target"),
        "t1": t.get("t1"),
        "sl": t.get("sl"),
        "ltp": t.get("mark") or t.get("entry"),
        "ok": bool(t.get("available")),
        "sl_source": "pricing_oracle",
        "engine": "pricing_native",
        "expected_dp": t.get("expected_dp"),
        "need_pts": t.get("need_pts"),
        "richness": t.get("richness"),
        "rr": t.get("rr"),
        "target_pts": t.get("target_pts"),
        "sl_pts": t.get("sl_pts"),
        "alerts": t.get("alerts") or [],
        "commentary": t.get("commentary") or "",
        "step_tag": "pricing",
        "gann_step": 0,
    }


def _oc_leg(row: Dict[str, Any], side: str) -> Dict[str, Any]:
    side_u = str(side or "CE").upper()
    if side_u == "CE":
        return (row or {}).get("ce") or (row or {}).get("CE") or {}
    return (row or {}).get("pe") or (row or {}).get("PE") or {}


def _oc_ltp(leg: Dict[str, Any]) -> float:
    for key in ("last_price", "LTP", "ltp", "close"):
        px = _num((leg or {}).get(key))
        if px > 0:
            return px
    return 0.0


def _oc_delta(leg: Dict[str, Any]) -> float:
    greeks = (leg or {}).get("greeks") or {}
    return abs(_num(greeks.get("delta") if greeks else (leg or {}).get("delta")))


def _oc_gamma(leg: Dict[str, Any]) -> float:
    greeks = (leg or {}).get("greeks") or {}
    return max(0.0, _num(greeks.get("gamma") if greeks else (leg or {}).get("gamma")))


def select_strike_covering_premium(
    *,
    side: str,
    spot: float,
    index_pts: float,
    premium_target_pts: float,
    oc_data: Optional[Dict[str, Any]] = None,
    symbol: str = "",
    strike_step: float = 50.0,
    radius: int = 5,
    atr_1m: float = 0.0,
    premium_sl_pts: float = 0.0,
) -> Dict[str, Any]:
    """Pick a strike that can cover CPR premium_target for the index move.

    CPR supplies side + index_pts + premium need. Pricing only selects/validates.
    Never flips CE/PE. No Gann.
    """
    side_u = str(side or "").upper()
    spot_n = _num(spot)
    need = max(0.0, _num(index_pts))
    want = max(0.0, _num(premium_target_pts))
    step = _num(strike_step, 50.0) or 50.0
    empty: Dict[str, Any] = {
        "ok": False,
        "available": False,
        "side": side_u,
        "strike": None,
        "reason": "invalid",
        "ticket": None,
        "candidates": [],
    }
    if side_u not in ("CE", "PE") or spot_n <= 0 or need <= 0 or want <= 0:
        empty["reason"] = "bad_inputs"
        return empty
    if not isinstance(oc_data, dict) or not oc_data:
        empty["reason"] = "no_option_chain"
        return empty

    atm = round(spot_n / step) * step
    scored: List[Dict[str, Any]] = []
    for i in range(-int(radius), int(radius) + 1):
        strike = atm + i * step
        # OC keys may be float or int strings
        row = None
        for key in (strike, int(strike), f"{strike:.0f}", f"{strike:.1f}", str(strike)):
            if key in oc_data:
                row = oc_data[key]
                break
            # Some chains nest under strike field
        if row is None:
            for k, v in oc_data.items():
                try:
                    if abs(float(k) - strike) < 0.1:
                        row = v
                        break
                except (TypeError, ValueError):
                    continue
        if not isinstance(row, dict):
            continue
        leg = _oc_leg(row, side_u)
        ltp = _oc_ltp(leg)
        if ltp <= 0:
            continue
        d = _oc_delta(leg) or (0.5 - abs(i) * 0.06)
        d = max(0.12, min(0.85, d))
        g = _oc_gamma(leg)
        exp = expected_premium_move(need_pts=need, delta=d, gamma=g)
        covers = exp + 1e-9 >= want * 0.85  # allow small shortfall
        bid = _num(leg.get("top_bid_price") or leg.get("bid"))
        ask = _num(leg.get("top_ask_price") or leg.get("ask"))
        iv = _num(leg.get("implied_volatility") or leg.get("iv"))
        ticket = build_ticket(
            ltp=ltp,
            need_pts=need,
            delta=d,
            gamma=g,
            side=side_u,
            strike=strike,
            spot=spot_n,
            bid=bid,
            ask=ask,
            iv=iv,
            atr_1m=atr_1m,
            room_pts=need,
            symbol=symbol,
        )
        # Prefer covering + available; shrink target to want if expected exceeds
        if ticket.get("available") and covers:
            entry = _num(ticket.get("entry"))
            # Align target to CPR premium need when pricing overshoots
            if want > 0 and entry > 0:
                tgt = round(entry + want, 2)
                if _num(ticket.get("target")) > tgt * 1.15:
                    ticket = dict(ticket)
                    ticket["target"] = tgt
                    ticket["target_pts"] = round(want, 2)
                    t1 = round(entry + want * t1_frac(), 2)
                    ticket["t1"] = t1
                    ticket["t1_pts"] = round(want * t1_frac(), 2)
                if premium_sl_pts > 0:
                    sl = round(max(0.05, entry - premium_sl_pts), 2)
                    ticket["sl"] = sl
                    ticket["sl_pts"] = round(premium_sl_pts, 2)
                    risk = max(0.01, entry - sl)
                    ticket["rr"] = round(want / risk, 2)
        oi = _num(leg.get("oi") or leg.get("OI"))
        scored.append({
            "strike": strike,
            "ltp": ltp,
            "delta": d,
            "gamma": g,
            "expected_dp": exp,
            "covers": covers,
            "oi": oi,
            "atm_dist": abs(i),
            "ticket": ticket,
            "available": bool(ticket.get("available")),
            "blocks_entry": bool(ticket.get("blocks_entry")),
        })

    if not scored:
        empty["reason"] = "no_liquid_strikes"
        return empty

    # Prefer: covers + available, then nearer ATM, higher OI
    scored.sort(
        key=lambda r: (
            0 if (r["covers"] and r["available"] and not r["blocks_entry"]) else 1,
            0 if r["covers"] else 1,
            r["atm_dist"],
            -r["oi"],
            -r["expected_dp"],
        )
    )
    best = scored[0]
    if not best["covers"] or not best["available"] or best["blocks_entry"]:
        empty["reason"] = "no_strike_covers_premium"
        empty["candidates"] = [
            {"strike": r["strike"], "expected_dp": r["expected_dp"], "covers": r["covers"]}
            for r in scored[:5]
        ]
        return empty

    ticket = best["ticket"]
    return {
        "ok": True,
        "available": True,
        "side": side_u,
        "strike": best["strike"],
        "reason": "ok",
        "expected_dp": best["expected_dp"],
        "delta": best["delta"],
        "ticket": ticket,
        "candidates": [
            {"strike": r["strike"], "expected_dp": r["expected_dp"], "covers": r["covers"]}
            for r in scored[:5]
        ],
    }
