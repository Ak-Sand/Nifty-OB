"""1-minute setup engine — primary bubble brain for square scalps.

Keeps A-Zone / CPR as magnets only (no 1H trend permission). Continuously
processes index 1m candles: level state vs CPR+A-Zone (+ vol / OB / OI),
forecasts the next 15×1m index range, and emits a bubble gate + live commentary.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional, Tuple

# Confluence score to ARMED / ACTIVE
SCORE_ARM = int(os.environ.get("M1_SCORE_ARM", "6") or 6)
SCORE_ACTIVE = int(os.environ.get("M1_SCORE_ACTIVE", "7") or 7)
HOLD_BARS = int(os.environ.get("M1_HOLD_BARS", "3") or 3)
LEVEL_TOL_PCT = float(os.environ.get("M1_LEVEL_TOL", "0.00035") or 0.00035)
MERGE_PTS = float(os.environ.get("M1_MERGE_PTS", "8") or 8)
MIN_TRAVEL_ATR = float(os.environ.get("M1_MIN_TRAVEL_ATR", "1.2") or 1.2)
MAGNET_LOCK_SEC = float(os.environ.get("M1_MAGNET_LOCK_SEC", "900") or 900)
EXPANSION_SLIP_PTS = float(os.environ.get("M1_EXPANSION_SLIP", "5") or 5)
SPOT_NEAR_L_ATR = float(os.environ.get("M1_SPOT_NEAR_L_ATR", "0.2") or 0.2)


def _num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return float(default)
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _bar_time(b: Dict[str, Any]) -> int:
    t = b.get("time") or b.get("timestamp") or b.get("ts")
    try:
        n = int(float(t))
    except (TypeError, ValueError):
        return 0
    if n > 10_000_000_000:
        n //= 1000
    return n


def _tol(price: float) -> float:
    px = max(_num(price), 1.0)
    return max(3.0, px * LEVEL_TOL_PCT)


def atr_1m(bars: List[Dict[str, Any]], lookback: int = 14) -> float:
    rows = [b for b in (bars or []) if _num(b.get("high")) > 0 and _num(b.get("low")) > 0]
    if len(rows) < 2:
        return 0.0
    window = rows[-max(2, lookback) :]
    trs: List[float] = []
    for i, b in enumerate(window):
        h, l, c = _num(b.get("high")), _num(b.get("low")), _num(b.get("close"))
        prev_c = _num(window[i - 1].get("close")) if i > 0 else c
        trs.append(max(h - l, abs(h - prev_c), abs(l - prev_c)))
    if not trs:
        return 0.0
    return sum(trs) / len(trs)


def collect_magnets(
    *,
    az: Optional[Dict[str, Any]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
    oi: Optional[Dict[str, Any]] = None,
    order_blocks: Optional[List[Any]] = None,
) -> List[Dict[str, Any]]:
    """Whitelist magnets only: daily/weekly CPR + PDH/PDL/PWH/PWL (no AZ/BE/OI/OB)."""
    # az / oi / order_blocks kept in signature for callers; intentionally unused as price magnets.
    _ = (az, oi, order_blocks)
    from gann.level_lifecycle import collect_whitelist_magnets
    return collect_whitelist_magnets(cpr_rules=cpr_rules)


def nearest_magnet(spot: float, magnets: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    px = _num(spot)
    if px <= 0 or not magnets:
        return None
    best = None
    best_d = 1e18
    for m in magnets:
        d = abs(_num(m.get("price")) - px)
        if d < best_d:
            best_d = d
            best = m
    return dict(best) if best else None


def _median(vals: List[float]) -> float:
    xs = sorted(v for v in vals if v is not None)
    if not xs:
        return 0.0
    return xs[len(xs) // 2]


def volume_spike(bars: List[Dict[str, Any]], lookback: int = 20) -> Dict[str, Any]:
    rows = list(bars or [])
    if len(rows) < 5:
        return {"ok": False, "spike": False, "ratio": 0.0}
    vols = [_num(b.get("volume") or b.get("vol")) for b in rows[-lookback:]]
    last = vols[-1] if vols else 0.0
    base = _median(vols[:-1]) if len(vols) > 1 else last
    ratio = (last / base) if base > 0 else 0.0
    return {
        "ok": True,
        "spike": bool(ratio >= 1.6 and last > 0),
        "ratio": round(ratio, 2),
        "last": round(last, 1),
        "median": round(base, 1),
    }


def micro_bias(bars: List[Dict[str, Any]], lookback: int = 12) -> Dict[str, Any]:
    rows = [b for b in (bars or []) if _num(b.get("close")) > 0][-lookback:]
    if len(rows) < 4:
        return {"bias": "NONE", "score": 0.0, "structure": "THIN"}
    highs = [_num(b.get("high")) for b in rows]
    lows = [_num(b.get("low")) for b in rows]
    closes = [_num(b.get("close")) for b in rows]
    hh = highs[-1] >= max(highs[:-1]) * 0.999
    hl = lows[-1] >= min(lows[:-3])
    ll = lows[-1] <= min(lows[:-1]) * 1.001
    lh = highs[-1] <= max(highs[:-3])
    up = closes[-1] > closes[0] and (hh or hl)
    down = closes[-1] < closes[0] and (ll or lh)
    if up and not down:
        return {"bias": "UP", "score": 0.55 + min(0.4, abs(closes[-1] - closes[0]) / max(closes[0] * 0.001, 1)), "structure": "HH_HL" if hh and hl else "UP"}
    if down and not up:
        return {"bias": "DOWN", "score": -(0.55 + min(0.4, abs(closes[-1] - closes[0]) / max(closes[0] * 0.001, 1))), "structure": "LH_LL" if lh and ll else "DOWN"}
    return {"bias": "CHOP", "score": 0.0, "structure": "CHOP"}


def classify_level_state(
    bars: List[Dict[str, Any]],
    level: float,
    *,
    atr: float = 0.0,
) -> Dict[str, Any]:
    """WATCH → PRESS → BREAK → HOLD_BEYOND → RETEST → REJECT | RECLAIM."""
    L = _num(level)
    rows = [b for b in (bars or []) if _num(b.get("high")) > 0][-40:]
    if L <= 0 or len(rows) < 3:
        return {
            "state": "WATCH",
            "side": "",
            "hold_bars": 0,
            "touches": 0,
            "reason": "thin_or_no_level",
        }
    tol = max(_tol(L), atr * 0.35 if atr > 0 else 0.0)
    closes = [_num(b.get("close")) for b in rows]
    highs = [_num(b.get("high")) for b in rows]
    lows = [_num(b.get("low")) for b in rows]
    last_c, last_h, last_l = closes[-1], highs[-1], lows[-1]

    touches = 0
    for i in range(max(0, len(rows) - 20), len(rows)):
        if lows[i] <= L + tol and highs[i] >= L - tol:
            touches += 1

    # Determine break direction from recent closes relative to level
    beyond_down = sum(1 for c in closes[-8:] if c < L - tol)
    beyond_up = sum(1 for c in closes[-8:] if c > L + tol)
    break_side = ""
    if beyond_down >= 2 and last_c < L - tol:
        break_side = "DOWN"
    elif beyond_up >= 2 and last_c > L + tol:
        break_side = "UP"

    # Hold count consecutive closes beyond
    hold = 0
    if break_side == "DOWN":
        for c in reversed(closes):
            if c < L - tol:
                hold += 1
            else:
                break
    elif break_side == "UP":
        for c in reversed(closes):
            if c > L + tol:
                hold += 1
            else:
                break

    # Press: trading into level from one side without sustained break
    press = False
    if not break_side:
        if last_l <= L + tol and last_c >= L - tol and closes[-3] > L:
            press = True  # pressing from above (support test)
            break_side = "DOWN"  # pressure direction
        elif last_h >= L - tol and last_c <= L + tol and closes[-3] < L:
            press = True
            break_side = "UP"

    # Retest: was beyond, now tagging level from break side
    was_beyond = False
    if break_side == "DOWN" or any(c < L - tol for c in closes[-15:-3]):
        was_beyond = any(c < L - tol for c in closes[-15:-2])
    if break_side == "UP" or any(c > L + tol for c in closes[-15:-3]):
        was_beyond = was_beyond or any(c > L + tol for c in closes[-15:-2])

    retest = False
    reject = False
    reclaim = False
    if was_beyond and hold >= 1:
        if last_c < L - tol:
            # still below: check if wick tagged level from below
            if last_h >= L - tol and last_c < L - tol * 0.5:
                retest = True
                reject = True  # failed reclaim = reject for PE
            elif any(highs[i] >= L - tol and closes[i] < L - tol for i in range(-5, 0)):
                retest = True
                reject = True
        elif last_c > L + tol:
            if last_l <= L + tol and last_c > L + tol * 0.5:
                retest = True
                reject = True  # failed reclaim from above = reject for CE
            elif any(lows[i] <= L + tol and closes[i] > L + tol for i in range(-5, 0)):
                retest = True
                reject = True

    # Reclaim: close back through *against* the break direction
    if was_beyond and break_side == "DOWN" and last_c > L + tol:
        reclaim = True
        reject = False
    elif was_beyond and break_side == "UP" and last_c < L - tol:
        reclaim = True
        reject = False

    state = "WATCH"
    if reclaim:
        state = "RECLAIM"
    elif reject and retest:
        state = "REJECT"
    elif retest:
        state = "RETEST"
    elif hold >= HOLD_BARS:
        state = "HOLD_BEYOND"
    elif break_side and (hold >= 1 or (last_c < L - tol or last_c > L + tol)):
        # Expand bar through level
        last_rng = last_h - last_l
        med_rng = _median([highs[i] - lows[i] for i in range(-12, -1)])
        if last_rng >= med_rng * 1.35 and (
            (break_side == "DOWN" and last_c < L - tol)
            or (break_side == "UP" and last_c > L + tol)
        ):
            state = "BREAK"
        elif hold >= 1:
            state = "BREAK"
        else:
            state = "PRESS" if press else "BREAK"
    elif press:
        state = "PRESS"
    elif touches >= 2:
        state = "WATCH"

    return {
        "state": state,
        "side": break_side,  # DOWN → PE continuation, UP → CE
        "hold_bars": hold,
        "touches": touches,
        "tol": round(tol, 2),
        "retest": retest,
        "reject": reject,
        "reclaim": reclaim,
        "reason": state.lower(),
    }


def _ob_aligned(
    order_blocks: Optional[List[Any]],
    *,
    level: float,
    bias_side: str,
    spot: float,
) -> bool:
    L = _num(level)
    px = _num(spot)
    want = str(bias_side or "").upper()
    for ob in (order_blocks or [])[:16]:
        if not isinstance(ob, dict):
            continue
        zlo = _num(ob.get("zone_low") or ob.get("low"))
        zhi = _num(ob.get("zone_high") or ob.get("high"))
        if zlo <= 0 or zhi <= 0:
            continue
        mid = (zlo + zhi) / 2.0
        if abs(mid - L) > max(40.0, _tol(L) * 8) and abs(mid - px) > 50:
            continue
        tip = str(ob.get("type") or ob.get("side") or ob.get("bias") or "").upper()
        if want == "PE" and ("BEAR" in tip or tip in ("PE", "SUPPLY", "SELL")):
            return True
        if want == "CE" and ("BULL" in tip or tip in ("CE", "DEMAND", "BUY")):
            return True
        # Geometry: OB above price for PE continuation, below for CE
        if want == "PE" and mid >= px - 5:
            return True
        if want == "CE" and mid <= px + 5:
            return True
    return False


def _oi_aligned(oi: Optional[Dict[str, Any]], *, bias_side: str, level: float) -> Tuple[bool, str]:
    oi = oi if isinstance(oi, dict) else {}
    L = _num(level)
    side = str(bias_side or "").upper()
    ctx = str(oi.get("context") or "").upper()
    sup = _num(oi.get("support"))
    res = _num(oi.get("resist"))
    if side == "PE":
        if res > 0 and abs(res - L) <= max(MERGE_PTS * 2, _tol(L) * 6):
            return True, "oi_resist_at_level"
        if ctx in ("RESISTIVE", "SQUEEZE"):
            return True, "oi_resistive"
    if side == "CE":
        if sup > 0 and abs(sup - L) <= max(MERGE_PTS * 2, _tol(L) * 6):
            return True, "oi_support_at_level"
        if ctx in ("SUPPORTIVE", "SQUEEZE"):
            return True, "oi_supportive"
    return False, ""


def score_setup(
    *,
    level_state: Dict[str, Any],
    vol: Dict[str, Any],
    micro: Dict[str, Any],
    ob_ok: bool,
    oi_ok: bool,
    travel_ok: bool,
    path: str,
) -> Tuple[int, List[str]]:
    score = 0
    evidence: List[str] = []
    st = str(level_state.get("state") or "")
    if st in ("BREAK", "HOLD_BEYOND", "RETEST", "REJECT"):
        score += 2
        evidence.append(f"level_{st.lower()}")
    if st == "HOLD_BEYOND" and int(level_state.get("hold_bars") or 0) >= HOLD_BARS:
        score += 2
        evidence.append(f"hold_{level_state.get('hold_bars')}")
    if st == "REJECT":
        score += 2
        evidence.append("retest_reject")
    if vol.get("spike"):
        score += 1
        evidence.append("vol_spike")
    if ob_ok:
        score += 1
        evidence.append("ob_align")
    if oi_ok:
        score += 1
        evidence.append("oi_align")
    if travel_ok:
        score += 2
        evidence.append("room_15m")
    if path == "CHOP":
        score -= 2
        evidence.append("chop_penalty")
    if st == "RECLAIM":
        score -= 2
        evidence.append("reclaim")
    # Micro agreement
    brk = str(level_state.get("side") or "")
    mb = str(micro.get("bias") or "")
    if (brk == "DOWN" and mb == "DOWN") or (brk == "UP" and mb == "UP"):
        score += 1
        evidence.append("micro_agree")
    return int(score), evidence


def forecast_next_15(
    bars: List[Dict[str, Any]],
    *,
    level: float,
    level_state: Dict[str, Any],
    micro: Dict[str, Any],
    atr: float,
) -> Dict[str, Any]:
    """Probable index box for the next 15 one-minute bars."""
    rows = list(bars or [])
    last_c = _num(rows[-1].get("close")) if rows else 0.0
    L = _num(level)
    st = str(level_state.get("state") or "WATCH")
    brk = str(level_state.get("side") or "")
    mb = str(micro.get("bias") or "CHOP")
    a = atr if atr > 0 else max(5.0, abs(last_c) * 0.0004)
    travel = max(a * MIN_TRAVEL_ATR, a * 1.0)

    bias = "NONE"
    path = "CHOP"
    if st == "RECLAIM":
        path = "MEAN_REVERT"
        bias = "CE" if brk == "DOWN" else ("PE" if brk == "UP" else "NONE")
    elif st in ("REJECT", "HOLD_BEYOND", "BREAK", "RETEST"):
        path = "CONTINUATION"
        if brk == "DOWN" or (not brk and mb == "DOWN"):
            bias = "PE"
        elif brk == "UP" or (not brk and mb == "UP"):
            bias = "CE"
    elif st == "PRESS" and mb in ("UP", "DOWN"):
        path = "CONTINUATION"
        bias = "PE" if mb == "DOWN" else "CE"
    elif mb in ("UP", "DOWN") and st == "WATCH":
        path = "CONTINUATION"
        bias = "CE" if mb == "UP" else "PE"
        travel *= 0.7

    if bias == "PE":
        range_hi = max(L, last_c) if L > 0 else last_c + a * 0.3
        range_lo = min(last_c, L if L > 0 else last_c) - travel
        if L > 0 and last_c < L:
            range_hi = L + a * 0.25
    elif bias == "CE":
        range_lo = min(L, last_c) if L > 0 else last_c - a * 0.3
        range_hi = max(last_c, L if L > 0 else last_c) + travel
        if L > 0 and last_c > L:
            range_lo = L - a * 0.25
    else:
        range_lo = last_c - a
        range_hi = last_c + a

    width = max(0.0, range_hi - range_lo)
    travel_ok = width >= a * MIN_TRAVEL_ATR and path == "CONTINUATION" and bias in ("CE", "PE")
    conf = 0.35
    if st in ("HOLD_BEYOND", "REJECT"):
        conf += 0.25
    if st == "BREAK":
        conf += 0.15
    if mb in ("UP", "DOWN") and (
        (bias == "PE" and mb == "DOWN") or (bias == "CE" and mb == "UP")
    ):
        conf += 0.15
    if travel_ok:
        conf += 0.1
    if path == "CHOP":
        conf = min(conf, 0.4)
    conf = max(0.0, min(0.95, conf))

    return {
        "bias": bias,
        "path": path,
        "range_lo": round(range_lo, 2),
        "range_hi": round(range_hi, 2),
        "width": round(width, 2),
        "travel_ok": bool(travel_ok),
        "confidence": round(conf, 2),
        "atr_1m": round(a, 2),
        "horizon_bars": 15,
    }


def bubble_lifecycle(
    *,
    level_state: Dict[str, Any],
    forecast: Dict[str, Any],
    score: int,
) -> str:
    st = str(level_state.get("state") or "WATCH")
    path = str(forecast.get("path") or "CHOP")
    bias = str(forecast.get("bias") or "NONE")
    if path == "CHOP" or bias not in ("CE", "PE") or st == "RECLAIM":
        if st in ("PRESS", "BREAK"):
            return "FORMING"
        return "IDLE"
    if st == "REJECT" and score >= SCORE_ACTIVE:
        return "ACTIVE"
    if st in ("HOLD_BEYOND", "RETEST") and score >= SCORE_ARM and forecast.get("travel_ok"):
        return "ARMED" if st != "REJECT" else "ACTIVE"
    if st in ("BREAK", "PRESS", "HOLD_BEYOND") and score >= max(3, SCORE_ARM - 2):
        return "FORMING" if score < SCORE_ARM else "ARMED"
    if st in ("BREAK", "PRESS"):
        return "FORMING"
    return "IDLE"


def build_commentary(
    *,
    magnet: Optional[Dict[str, Any]],
    level_state: Dict[str, Any],
    forecast: Dict[str, Any],
    bubble: str,
    score: int,
    evidence: List[str],
    vol: Dict[str, Any],
) -> str:
    lab = str((magnet or {}).get("label") or "level")
    px = _num((magnet or {}).get("price"))
    st = str(level_state.get("state") or "WATCH")
    brk = str(level_state.get("side") or "")
    bias = str(forecast.get("bias") or "NONE")
    path = str(forecast.get("path") or "CHOP")
    lo = forecast.get("range_lo")
    hi = forecast.get("range_hi")
    hold = int(level_state.get("hold_bars") or 0)
    level_bit = f"{lab}@{px:.0f}" if px else (lab if magnet else "no magnet")
    bits = [level_bit, st]
    if brk:
        bits.append(brk)
    if hold and st in ("BREAK", "HOLD_BEYOND"):
        bits.append(f"hold {hold}m")
    if vol.get("spike"):
        bits.append("vol↑")
    bits.append(f"→ {bias}/{path}")
    bits.append(f"box {lo}-{hi}" if lo is not None and hi is not None else "box —")
    bits.append(f"bub {bubble}")
    bits.append(f"sc {score}")
    # Short human line
    if not magnet:
        human = "No nearby CPR/A-Zone magnet yet — waiting 1m structure"
    else:
        human = {
            "WATCH": f"Watching {lab} — no break yet",
            "PRESS": f"Pressing {lab} from {'above' if brk == 'DOWN' else 'below'}",
            "BREAK": f"{lab} break {brk or ''} — wait hold".strip(),
            "HOLD_BEYOND": f"{lab} held beyond ({hold}m) — wait retest",
            "RETEST": f"Retest {lab} — need reject",
            "REJECT": f"{lab} reject → {bias} continuation",
            "RECLAIM": f"{lab} reclaimed — abort continuation",
        }.get(st, f"{lab} {st}")
    if evidence:
        human += f" [{', '.join(evidence[:4])}]"
    return f"{human} · {' · '.join(str(b) for b in bits if b)}"


def _next_magnet_beyond(
    spot: float,
    locked_price: float,
    magnets: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Nearest whitelist magnet past locked L in the direction of spot travel."""
    px = _num(spot)
    L = _num(locked_price)
    if px <= 0 or L <= 0:
        return None
    try:
        merge = float(MERGE_PTS)
    except Exception:
        merge = 3.0
    cands: List[Dict[str, Any]] = []
    if px > L + merge:
        for m in magnets or []:
            mp = _num(m.get("price"))
            if mp > L + merge:
                cands.append(m)
        if not cands:
            return None
        return min(cands, key=lambda m: _num(m.get("price")))
    if px < L - merge:
        for m in magnets or []:
            mp = _num(m.get("price"))
            if 0 < mp < L - merge:
                cands.append(m)
        if not cands:
            return None
        return max(cands, key=lambda m: _num(m.get("price")))
    return None


