"""Square-to-square premium scalp inside an A-Zone MoveBubble.

Outer: track mid-range + edges of the A-Zone (CHOP OK). Prepare bubble both ways.
Inner: chart Gann only — gann1=center, gann2=T1, gann3=T2, gann4=T3.
  Enter any gannN → target gannN+1 (e.g. PE gann2→gann3). 1 lot.
SL: A-Zone structure → premium (primary); Gann (√seed−1)² fallback.
Reject + slight pullback keeps the bubble (do not kill the thesis).
"""

from __future__ import annotations

import math
import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from gann.trade_strategy import premium_center, premium_targets

VALIDATE_MINUTES = float(os.environ.get("SQUARE_SCALP_VALIDATE_MIN", "30") or 30)
VOL_MULT = float(os.environ.get("SQUARE_SCALP_VOL_MULT", "1.5") or 1.5)
RR_MIN = float(os.environ.get("SQUARE_SCALP_RR_MIN", "0.6") or 0.6)
ROOM_LO = float(os.environ.get("SQUARE_SCALP_ROOM_LO", "50") or 50)
ROOM_HI = float(os.environ.get("SQUARE_SCALP_ROOM_HI", "70") or 70)
PREMIUM_TOL_ABS = 3.0
PREMIUM_TOL_PCT = 0.025
# Mid + edge + soft around-zone phases that keep / open a bubble
_PHASES_OK = frozenset({
    "APPROACHING", "EDGE_TOUCH", "PULLBACK_OK", "EDGE_REJECT",
    "IN_RANGE", "BREAK_OUT",
})
_PHASES_EDGE = frozenset({"EDGE_TOUCH", "EDGE_REJECT", "PULLBACK_OK", "APPROACHING", "BREAK_OUT"})

_1M_FETCHER: Optional[Callable[..., Any]] = None
_1M_CACHE: Dict[str, Dict[str, Any]] = {}


def _num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v if v is not None else default)
    except (TypeError, ValueError):
        return default


def set_1m_fetcher(fn: Optional[Callable[..., Any]]) -> None:
    """Inject (symbol, strike, side, limit) -> list[ohlcv dicts]."""
    global _1M_FETCHER
    _1M_FETCHER = fn


def clear_1m_cache() -> None:
    _1M_CACHE.clear()


def gann_sl_from_seed(seed: float) -> float:
    """Gann SL = (√seed − 1)² — not classic premium_stop (√center−2)²."""
    s = _num(seed)
    if s <= 0:
        return 0.0
    root = math.sqrt(s)
    return round(max(root - 1.0, 0.0) ** 2, 2)


def square_tol(level: float) -> float:
    lv = _num(level)
    return max(PREMIUM_TOL_ABS, lv * PREMIUM_TOL_PCT) if lv > 0 else PREMIUM_TOL_ABS


def chart_gann_levels(seed: float) -> Dict[str, float]:
    """Chart-only Gann premiums: gann1=center … gann4=T3 (360° steps). No invented levels."""
    seed_n = _num(seed)
    center = premium_center(seed_n) if seed_n > 0 else 0.0
    targets = premium_targets(center, count=3) if center > 0 else []
    return {
        "gann1": round(center, 2) if center > 0 else 0.0,
        "gann2": round(_num(targets[0]), 2) if targets else 0.0,
        "gann3": round(_num(targets[1]), 2) if len(targets) > 1 else 0.0,
        "gann4": round(_num(targets[2]), 2) if len(targets) > 2 else 0.0,
    }


def gann_step_label(side: str, step: int) -> str:
    s = str(side or "").upper()
    n = int(step or 0)
    if s not in ("CE", "PE") or n < 1:
        return ""
    return f"{s.lower()}_gann{n}"


def zone_location(az: Dict[str, Any], spot: float) -> Dict[str, Any]:
    """Where spot sits vs active A-Zone: MID / NEAR_LOWER / NEAR_UPPER / AROUND / OUTSIDE."""
    active = az.get("active_zone") if isinstance(az.get("active_zone"), dict) else {}
    if not active:
        ladder = az.get("ladder") if isinstance(az.get("ladder"), dict) else {}
        active = ladder.get("active_zone") if isinstance(ladder.get("active_zone"), dict) else {}
    lo = _num(active.get("low"))
    hi = _num(active.get("high"))
    height = _num(active.get("height")) or max(hi - lo, 0.0)
    px = _num(spot)
    if lo <= 0 or hi <= 0 or px <= 0:
        return {
            "location": "UNKNOWN",
            "low": lo,
            "high": hi,
            "height": height,
            "dist_lower": 0.0,
            "dist_upper": 0.0,
            "inside": False,
        }
    near = max(5.0, height * 0.12)
    around = max(8.0, height * 0.28)
    dist_lower = round(px - lo, 2)
    dist_upper = round(hi - px, 2)
    inside = lo <= px <= hi
    if lo - around <= px <= hi + around:
        if abs(px - lo) <= near:
            loc = "NEAR_LOWER"
        elif abs(px - hi) <= near:
            loc = "NEAR_UPPER"
        elif inside:
            loc = "MID"
        else:
            loc = "AROUND"
    else:
        loc = "OUTSIDE"
    return {
        "location": loc,
        "low": lo,
        "high": hi,
        "height": round(height, 2),
        "dist_lower": dist_lower,
        "dist_upper": dist_upper,
        "inside": inside,
        "near_pts": round(near, 2),
        "around_pts": round(around, 2),
    }


def build_ladder(seed: float) -> Dict[str, Any]:
    seed_n = _num(seed)
    levels = chart_gann_levels(seed_n)
    center = levels["gann1"]
    gann_sl = gann_sl_from_seed(seed_n)
    # Clamp Gann SL strictly below center (seed root-1 can sit above center)
    if center > 0 and gann_sl >= center:
        prev = round(max(math.sqrt(center) - 1.0, 0.0) ** 2, 2)
        gann_sl = prev if prev < center else round(max(center * 0.85, 0.05), 2)
    tradeable = [levels[k] for k in ("gann1", "gann2", "gann3", "gann4") if levels[k] > 0]
    squares: List[float] = []
    if gann_sl > 0 and (center <= 0 or gann_sl < center - 0.01):
        squares.append(round(gann_sl, 2))
    for lv in tradeable:
        if not squares or lv > squares[-1] + 0.01:
            squares.append(lv)
    return {
        "seed": round(seed_n, 2),
        "center": round(center, 2),
        "gann_sl": round(gann_sl, 2),
        "gann1": levels["gann1"],
        "gann2": levels["gann2"],
        "gann3": levels["gann3"],
        "gann4": levels["gann4"],
        "tradeable": tradeable,
        "squares": squares,
        "range_lo": round(center, 2) if center > 0 else 0.0,
        "range_hi": round(tradeable[-1], 2) if tradeable else round(center, 2),
        "t1": levels["gann2"],
        "t2": levels["gann3"],
        "t3": levels["gann4"],
    }


def resolve_gann_step(ltp: float, ladder: Dict[str, Any]) -> Dict[str, Any]:
    """Map premium LTP onto chart gann1..gann4; entry=gannN, target=gannN+1."""
    px = _num(ltp)
    tradeable = [ _num(s) for s in (ladder.get("tradeable") or []) if _num(s) > 0 ]
    if not tradeable:
        # fallback to named fields
        tradeable = [
            _num(ladder.get("gann1")),
            _num(ladder.get("gann2")),
            _num(ladder.get("gann3")),
            _num(ladder.get("gann4")),
        ]
        tradeable = [s for s in tradeable if s > 0]
    if not tradeable or px <= 0:
        c = _num(ladder.get("center") or ladder.get("gann1"))
        return {
            "step": 1 if c > 0 else 0,
            "entry": c,
            "target": next_square(c, ladder) if c > 0 else 0.0,
            "label_entry": "gann1" if c > 0 else "",
            "label_target": "gann2" if c > 0 else "",
            "has_next": c > 0,
        }
    # Largest gannN at or below LTP (+tol) that still has a next square
    best_i = 0
    for i, s in enumerate(tradeable):
        if s <= px + square_tol(s):
            best_i = i
    # If sitting on last square with no next, step back one when possible
    if best_i >= len(tradeable) - 1 and len(tradeable) >= 2:
        if px < tradeable[-1] - square_tol(tradeable[-1]):
            best_i = len(tradeable) - 2
        elif best_i == len(tradeable) - 1:
            # at/above gann4 — no one-square target left inside chart range
            return {
                "step": len(tradeable),
                "entry": round(tradeable[-1], 2),
                "target": 0.0,
                "label_entry": f"gann{len(tradeable)}",
                "label_target": "",
                "has_next": False,
            }
    entry = round(tradeable[best_i], 2)
    target = round(tradeable[best_i + 1], 2) if best_i + 1 < len(tradeable) else 0.0
    step = best_i + 1
    return {
        "step": step,
        "entry": entry,
        "target": target,
        "label_entry": f"gann{step}",
        "label_target": f"gann{step + 1}" if target > 0 else "",
        "has_next": target > 0,
        "levels": tradeable,
    }


def locate_square(ltp: float, ladder: Dict[str, Any]) -> float:
    """Largest chart gann square at or below LTP (+tol)."""
    step = resolve_gann_step(ltp, ladder)
    return _num(step.get("entry")) or _num(ladder.get("center"))


def next_square(entry: float, ladder: Optional[Dict[str, Any]] = None) -> float:
    e = _num(entry)
    if e <= 0:
        return 0.0
    if ladder:
        tradeable = [ _num(s) for s in (ladder.get("tradeable") or ladder.get("squares") or []) if _num(s) > e + 0.01 ]
        # Prefer chart tradeable (gann1+) over raw squares that may include SL
        chart = [ _num(s) for s in (ladder.get("tradeable") or []) if _num(s) > e + 0.01 ]
        pool = chart or [
            s for s in tradeable
            if s >= _num(ladder.get("center") or ladder.get("gann1")) - 1e-6
        ] or tradeable
        if pool:
            return round(pool[0], 2)
    root = math.sqrt(e)
    return round((root + 1.0) ** 2, 2)


def prev_square(entry: float, ladder: Optional[Dict[str, Any]] = None) -> float:
    e = _num(entry)
    if e <= 0:
        return 0.0
    if ladder:
        below = [ _num(s) for s in (ladder.get("squares") or []) if 0 < _num(s) < e - 0.01 ]
        if below:
            return round(below[-1], 2)
    root = math.sqrt(e)
    return round(max(root - 1.0, 0.0) ** 2, 2)