def lock_stale_vs_next(
    *,
    spot: float,
    locked: Dict[str, Any],
    magnets: List[Dict[str, Any]],
) -> bool:
    """True when spot has left locked L for a nearer next CPR/PD magnet (e.g. R2→R3)."""
    L = _num(locked.get("price"))
    px = _num(spot)
    if L <= 0 or px <= 0:
        return False
    try:
        from gann.level_lifecycle import chase_max_pts, touch_band
        max_dist = chase_max_pts()
        band = touch_band(px, 0.0) * 2.5
    except Exception:
        max_dist, band = 120.0, 20.0
    dist_L = abs(px - L)
    # Far beyond chase window — lock is dead
    if dist_L > max_dist:
        return True
    nxt = _next_magnet_beyond(px, L, magnets)
    if not nxt:
        return False
    nxt_px = _num(nxt.get("price"))
    # Spot closer to next magnet than to locked L, and outside approach band of L
    if dist_L > band and abs(px - nxt_px) + 1e-6 < dist_L:
        return True
    # Already through next magnet (e.g. above R3 while locked on R2)
    if px > L and nxt_px > L and px >= nxt_px - band:
        return True
    if px < L and 0 < nxt_px < L and px <= nxt_px + band:
        return True
    return False


def resolve_locked_magnet(
    *,
    spot: float,
    magnets: List[Dict[str, Any]],
    level_state_probe: Optional[Dict[str, Any]],
    sess_prev: Optional[Dict[str, Any]],
    now_ts: float,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """Latch magnet once PRESS/BREAK until RECLAIM / lock expiry / next-level advance."""
    prev = sess_prev if isinstance(sess_prev, dict) else {}
    locked = prev.get("locked_magnet") if isinstance(prev.get("locked_magnet"), dict) else None
    nearest = nearest_magnet(_num(spot), magnets)
    st = str((level_state_probe or {}).get("state") or "")

    if locked:
        until = _num(locked.get("until"))
        if until > 0 and now_ts > until:
            locked = None
        elif lock_stale_vs_next(spot=_num(spot), locked=locked, magnets=magnets):
            locked = None
        elif str((level_state_probe or {}).get("state") or "") == "RECLAIM" and _num(
            locked.get("price")
        ) > 0:
            # Only reclaim-clear if we were evaluating the locked level
            pass  # handled after classify on locked price

    if locked and _num(locked.get("price")) > 0:
        mag = {
            "price": _num(locked.get("price")),
            "label": locked.get("label") or "LOCKED",
            "kind": locked.get("kind") or "LOCK",
            "locked": True,
        }
        return mag, locked

    # Fresh lock when probe on nearest enters PRESS/BREAK+
    probe_st = str((level_state_probe or {}).get("state") or "")
    if nearest and probe_st in ("PRESS", "BREAK", "HOLD_BEYOND", "RETEST", "REJECT"):
        locked = {
            "price": _num(nearest.get("price")),
            "label": nearest.get("label"),
            "kind": nearest.get("kind"),
            "locked_at": now_ts,
            "until": now_ts + MAGNET_LOCK_SEC,
        }
        mag = dict(nearest)
        mag["locked"] = True
        return mag, locked
    return nearest, {}


def expansion_capacity_ok(
    *,
    forecast: Dict[str, Any],
    room_pts: float,
    need_pts: float,
    gann_entry: float = 0.0,
    gann_target: float = 0.0,
    delta: float = 0.5,
) -> Tuple[bool, float, str]:
    """Require projected box + room >= (T-E)/delta (+ slip)."""
    from gann.square_scalp import need_index_pts

    required = _num(need_pts)
    if required <= 0 and _num(gann_entry) > 0 and _num(gann_target) > _num(gann_entry):
        required = need_index_pts(gann_entry, gann_target, delta)
    required = required + EXPANSION_SLIP_PTS if required > 0 else 0.0
    width = _num(forecast.get("width"))
    room = _num(room_pts)
    if required <= 0:
        # Fall back to ATR travel_ok
        return bool(forecast.get("travel_ok")), required, "atr_fallback"
    # Need either forecast box or magnet room to cover one square
    best = max(width, room)
    ok = best >= required * 0.95
    return ok, required, ("expansion_ok" if ok else "EXPANSION_CAPACITY_INSUFFICIENT")


def build_m1_setup(
    *,
    spot: float,
    candles_1m: Optional[List[Dict[str, Any]]] = None,
    az: Optional[Dict[str, Any]] = None,
    cpr_rules: Optional[Dict[str, Any]] = None,
    order_blocks: Optional[List[Any]] = None,
    oi: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
    room_pts: float = 0.0,
    need_pts: float = 0.0,
    sess_prev: Optional[Dict[str, Any]] = None,
    gann_entry: float = 0.0,
    gann_target: float = 0.0,
    delta: float = 0.5,
    symbol: str = "",
    book_imbalance: float = 0.0,
    regime: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Main entry — returns bubble-prep-compatible dict + commentary."""
    from gann import cvd_lite

    now_ts = float(now if now is not None else time.time())
    bars = sorted(
        [b for b in (candles_1m or []) if isinstance(b, dict) and _bar_time(b) > 0],
        key=_bar_time,
    )
    # Prefer closed bars only if last bar looks incomplete (< 50s old and still forming)
    if bars and _bar_time(bars[-1]) > now_ts - 50:
        closed = bars[:-1]
        if len(closed) >= 8:
            bars = closed

    from gann import frozen_rulebook as frb

    magnets = frb.collect_frozen_magnets(
        az=az,
        cpr_rules=cpr_rules,
        oi=oi,
        order_blocks=order_blocks,
        breakeven=(cpr_rules or {}).get("breakeven") if isinstance(cpr_rules, dict) else None,
    )
    atr = atr_1m(bars)
    _m15_side_hint = frb.trend_side_from_15m(frb.classify_m15_trend(bars))
    magnets = frb.apply_side_magnet_boost(magnets, _m15_side_hint)
    nearest = frb.nearest_magnet_in_play(
        _num(spot), magnets, atr_1m=atr, side=_m15_side_hint,
    )
    probe_level = _num((nearest or {}).get("price"))
    probe_state = classify_level_state(bars, probe_level, atr=atr) if probe_level else {
        "state": "WATCH", "side": "", "hold_bars": 0, "touches": 0
    }

    prev = sess_prev if isinstance(sess_prev, dict) else {}
    sess_lock = dict(prev)
    if prev.get("frozen_locked_magnet"):
        sess_lock["locked_magnet"] = prev.get("frozen_locked_magnet")
    mag, locked_meta = resolve_locked_magnet(
        spot=_num(spot),
        magnets=magnets,
        level_state_probe=probe_state,
        sess_prev=sess_lock,
        now_ts=now_ts,
    )
    level = _num((mag or {}).get("price"))
    level_state = classify_level_state(bars, level, atr=atr) if level else probe_state

    # Clear lock on RECLAIM of locked magnet
    if locked_meta and str(level_state.get("state") or "") == "RECLAIM":
        locked_meta = {}
        mag = nearest
        level = _num((mag or {}).get("price"))
        level_state = classify_level_state(bars, level, atr=atr) if level else level_state

    vol = volume_spike(bars)
    micro = micro_bias(bars)
    forecast = forecast_next_15(
        bars, level=level, level_state=level_state, micro=micro, atr=atr
    )

    bias = str(forecast.get("bias") or "NONE")
    side = bias if bias in ("CE", "PE") else ""
    if not side and str(level_state.get("side")) == "DOWN":
        side = "PE"
    elif not side and str(level_state.get("side")) == "UP":
        side = "CE"
    az = az if isinstance(az, dict) else {}
    if not side and az.get("continuation") and str(az.get("side") or "").upper() in ("CE", "PE"):
        side = str(az.get("side")).upper()
        forecast = dict(forecast)
        forecast["bias"] = side

    # Expansion capacity vs one gann square
    cap_ok, required_pts, cap_reason = expansion_capacity_ok(
        forecast=forecast,
        room_pts=room_pts,
        need_pts=need_pts,
        gann_entry=gann_entry,
        gann_target=gann_target,
        delta=delta,
    )
    forecast = dict(forecast)
    forecast["travel_ok"] = bool(cap_ok)
    forecast["required_pts"] = round(required_pts, 2)
    forecast["expansion_reason"] = cap_reason

    ob_ok = _ob_aligned(order_blocks, level=level, bias_side=side, spot=_num(spot))
    oi_ok, oi_tag = _oi_aligned(oi, bias_side=side, level=level)
    score, evidence = score_setup(
        level_state=level_state,
        vol=vol,
        micro=micro,
        ob_ok=ob_ok,
        oi_ok=oi_ok,
        travel_ok=bool(cap_ok),
        path=str(forecast.get("path") or "CHOP"),
    )
    if oi_tag:
        evidence.append(oi_tag)
    if locked_meta:
        evidence.append("magnet_locked")
    if not cap_ok and required_pts > 0:
        evidence.append("expansion_short")

    # CVD-lite + close location on REJECT
    st_lvl = str(level_state.get("state") or "WATCH")
    delta_gate_ok = True
    delta_tag = ""
    if st_lvl == "REJECT" and side in ("CE", "PE"):
        close_ok, close_tag = cvd_lite.bar_close_imbalance(bars[-1] if bars else None, side)
        cvd_ok, cvd_tag, cvd_roll = cvd_lite.reject_delta_ok(
            side=side,
            symbol=symbol or "",
            book_imbalance=book_imbalance,
        )
        evidence.append(close_tag)
        evidence.append(cvd_tag)
        delta_gate_ok = bool(close_ok and cvd_ok)
        delta_tag = cvd_tag
        if not delta_gate_ok:
            score -= 2
            evidence.append("REJECT_DELTA_WEAK")

    if _num(need_pts) > 0 and _num(room_pts) < _num(need_pts) * 0.75:
        score -= 1
        evidence.append("room_tight")

    bubble = bubble_lifecycle(level_state=level_state, forecast=forecast, score=score)
    # EMA12 runway softens expansion hard-kill (opportunity-first)
    _ema_pre = frb.classify_m15_trend(bars)
    _ema_runway, _ema_runway_det = frb.ema_runway_ok(_ema_pre, spot=_num(spot))
    # Hard block arm/active without expansion capacity — unless EMA12 runway OK
    if bubble in ("ARMED", "ACTIVE") and not cap_ok and required_pts > 0:
        if _ema_runway:
            evidence.append("ema12_runway_keeps_bubble")
        else:
            bubble = "FORMING"
            evidence.append("EXPANSION_CAPACITY_INSUFFICIENT")
    if bubble == "ACTIVE" and not delta_gate_ok:
        bubble = "ARMED"
        evidence.append("wait_reject_delta")

    # Spot-near-L: required for REJECT/retest only — BREAK already-through may be far from L
    from gann.level_lifecycle import break_already_through
    near_l = True
    if level > 0 and atr > 0:
        near_l = abs(_num(spot) - level) <= max(atr * SPOT_NEAR_L_ATR, 3.0)
    already_through = bool(
        side in ("CE", "PE")
        and st_lvl in ("BREAK", "HOLD_BEYOND", "PRESS")
        and break_already_through(_num(spot), level, side, atr_1m=atr)
    )
    if not near_l and bubble == "ACTIVE" and not already_through:
        evidence.append("spot_far_from_L")
    if already_through:
        evidence.append("break_already_through")

    commentary = build_commentary(
        magnet=mag,
        level_state=level_state,
        forecast=forecast,
        bubble=bubble,
        score=score,
        evidence=evidence,
        vol=vol,
    )
    if locked_meta:
        commentary = f"LOCKED {locked_meta.get('label')}@{_num(locked_meta.get('price')):.0f} · " + commentary

    # Map to prep status / gates (square_scalp compatible) — m1 is sole authority
    if not cap_ok and required_pts > 0 and bubble in ("FORMING", "IDLE") and side in ("CE", "PE"):
        if _ema_runway:
            status, mode = "PREPARE", "EMA12_RUNWAY"
            allow_5m, allow_1m = True, False
            reason = "ema12_runway_soft"
            evidence.append(_ema_runway_det or "ema12_runway_overrides_expansion")
        else:
            status, mode = "PREPARE", "EXPANSION_WAIT"
            allow_5m, allow_1m = False, False
            reason = "EXPANSION_CAPACITY_INSUFFICIENT"
    elif bubble == "ACTIVE" and side in ("CE", "PE"):
        status, mode = "VALID", "RETEST_REJECT" if st_lvl == "REJECT" else "BREAK_EXPAND"
        # REJECT still needs near_L; BREAK allows already-through chase
        if st_lvl == "REJECT":
            allow_5m, allow_1m = True, bool(near_l and delta_gate_ok)
            reason = "m1_active" if allow_1m else ("wait_spot_near_L" if not near_l else "wait_reject_delta")
        else:
            allow_5m = True
            allow_1m = bool(delta_gate_ok and (near_l or already_through))
            reason = (
                "m1_active" if allow_1m
                else ("break_already_through" if already_through and not delta_gate_ok
                      else ("wait_spot_near_L" if not near_l and not already_through else "wait_reject_delta"))
            )
            if already_through and allow_1m:
                reason = "break_already_through"
    elif bubble == "ARMED" and side in ("CE", "PE"):
        status, mode = "VALID", "HOLD_BEYOND"
        allow_5m, allow_1m = True, False
        if st_lvl == "HOLD_BEYOND" and int(level_state.get("hold_bars") or 0) >= HOLD_BARS + 2 and (near_l or already_through):
            allow_1m = True
            reason = "m1_armed_hold"
        else:
            reason = "m1_armed_wait_retest"
    elif bubble == "FORMING" and side in ("CE", "PE"):
        status, mode = "PREPARE", "PRESS" if st_lvl == "PRESS" else "BREAK_EXPAND"
        allow_5m, allow_1m = False, False
        reason = "m1_forming"
    elif str(forecast.get("path")) == "CHOP":
        status, mode = "IDLE", "CHOP"
        allow_5m, allow_1m = False, False
        reason = "m1_chop"
        side = side or ""
    else:
        status, mode = "IDLE", "IDLE"
        allow_5m, allow_1m = False, False
        reason = "m1_idle"

    # m1 drives bubble status for MoveBubble projection
    move_status = "IDLE"
    if bubble == "ACTIVE" and allow_5m:
        move_status = "ACTIVE"
    elif bubble in ("ARMED", "FORMING") or status == "PREPARE":
        move_status = "PREPARE"
    elif bubble == "ACTIVE":
        move_status = "PREPARE"

    az_edge = az.get("edge_score") if isinstance(az.get("edge_score"), dict) else {}
    frozen_eval = frb.evaluate_frozen_rules(
        spot=_num(spot),
        candles_1m=bars,
        az=az,
        cpr_rules=cpr_rules,
        order_blocks=order_blocks,
        oi=oi,
        breakeven=(cpr_rules or {}).get("breakeven") if isinstance(cpr_rules, dict) else None,
        edge_score=az_edge,
        sess_prev=prev,
        open_position=False,
        now=now_ts,
        magnet_override=mag,
        level_state_override=level_state,
        magnets_override=magnets,
        locked_meta_override=locked_meta if isinstance(locked_meta, dict) else {},
    )
    if not frozen_eval.get("place_ok"):
        allow_1m = False
        if frozen_eval.get("place_ok") is False and reason in ("m1_active", "m1_armed_hold"):
            reason = "frozen_rules_wait"
    elif frozen_eval.get("place_ok"):
        allow_1m = True
        reason = "frozen_place_ok"

    last_t = _bar_time(bars[-1]) if bars else 0
    same_min = bool(prev.get("bar_time_1m") and int(prev.get("bar_time_1m") or 0) == last_t and last_t > 0)
    quality = "HIGH" if score >= SCORE_ACTIVE + 2 else ("MED" if score >= SCORE_ARM else "LOW")
    reg = regime if isinstance(regime, dict) else {}
    max_squares = int(reg.get("max_squares") or 1)

    return {
        "ok": status in ("VALID", "PREPARE"),
        "engine": "m1_setup",
        "id": f"m1-{side or 'X'}-{last_t}-{int(level) if level else 0}",
        "status": status,
        "mode": mode,
        "side": side,
        "allow_5m_arm": allow_5m,
        "allow_1m_entry": allow_1m,
        "reason": reason,
        "quality": quality,
        "score": score,
        "evidence": evidence,
        "bubble_state": bubble,
        "move_status": move_status,
        "spot_near_L": near_l,
        "delta_gate_ok": delta_gate_ok,
        "delta_tag": delta_tag,
        "locked_magnet": locked_meta or None,
        "reclaim": st_lvl == "RECLAIM",
        "required_pts": round(required_pts, 2),
        "expansion_ok": cap_ok,
        "max_squares": max_squares,
        "regime": reg.get("regime") or "",
        "level": {
            "price": round(level, 2) if level else None,
            "label": (mag or {}).get("label"),
            "kind": (mag or {}).get("kind"),
            "state": st_lvl,
            "break_side": level_state.get("side"),
            "hold_bars": level_state.get("hold_bars"),
            "touches": level_state.get("touches"),
            "locked": bool(locked_meta),
        },
        "forecast": forecast,
        "micro": micro,
        "volume": vol,
        "magnets": [
            {"price": m.get("price"), "label": m.get("label"), "kind": m.get("kind")}
            for m in magnets[:12]
        ],
        "commentary": commentary,
        "bar_time_1m": last_t,
        "bar_time_15m": (last_t // 900) * 900 if last_t else 0,
        "opened_at": _num(prev.get("opened_at"), now_ts) if same_min else now_ts,
        "asof": now_ts,
        "bars_used": len(bars),
        "horizon_min": 15,
        "mins_left": max(0, int(( _num((locked_meta or {}).get("until")) - now_ts) / 60)) if locked_meta else (
            max(0, 15 - ((int(now_ts) % 900) // 60)) if last_t else 15
        ),
        "h1": {"trend": "OFF", "permission": "ALLOW", "reason": "m1_primary"},
        "range_lo": forecast.get("range_lo"),
        "range_hi": forecast.get("range_hi"),
        "path": forecast.get("path"),
        "confidence": forecast.get("confidence"),
        "atr_1m": round(atr, 2),
        "frozen_rulebook": frozen_eval,
        "place_ok": bool(frozen_eval.get("place_ok")),
        "frozen_locked_magnet": frozen_eval.get("frozen_locked_magnet") or locked_meta or None,
    }