def need_index_pts(entry: float, target: float, delta: float) -> float:
    need = max(_num(target) - _num(entry), 0.0)
    d = max(_num(delta, 0.5), 0.15)
    return round(need / d, 2) if need > 0 else 0.0


def estimate_p_next(
    *,
    entry: float,
    target: float,
    delta: float,
    room_pts: float,
) -> float:
    need = need_index_pts(entry, target, delta)
    if need <= 0:
        return 0.0
    return round(min(2.0, _num(room_pts) / need), 3)


def _atr(candles: List[Dict[str, Any]], period: int = 14) -> float:
    if len(candles) < 2:
        return 0.0
    trs: List[float] = []
    prev_c = _num(candles[0].get("close"))
    for bar in candles[1:]:
        h = _num(bar.get("high"))
        l = _num(bar.get("low"))
        c = _num(bar.get("close"))
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(tr)
        prev_c = c
    if not trs:
        return 0.0
    window = trs[-period:]
    return sum(window) / len(window)


def resolve_az_sl_index(az: Dict[str, Any], *, side: str, spot: float) -> Tuple[float, str]:
    """Return (sl_index on spot, source)."""
    side_u = str(side or "").upper()
    phase_detail = az.get("phase_detail") if isinstance(az.get("phase_detail"), dict) else {}
    fibs = phase_detail.get("fibs") if isinstance(phase_detail.get("fibs"), dict) else {}
    f60 = _num(fibs.get("fib_60"))
    px = _num(spot)
    if f60 > 0:
        if side_u == "CE" and f60 < px:
            return f60, "fib_60"
        if side_u == "PE" and f60 > px:
            return f60, "fib_60"
    active = az.get("active_zone") if isinstance(az.get("active_zone"), dict) else {}
    if not active:
        ladder = az.get("ladder") if isinstance(az.get("ladder"), dict) else {}
        active = ladder.get("active_zone") if isinstance(ladder.get("active_zone"), dict) else {}
    lo = _num(active.get("low"))
    hi = _num(active.get("high"))
    if side_u == "CE" and lo > 0 and lo < px:
        return lo, "zone_edge"
    if side_u == "PE" and hi > 0 and hi > px:
        return hi, "zone_edge"
    eq = _num(active.get("eq_50"))
    if eq > 0:
        if side_u == "CE" and eq < px:
            return eq, "eq_50"
        if side_u == "PE" and eq > px:
            return eq, "eq_50"
    return 0.0, ""


def resolve_premium_sl(
    *,
    az: Dict[str, Any],
    side: str,
    spot: float,
    entry: float,
    delta: float,
    seed: float,
    ladder: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    entry_n = _num(entry)
    d = max(_num(delta, 0.5), 0.15)
    sl_index, source = resolve_az_sl_index(az, side=side, spot=spot)
    sl_pts = 0.0
    sl_premium = 0.0
    if sl_index > 0 and entry_n > 0:
        sl_pts = abs(_num(spot) - sl_index) * d
        sl_premium = round(max(0.05, entry_n - sl_pts), 2)
    if sl_premium <= 0 or sl_premium >= entry_n:
        gann = gann_sl_from_seed(seed)
        if ladder:
            gann = _num(ladder.get("gann_sl")) or gann
        if gann >= entry_n:
            gann = prev_square(entry_n, ladder)
        sl_premium = round(max(0.05, gann), 2) if gann > 0 else round(max(0.05, entry_n * 0.85), 2)
        sl_pts = round(max(0.0, entry_n - sl_premium), 2)
        source = "gann_seed_m1"
        sl_index = 0.0
    rr = round((_num(next_square(entry_n, ladder)) - entry_n) / sl_pts, 3) if sl_pts > 0 else 0.0
    return {
        "sl": round(sl_premium, 2),
        "sl_premium": round(sl_premium, 2),
        "sl_pts": round(sl_pts, 2),
        "sl_index": round(sl_index, 2) if sl_index else None,
        "sl_source": source,
        "rr_vs_next": rr,
    }


def detect_premium_ob(
    candles_1m: List[Dict[str, Any]],
    *,
    level: float,
) -> Dict[str, Any]:
    """Slim OB: recent impulse body ≥ 1.2× ATR and zone near level."""
    bars = list(candles_1m or [])
    if len(bars) < 8:
        return {"ok": False, "reason": "few_bars"}
    atr = _atr(bars, 14) or _atr(bars, max(3, len(bars) // 2))
    if atr <= 0:
        return {"ok": False, "reason": "no_atr"}
    lvl = _num(level)
    tol = square_tol(lvl)
    # scan last 12 bars for impulse near square
    for bar in reversed(bars[-12:]):
        o = _num(bar.get("open"))
        c = _num(bar.get("close"))
        h = _num(bar.get("high"))
        l = _num(bar.get("low"))
        body = abs(c - o)
        if body < 1.2 * atr:
            continue
        zone_lo = min(o, c, l)
        zone_hi = max(o, c, h)
        if abs(zone_lo - lvl) <= tol or abs(zone_hi - lvl) <= tol or (zone_lo - tol <= lvl <= zone_hi + tol):
            return {
                "ok": True,
                "reason": "impulse_near_square",
                "zone_lo": round(zone_lo, 2),
                "zone_hi": round(zone_hi, 2),
                "atr": round(atr, 2),
            }
    return {"ok": False, "reason": "no_ob", "atr": round(atr, 2)}


def detect_pullback_entry(
    candles_1m: List[Dict[str, Any]],
    entry: float,
    *,
    vol_mult: float = VOL_MULT,
) -> Dict[str, Any]:
    """1m touched E after trading above it; volume spike; hold/accept."""
    bars = list(candles_1m or [])
    e = _num(entry)
    if e <= 0 or len(bars) < 5:
        return {"ok": False, "pullback": False, "vol_ok": False, "reason": "no_bars"}
    tol = square_tol(e)
    vols = [_num(b.get("volume") or b.get("vol")) for b in bars]
    positive = [v for v in vols if v > 0]
    med = sorted(positive)[len(positive) // 2] if positive else 0.0

    traded_above = False
    for b in bars[:-1]:
        if _num(b.get("high")) > e + tol:
            traded_above = True
            break
    if not traded_above:
        return {"ok": False, "pullback": False, "vol_ok": False, "reason": "never_above"}

    last = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else last
    low = _num(last.get("low"))
    close = _num(last.get("close"))
    touch = low <= e + tol and _num(last.get("high")) >= e - tol
    # also allow previous bar touch + this bar hold
    if not touch:
        pl = _num(prev.get("low"))
        touch = pl <= e + tol and _num(prev.get("high")) >= e - tol
    hold = close >= e - tol
    vol = _num(last.get("volume") or last.get("vol"))
    vol_ok = bool(med <= 0 or vol >= vol_mult * med)
    pullback = bool(touch and hold)
    ok = pullback and (vol_ok or med <= 0)
    reason = "pullback_ok" if ok else (
        "wait_vol" if pullback and not vol_ok else (
            "wait_hold" if touch and not hold else "wait_pullback"
        )
    )
    return {
        "ok": ok,
        "pullback": pullback,
        "vol_ok": vol_ok,
        "reason": reason,
        "ltp": round(close, 2),
        "volume": round(vol, 2),
        "vol_median": round(med, 2),
    }


def load_1m_candles(
    *,
    symbol: str,
    strike: float,
    side: str,
    limit: int = 120,
    ttl: float = 20.0,
) -> List[Dict[str, Any]]:
    key = f"{str(symbol).upper()}|{round(_num(strike), 2)}|{str(side).upper()}"
    now = time.time()
    hit = _1M_CACHE.get(key)
    if hit and now - _num(hit.get("ts")) < ttl:
        return list(hit.get("bars") or [])
    bars: List[Dict[str, Any]] = []
    if _1M_FETCHER is not None:
        try:
            raw = _1M_FETCHER(symbol, strike, side, limit)
            bars = list(raw or [])
        except Exception:
            bars = []
    _1M_CACHE[key] = {"ts": now, "bars": bars}
    return bars


def _quality(room_pts: float) -> str:
    r = _num(room_pts)
    if r <= 0:
        return "NONE"
    if r < ROOM_LO:
        return "TIGHT"
    if r <= ROOM_HI:
        return "OK"
    return "WIDE"


def compute_room_pts(
    *,
    az: Dict[str, Any],
    spot: float,
    candles_15m: Optional[List[Dict[str, Any]]] = None,
) -> float:
    probs = az.get("probs") if isinstance(az.get("probs"), dict) else {}
    active = az.get("active_zone") if isinstance(az.get("active_zone"), dict) else {}
    if not active:
        ladder = az.get("ladder") if isinstance(az.get("ladder"), dict) else {}
        active = ladder.get("active_zone") if isinstance(ladder.get("active_zone"), dict) else {}
    lo = _num(active.get("low"))
    hi = _num(active.get("high"))
    zone_h = _num(active.get("height")) or max(hi - lo, 0.0)
    px = _num(spot)
    favored = str(probs.get("favored_edge") or "").upper()
    if favored == "UPPER":
        edge_room = max(0.0, hi - px) if hi > 0 else _num(probs.get("expected_index_pts"))
        # At/near upper edge travel room is toward lower / full band
        if hi > 0 and abs(px - hi) <= max(5.0, zone_h * 0.08):
            edge_room = max(edge_room, zone_h * 0.7, px - lo if lo > 0 else 0.0)
    elif favored == "LOWER":
        edge_room = max(0.0, px - lo) if lo > 0 else _num(probs.get("expected_index_pts"))
        if lo > 0 and abs(px - lo) <= max(5.0, zone_h * 0.08):
            edge_room = max(edge_room, zone_h * 0.7, hi - px if hi > 0 else 0.0)
    else:
        edge_room = _num(probs.get("expected_index_pts"))
    # Phase edge hint: use full band travel when touching
    phase = str(az.get("phase") or "").upper()
    edge_tag = str((az.get("phase_detail") or {}).get("edge") or "").upper()
    if phase in ("EDGE_TOUCH", "EDGE_REJECT", "PULLBACK_OK", "APPROACHING") and zone_h > 0:
        if edge_tag == "LOWER" or (lo > 0 and abs(px - lo) <= max(5.0, zone_h * 0.1)):
            edge_room = max(edge_room, zone_h * 0.7, max(0.0, hi - px))
        elif edge_tag == "UPPER" or (hi > 0 and abs(px - hi) <= max(5.0, zone_h * 0.1)):
            edge_room = max(edge_room, zone_h * 0.7, max(0.0, px - lo))
        else:
            edge_room = max(edge_room, zone_h * 0.55)
    phase_detail = az.get("phase_detail") if isinstance(az.get("phase_detail"), dict) else {}
    fibs = phase_detail.get("fibs") if isinstance(phase_detail.get("fibs"), dict) else {}
    f60 = _num(fibs.get("fib_60"))
    fib_room = abs(px - f60) if f60 > 0 else 0.0
    atr15 = _atr(list(candles_15m or []), 14) if candles_15m else 0.0
    raw = max(edge_room, fib_room, 0.55 * zone_h if zone_h > 0 else 0.0, 0.8 * atr15 if atr15 > 0 else 0.0)
    if zone_h > 0:
        raw = min(raw, zone_h)
    return round(max(0.0, raw), 2)


def build_move_bubble(
    *,
    az: Dict[str, Any],
    spot: float,
    delta: float = 0.5,
    strike: float = 0.0,
    seed: float = 0.0,
    entry: float = 0.0,
    target: float = 0.0,
    now: Optional[float] = None,
    sess_bubble: Optional[Dict[str, Any]] = None,
    candles_15m: Optional[List[Dict[str, Any]]] = None,
    filled: bool = False,
) -> Dict[str, Any]:
    """Open / refresh / kill MoveBubble — mid-range + edges; reject+pullback keeps thesis."""
    now_ts = _num(now, time.time()) if now is not None else time.time()
    side = str(az.get("side") or az.get("allowed_side") or "").upper()
    phase = str(az.get("phase") or "").upper()
    setup_valid = bool(az.get("setup_valid"))
    zloc = zone_location(az, spot)
    location = str(zloc.get("location") or "UNKNOWN")
    room = compute_room_pts(az=az, spot=spot, candles_15m=candles_15m)
    # Prefer full zone height as room budget when mid-range tracking
    if location in ("MID", "NEAR_LOWER", "NEAR_UPPER", "AROUND") and _num(zloc.get("height")) > room:
        if location == "MID":
            room = max(room, round(_num(zloc.get("height")) * 0.55, 2))
        elif location == "NEAR_LOWER":
            room = max(room, round(max(_num(zloc.get("dist_upper")), _num(zloc.get("height")) * 0.55), 2))
        elif location == "NEAR_UPPER":
            room = max(room, round(max(_num(zloc.get("dist_lower")), _num(zloc.get("height")) * 0.55), 2))
        else:
            room = max(room, round(_num(zloc.get("height")) * 0.45, 2))
    ladder = build_ladder(seed) if _num(seed) > 0 else {}
    if _num(entry) > 0:
        e = _num(entry)
    elif ladder:
        ticket = az.get("ticket") if isinstance(az.get("ticket"), dict) else {}
        e = locate_square(_num(ticket.get("ltp")) or _num(ladder.get("center")), ladder)
    else:
        e = 0.0
    t = _num(target) or next_square(e, ladder)
    need = need_index_pts(e, t, delta)
    space_ok = bool(need <= 0 or room >= need)
    quality = _quality(room)

    prev = sess_bubble if isinstance(sess_bubble, dict) else {}
    status = "IDLE"
    active = False
    reason = "waiting_azone"
    opened_at = _num(prev.get("opened_at"))
    validate_until = _num(prev.get("validate_until"))
    bubble_id = str(prev.get("id") or "")
    prev_phase = str(prev.get("phase") or "").upper()
    prev_status = str(prev.get("status") or "").upper()

    if filled or prev_status == "FILLED":
        return {
            "active": False,
            "status": "FILLED",
            "id": bubble_id or prev.get("id"),
            "side": side,
            "phase": phase,
            "location": location,
            "zone": zloc,
            "room_pts": room,
            "need_pts": need,
            "space_ok": space_ok,
            "quality": quality,
            "strike": round(_num(strike), 2) if _num(strike) else None,
            "opened_at": opened_at or None,
            "validate_until": validate_until or None,
            "mins_left": 0.0,
            "reason": "filled",
            "sl_index": (resolve_az_sl_index(az, side=side, spot=spot)[0] or None),
        }

    # Aggressive runaway outside the band → kill (not soft AROUND).
    # Continuation under a broken band (H1 aligned) may keep the bubble for PE/CE follow-through.
    continuation = bool(az.get("continuation"))
    aggressive_outside = location == "OUTSIDE" and not continuation

    # Reject + slight pullback: prior edge reject then IN_RANGE still keeps bubble
    reject_pullback_keep = bool(
        opened_at
        and prev_status == "ACTIVE"
        and prev_phase == "EDGE_REJECT"
        and phase in ("IN_RANGE", "APPROACHING", "EDGE_TOUCH", "EDGE_REJECT")
        and not aggressive_outside
    )

    mid_prepare = bool(
        phase == "IN_RANGE"
        and setup_valid
        and side in ("CE", "PE")
        and location in ("MID", "NEAR_LOWER", "NEAR_UPPER", "AROUND")
        and not aggressive_outside
    )

    eligible = False
    if filled:  # already returned above
        eligible = False
    elif aggressive_outside and not reject_pullback_keep:
        status = "KILLED" if opened_at else "IDLE"
        reason = "outside_aggressive"
    elif phase in ("INVALID", "NO_RANGE"):
        status = "KILLED" if opened_at else "IDLE"
        reason = f"phase_{phase.lower()}" if phase else "no_setup"
    elif side not in ("CE", "PE"):
        status = "KILLED" if opened_at else "IDLE"
        reason = "no_setup"
    elif not setup_valid and not reject_pullback_keep:
        status = "KILLED" if opened_at else "IDLE"
        reason = "no_setup"
    elif phase not in _PHASES_OK and not reject_pullback_keep and not mid_prepare:
        status = "KILLED" if opened_at else "IDLE"
        reason = "phase_not_eligible"
    elif not space_ok:
        status = "KILLED" if opened_at else "IDLE"
        reason = "no_space"
    else:
        eligible = True

    if eligible:
        prev_side = str(prev.get("side") or "").upper()
        replace = bool(opened_at and prev_side and prev_side != side)
        expired = bool(validate_until and now_ts > validate_until)
        if expired and not replace:
            status = "EXPIRED"
            reason = "validate_timeout"
            active = False
            opened_at = 0.0
            validate_until = 0.0
            bubble_id = ""
        else:
            if not opened_at or replace:
                opened_at = now_ts
                validate_until = now_ts + VALIDATE_MINUTES * 60.0
                bubble_id = f"{side}-{int(opened_at)}-{int(_num(strike) or 0)}"
                reason = "prepare_mid" if mid_prepare and phase == "IN_RANGE" else "opened"
            else:
                reason = (
                    "reject_pullback_keep" if reject_pullback_keep
                    else ("prepare_mid" if mid_prepare and phase not in _PHASES_EDGE else "refresh")
                )
            active = True
            status = "PREPARE" if (mid_prepare and phase == "IN_RANGE" and not reject_pullback_keep) else "ACTIVE"

    # early kill if structure pierced while active
    sl_index, _src = resolve_az_sl_index(az, side=side, spot=spot)
    if active and sl_index > 0:
        px = _num(spot)
        if side == "CE" and px < sl_index:
            active = False
            status = "KILLED"
            reason = "sl_index_pierced"
        elif side == "PE" and px > sl_index:
            active = False
            status = "KILLED"
            reason = "sl_index_pierced"

    mins_left = 0.0
    if active and validate_until > now_ts:
        mins_left = round((validate_until - now_ts) / 60.0, 1)

    return {
        "active": active,
        "status": status,
        "id": bubble_id or None,
        "side": side if side in ("CE", "PE") else "",
        "phase": phase,
        "location": location,
        "zone": zloc,
        "room_pts": room,
        "need_pts": need,
        "space_ok": space_ok,
        "quality": quality,
        "strike": round(_num(strike), 2) if _num(strike) else None,
        "spot": round(_num(spot), 2),
        "opened_at": opened_at or None,
        "validate_until": validate_until or None,
        "mins_left": mins_left,
        "reason": reason,
        "sl_index": round(sl_index, 2) if sl_index else None,
        "room_lo": ROOM_LO,
        "room_hi": ROOM_HI,
        "entry_plan": round(e, 2) if e else None,
        "target_plan": round(t, 2) if t else None,
        "reject_pullback_keep": reject_pullback_keep,
    }


def evaluate(
    *,
    az: Dict[str, Any],
    side: str,
    seed: float,
    ltp: float,
    strike: float,
    delta: float = 0.5,
    spot: float = 0.0,
    candles_1m: Optional[List[Dict[str, Any]]] = None,
    candles_15m: Optional[List[Dict[str, Any]]] = None,
    sess_bubble: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
    symbol: str = "NIFTY",
    filled: bool = False,
    bubble_prep: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Full square-scalp evaluation gated by MoveBubble (any gannN → gannN+1)."""
    side_u = str(side or az.get("side") or "").upper()
    ladder = build_ladder(seed)
    step = resolve_gann_step(_num(ltp) or _num(ladder.get("center")), ladder)
    e = _num(step.get("entry"))
    t = _num(step.get("target"))
    # Freeze planned E/T from an armed bubble — do not retarget just because LTP ran through
    prev = sess_bubble if isinstance(sess_bubble, dict) else {}
    frozen_e = _num(prev.get("entry_plan") or prev.get("entry"))
    frozen_t = _num(prev.get("target_plan") or prev.get("target"))
    if frozen_e > 0 and str(prev.get("status") or "").upper() in ("ACTIVE", "PREPARE", "ARMED"):
        e = frozen_e
        if frozen_t > e:
            t = frozen_t
        # Keep step labels roughly aligned to frozen root
        step = dict(step)
        step["entry"] = e
        step["target"] = t
        step["has_next"] = t > e

    bubble = build_move_bubble(
        az=az,
        spot=spot,
        delta=delta,
        strike=strike,
        seed=seed,
        entry=e,
        target=t,
        now=now,
        sess_bubble=sess_bubble,
        candles_15m=candles_15m,
        filled=filled,
    )
    # Persist frozen plan on bubble for next poll
    if bubble.get("active") and e > 0:
        bubble["entry_plan"] = round(e, 2)
        bubble["target_plan"] = round(t, 2) if t else None

    prep = bubble_prep if isinstance(bubble_prep, dict) else (
        az.get("bubble_prep") if isinstance(az.get("bubble_prep"), dict) else {}
    )
    if prep:
        # m1 is sole authority — project move_status onto bubble; no demotion ping-pong
        m1_move = str(prep.get("move_status") or "").upper()
        if m1_move in ("ACTIVE", "PREPARE", "IDLE"):
            bubble = dict(bubble)
            if m1_move == "ACTIVE" and prep.get("allow_5m_arm"):
                bubble["status"] = "ACTIVE"
                bubble["active"] = True
                bubble["reason"] = prep.get("reason") or bubble.get("reason") or "m1_active"
            elif m1_move == "PREPARE" or (
                prep.get("status") in ("PREPARE", "VALID") and not prep.get("allow_1m_entry")
            ):
                if str(bubble.get("status") or "").upper() == "ACTIVE" and not prep.get("allow_5m_arm"):
                    bubble["status"] = "PREPARE"
                    bubble["reason"] = prep.get("reason") or "m1_prepare"
                elif str(bubble.get("status") or "").upper() in ("IDLE", ""):
                    bubble["status"] = "PREPARE"
                    bubble["reason"] = prep.get("reason") or "m1_prepare"
            # Side from m1 when live
            prep_side = str(prep.get("side") or "").upper()
            if prep_side in ("CE", "PE"):
                bubble["side"] = prep_side
        prep_side = str(prep.get("side") or "").upper()
        if prep_side in ("CE", "PE") and side_u in ("CE", "PE") and prep_side != side_u:
            bubble = dict(bubble)
            if bubble.get("active"):
                bubble["reason"] = "prep_side_mismatch"

    # Spot-near-L gate from m1 (entry only when underlying tags locked magnet)
    if prep and prep.get("allow_1m_entry") is False and str(prep.get("reason") or "") == "wait_spot_near_L":
        pass  # handled in ok/reason below


    sl_info = resolve_premium_sl(
        az=az,
        side=side_u,
        spot=spot,
        entry=e,
        delta=delta,
        seed=seed,
        ladder=ladder,
    )
    p_next = estimate_p_next(entry=e, target=t, delta=delta, room_pts=_num(bubble.get("room_pts")))

    bars = list(candles_1m or [])
    if not bars and _num(strike) > 0 and side_u in ("CE", "PE"):
        bars = load_1m_candles(symbol=symbol, strike=strike, side=side_u)

    pull = detect_pullback_entry(bars, e) if e > 0 else {"ok": False, "pullback": False, "vol_ok": False, "reason": "no_entry"}
    ob = detect_premium_ob(bars, level=e) if e > 0 else {"ok": False, "reason": "no_entry"}
    rr_ok = bool(
        t <= 0
        or _num(sl_info.get("sl_pts")) <= 0
        or (t - e) / max(_num(sl_info.get("sl_pts")), 1e-6) >= RR_MIN
    )

    entry_lbl = gann_step_label(side_u, int(step.get("step") or 0))
    target_lbl = gann_step_label(side_u, int(step.get("step") or 0) + 1) if step.get("has_next") else ""
    step_tag = f"{entry_lbl}→{target_lbl}" if entry_lbl and target_lbl else (entry_lbl or "")

    mark = _num(ltp)
    tol = square_tol(e) if e > 0 else 0.5
    # Past root without a confirmed 1m pullback → never arm BUY (no chase)
    chased = bool(e > 0 and mark > e + tol and not pull.get("ok"))

    ok = False
    reason = str(bubble.get("reason") or "idle")
    if prep and str(prep.get("reason") or "") == "EXPANSION_CAPACITY_INSUFFICIENT":
        reason = "EXPANSION_CAPACITY_INSUFFICIENT"
    elif prep and prep.get("status") in ("INVALID",) and prep.get("mode") not in ("", "IDLE", None):
        reason = f"prep_{prep.get('reason') or 'invalid'}"
    elif prep and not prep.get("allow_1m_entry") and prep.get("status") in ("PREPARE", "VALID", "IDLE"):
        if str(prep.get("reason") or "") == "wait_spot_near_L":
            reason = "wait_spot_near_L"
        elif str(prep.get("reason") or "") in ("wait_reject_delta",) or "REJECT_DELTA" in str(prep.get("reason") or ""):
            reason = "wait_reject_delta"
        elif prep.get("status") == "PREPARE" or prep.get("mode") in ("CONTRACTION", "EXPANSION_WAIT", "PRESS"):
            reason = "wait_m1_break"
        elif not prep.get("allow_1m_entry"):
            reason = "wait_m1_entry"
    elif not bubble.get("active") and str(bubble.get("status") or "").upper() not in ("ACTIVE",):
        reason = "no_bubble" if reason in ("waiting_azone", "phase_not_eligible", "no_setup", "prepare_mid") else reason
    elif not step.get("has_next") or t <= 0:
        reason = "no_next_gann"
    elif chased:
        reason = "chase_past_gann"
    elif not rr_ok and sl_info.get("sl_source") != "gann_seed_m1":
        reason = "az_sl_too_wide"
    elif p_next < 0.85:
        reason = "p_next_low"
    elif not pull.get("ok"):
        reason = str(pull.get("reason") or "wait_pullback")
    elif not ob.get("ok"):
        reason = str(ob.get("reason") or "wait_ob")
    else:
        ok = True
        reason = "square_entry_ok"

    plan = {
        "strike": round(_num(strike), 2) if _num(strike) else None,
        "side": side_u,
        "entry": round(e, 2),
        "target": round(t, 2) if t else None,
        "sl": sl_info.get("sl"),
        "sl_source": sl_info.get("sl_source"),
        "sl_index": sl_info.get("sl_index"),
        "sl_pts": sl_info.get("sl_pts"),
        "ltp": round(_num(ltp), 2),
        "ladder_brief": ladder.get("tradeable") or ladder.get("squares"),
        "gann_step": int(step.get("step") or 0),
        "gann_entry_label": entry_lbl,
        "gann_target_label": target_lbl,
        "step_tag": step_tag,
        "gann1": ladder.get("gann1"),
        "gann2": ladder.get("gann2"),
        "gann3": ladder.get("gann3"),
        "gann4": ladder.get("gann4"),
        "chased": chased,
        "frozen_entry": bool(frozen_e > 0 and abs(e - frozen_e) < 1e-6),
    }

    return {
        "ok": ok,
        "reason": reason,
        "side": side_u,
        "strike": plan["strike"],
        "bubble_active": bool(bubble.get("active")),
        "move_bubble": bubble,
        "ladder": ladder,
        "gann_step": plan["gann_step"],
        "step_tag": step_tag,
        "entry": plan["entry"],
        "target": plan["target"],
        "sl": plan["sl"],
        "sl_index": plan["sl_index"],
        "sl_pts": plan["sl_pts"],
        "sl_source": plan["sl_source"],
        "p_next": p_next,
        "rr": round((t - e) / max(_num(sl_info.get("sl_pts")), 1e-6), 3) if t > 0 and _num(sl_info.get("sl_pts")) > 0 else None,
        "pullback": bool(pull.get("pullback")),
        "vol_ok": bool(pull.get("vol_ok")),
        "ob_ok": bool(ob.get("ok")),
        "pull_detail": pull,
        "ob_detail": ob,
        "premium_plan": plan,
        "location": bubble.get("location"),
        "chased": chased,
        "bubble_prep": prep or None,
    }


def evaluate_best_side(
    *,
    az: Dict[str, Any],
    preferred_side: str,
    seed_ce: float,
    seed_pe: float,
    ltp_ce: float,
    ltp_pe: float,
    strike: float,
    delta_ce: float = 0.5,
    delta_pe: float = 0.5,
    spot: float = 0.0,
    sess_bubble: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
    symbol: str = "NIFTY",
    filled: bool = False,
    bubble_prep: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Score CE and PE square steps; keep preferred side sticky unless other is ok or walking further."""
    pref = str(preferred_side or "").upper()
    results: Dict[str, Dict[str, Any]] = {}
    for side, seed, ltp, delta in (
        ("CE", seed_ce, ltp_ce, delta_ce),
        ("PE", seed_pe, ltp_pe, delta_pe),
    ):
        if _num(seed) <= 0 and _num(ltp) <= 0:
            continue
        az_side = dict(az or {})
        az_side["side"] = side
        az_side["allowed_side"] = side
        # Sticky bubble side: only persist sess when evaluating that side
        sess = sess_bubble if str((sess_bubble or {}).get("side") or "").upper() in ("", side) else None
        results[side] = evaluate(
            az=az_side,
            side=side,
            seed=_num(seed) or _num(ltp),
            ltp=_num(ltp) or _num(seed),
            strike=strike,
            delta=delta,
            spot=spot,
            sess_bubble=sess,
            now=now,
            symbol=symbol,
            filled=filled and str((sess_bubble or {}).get("side") or "").upper() == side,
            bubble_prep=bubble_prep,
        )

    def _score(out: Dict[str, Any]) -> float:
        if not out:
            return -1.0
        sc = 0.0
        if out.get("ok"):
            sc += 100.0
        if out.get("bubble_active"):
            sc += 20.0
        sc += min(20.0, _num(out.get("p_next")) * 10.0)
        sc += min(10.0, _num(out.get("gann_step")))
        if out.get("pullback"):
            sc += 5.0
        if out.get("ob_ok"):
            sc += 5.0
        return sc

    if not results:
        return {
            "ok": False,
            "reason": "no_side",
            "bubble_active": False,
            "move_bubble": {"active": False, "status": "IDLE", "reason": "no_side"},
            "premium_plan": None,
            "both": {},
        }

    # Prefer sticky / preferred if it's ok or active with a valid step
    chosen_side = pref if pref in results else next(iter(results))
    best_side = max(results.keys(), key=lambda s: _score(results[s]))
    pref_out = results.get(pref) if pref in results else None
    if pref_out and (pref_out.get("ok") or (pref_out.get("bubble_active") and _num(pref_out.get("entry")) > 0)):
        # Switch only if other side is ok and preferred is not
        if not pref_out.get("ok") and results.get(best_side, {}).get("ok"):
            chosen_side = best_side
        else:
            chosen_side = pref
    else:
        chosen_side = best_side

    out = dict(results[chosen_side])
    out["both"] = {
        s: {
            "ok": r.get("ok"),
            "reason": r.get("reason"),
            "step_tag": r.get("step_tag"),
            "entry": r.get("entry"),
            "target": r.get("target"),
            "p_next": r.get("p_next"),
            "bubble_active": r.get("bubble_active"),
            "location": r.get("location"),
        }
        for s, r in results.items()
    }
    out["chosen_side"] = chosen_side
    return out
