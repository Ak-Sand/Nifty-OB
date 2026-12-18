"""A-Zone engine — 3-month 1H key-level ladder (Arun / Dhan Tamil masterclass).

Pipeline:
  Load ≥90d native 1H → extract keys → stack fixed-H zones on successive keys
  → persist IST-day ladder → active band near spot
  → edge volume/OB/flow score (break vs reject)
  → 15m breakout-pullback (fib 0.3–0.5 / 0.6) OR EDGE_REJECT fade
  → 1H trend gate → premium Gann → buy_ok + ticket.

Conf / funds / paper-live stay outside this module.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from gann.trade_strategy import premium_center, premium_stop, premium_targets

_IST = timezone(timedelta(hours=5, minutes=30))
_LOCK = threading.Lock()
_SESSIONS: Dict[str, Dict[str, Any]] = {}
_H1_CACHE: Dict[str, Dict[str, Any]] = {}
_H1_FETCHER: Optional[Callable[..., Any]] = None

A_ZONE_PCT_LO = float(os.environ.get("A_ZONE_PCT_LO", "0.003") or 0.003)
A_ZONE_PCT_HI = float(os.environ.get("A_ZONE_PCT_HI", "0.004") or 0.004)
A_ZONE_GAP_MIN = float(os.environ.get("A_ZONE_GAP_MIN", "80") or 80)
A_ZONE_GAP_MAX = float(os.environ.get("A_ZONE_GAP_MAX", "100") or 100)
A_ZONE_H1_DAYS = int(os.environ.get("A_ZONE_H1_DAYS", "90") or 90)
A_ZONE_H1_TTL = float(os.environ.get("A_ZONE_H1_TTL", "600") or 600)
TOUCH_PROB_MIN = float(os.environ.get("A_ZONE_TOUCH_MIN", "0.55") or 0.55)
EDGE_TOL_PCT = float(os.environ.get("A_ZONE_EDGE_TOL", "0.00035") or 0.00035)
KEY_CLUSTER_PCT = float(os.environ.get("A_ZONE_KEY_CLUSTER", "0.00025") or 0.00025)
KEY_SNAP_PCT = float(os.environ.get("A_ZONE_KEY_SNAP", "0.00045") or 0.00045)
LADDER_HALF = int(os.environ.get("A_ZONE_LADDER_HALF", "4") or 4)
# Legacy env kept for compatibility; video ladder spaces by 1H keys (not fib×H).
A_ZONE_FIB_GAP = float(os.environ.get("A_ZONE_FIB_GAP", "0") or 0)
# Bump to discard fib-gap day files (schema 2) and rebuild on 1H keys.
LADDER_SCHEMA = 3


def enabled() -> bool:
    return os.environ.get("A_ZONE_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")


def auto_enabled() -> bool:
    return os.environ.get("A_ZONE_AUTO", "1").strip().lower() in ("1", "true", "yes", "on")


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _now_ist(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(_IST)
    if now.tzinfo is None:
        return now.replace(tzinfo=_IST)
    return now.astimezone(_IST)


def _data_dir() -> Path:
    override = os.environ.get("A_ZONE_DATA_DIR", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[1] / "data"


def _ladder_path(symbol: str, day: str) -> Path:
    return _data_dir() / f"a_zone_{str(symbol).upper()}_{day}.json"


def _session(symbol: str) -> Dict[str, Any]:
    sym = str(symbol or "").upper()
    with _LOCK:
        if sym not in _SESSIONS:
            _SESSIONS[sym] = {
                "range": None,
                "ladder": None,
                "day": "",
                "phase": "NO_RANGE",
                "last": {},
            }
        return _SESSIONS[sym]


def reset_session(symbol: Optional[str] = None) -> None:
    with _LOCK:
        if symbol:
            sym = str(symbol).upper()
            _SESSIONS.pop(sym, None)
            _H1_CACHE.pop(sym, None)
        else:
            _SESSIONS.clear()
            _H1_CACHE.clear()


def set_h1_fetcher(fn: Optional[Callable[..., Any]]) -> None:
    """Inject fetch_candles(symbol, interval, days) -> (candles, last_close)."""
    global _H1_FETCHER
    _H1_FETCHER = fn


def load_h1_history(
    symbol: str,
    *,
    days: Optional[int] = None,
    fetcher: Optional[Callable[..., Any]] = None,
    force: bool = False,
) -> List[Dict[str, Any]]:
    """Cached native 1H candles (default 90d)."""
    sym = str(symbol or "").upper()
    lookback = int(days if days is not None else A_ZONE_H1_DAYS)
    lookback = max(5, min(90, lookback))
    now = time.time()
    cached = None
    with _LOCK:
        cached = _H1_CACHE.get(sym)
        if (
            not force
            and isinstance(cached, dict)
            and now - float(cached.get("ts") or 0) < A_ZONE_H1_TTL
            and isinstance(cached.get("candles"), list)
            and cached.get("candles")
        ):
            return list(cached["candles"])

    fn = fetcher or _H1_FETCHER
    candles: List[Dict[str, Any]] = []
    if callable(fn):
        try:
            raw = fn(sym, 60, lookback)
            if isinstance(raw, tuple):
                candles = list(raw[0] or [])
            elif isinstance(raw, list):
                candles = list(raw)
        except Exception:
            candles = []

    with _LOCK:
        if candles:
            _H1_CACHE[sym] = {"ts": now, "candles": candles, "days": lookback}
        elif isinstance(cached, dict) and cached.get("candles"):
            return list(cached["candles"])
    return candles


def _resample_ohlc(candles: List[Dict[str, Any]], minutes: int) -> List[Dict[str, Any]]:
    if not candles or minutes <= 0:
        return []
    buckets: Dict[int, Dict[str, Any]] = {}
    step = minutes * 60
    for row in candles:
        ts = row.get("timestamp") or row.get("time") or row.get("t")
        if ts is None:
            continue
        try:
            if isinstance(ts, (int, float)):
                epoch = int(ts)
                if epoch > 10_000_000_000:
                    epoch //= 1000
            else:
                dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                epoch = int(dt.timestamp())
        except Exception:
            continue
        key = epoch - (epoch % step)
        o = _num(row.get("open"))
        h = _num(row.get("high"))
        l = _num(row.get("low"))
        c = _num(row.get("close"))
        if key not in buckets:
            buckets[key] = {"timestamp": key, "open": o, "high": h, "low": l, "close": c}
        else:
            b = buckets[key]
            b["high"] = max(b["high"], h)
            b["low"] = min(b["low"], l) if b["low"] > 0 else l
            b["close"] = c
    return [buckets[k] for k in sorted(buckets)]


def _gap_bounds(symbol: str) -> Tuple[float, float]:
    sym = str(symbol or "").upper()
    if sym == "SENSEX":
        return A_ZONE_GAP_MIN * 2.5, A_ZONE_GAP_MAX * 3.0
    if sym == "BANKNIFTY":
        return A_ZONE_GAP_MIN * 1.5, A_ZONE_GAP_MAX * 2.0
    return A_ZONE_GAP_MIN, A_ZONE_GAP_MAX


def zone_height(spot: float, symbol: str = "NIFTY") -> float:
    pct = (A_ZONE_PCT_LO + A_ZONE_PCT_HI) / 2.0
    h = _num(spot) * pct
    gap_min, gap_max = _gap_bounds(symbol)
    if h <= 0:
        return gap_min
    return max(gap_min, min(gap_max, h))


def inter_zone_gap(height: float) -> float:
    """Deprecated fib gap helper. Video spacing uses 1H keys; returns 0 unless env set."""
    h = max(_num(height), 1.0)
    ratio = max(0.0, min(1.0, _num(A_ZONE_FIB_GAP, 0.0)))
    if ratio <= 0:
        return 0.0
    return max(1.0, round(h * ratio, 2))


def _zone_height(spot: float, symbol: str = "NIFTY") -> float:
    return zone_height(spot, symbol)


def _cluster_tol(spot: float) -> float:
    return max(5.0, _num(spot) * KEY_CLUSTER_PCT)


def _snap_tol(spot: float) -> float:
    return max(8.0, _num(spot) * KEY_SNAP_PCT)


def extract_h1_keys(
    h1_candles: List[Dict[str, Any]],
    *,
    spot: float = 0.0,
) -> List[Dict[str, Any]]:
    """Cluster 1H wick/open/close/swing prices; score by touches + recency."""
    bars = [b for b in (h1_candles or []) if _num(b.get("high")) > 0 and _num(b.get("low")) > 0]
    if not bars:
        return []
    n = len(bars)
    raw: List[Tuple[float, float, str]] = []
    for i, b in enumerate(bars):
        rec = 0.35 + 0.65 * (i + 1) / max(n, 1)
        o, h, l, c = _num(b.get("open")), _num(b.get("high")), _num(b.get("low")), _num(b.get("close"))
        rng = max(h - l, 1e-6)
        raw.append((h, 1.0 * rec, "high"))
        raw.append((l, 1.0 * rec, "low"))
        raw.append((o, 0.7 * rec, "open"))
        raw.append((c, 0.85 * rec, "close"))
        upper_wick = h - max(o, c)
        lower_wick = min(o, c) - l
        if upper_wick >= 0.35 * rng:
            raw.append((h, 1.25 * rec, "wick_high"))
        if lower_wick >= 0.35 * rng:
            raw.append((l, 1.25 * rec, "wick_low"))
        if 1 <= i < n - 1:
            prev_h, next_h = _num(bars[i - 1].get("high")), _num(bars[i + 1].get("high"))
            prev_l, next_l = _num(bars[i - 1].get("low")), _num(bars[i + 1].get("low"))
            if h >= prev_h and h >= next_h:
                raw.append((h, 1.5 * rec, "swing_high"))
            if l <= prev_l and l <= next_l:
                raw.append((l, 1.5 * rec, "swing_low"))

    spot_n = _num(spot) or _num(bars[-1].get("close"))
    tol = _cluster_tol(spot_n)
    raw.sort(key=lambda x: x[0])
    clusters: List[Dict[str, Any]] = []
    for px, w, kind in raw:
        if px <= 0:
            continue
        if clusters and abs(px - clusters[-1]["price"]) <= tol:
            cl = clusters[-1]
            total_w = cl["score"] + w
            cl["price"] = (cl["price"] * cl["score"] + px * w) / max(total_w, 1e-9)
            cl["score"] = total_w
            cl["touches"] = int(cl["touches"]) + 1
            kinds = cl.setdefault("kinds", [])
            if kind not in kinds:
                kinds.append(kind)
        else:
            clusters.append({"price": px, "score": w, "touches": 1, "kinds": [kind]})

    for cl in clusters:
        dist = abs(cl["price"] - spot_n)
        prox = 1.0 / (1.0 + dist / max(spot_n * 0.01, 50.0))
        cl["score"] = round(float(cl["score"]) * (0.65 + 0.35 * prox), 4)
        cl["price"] = round(float(cl["price"]), 2)
    clusters.sort(key=lambda c: (-c["score"], abs(c["price"] - spot_n)))
    return clusters


def _nearest_key(price: float, keys: List[Dict[str, Any]], tol: float) -> Optional[Dict[str, Any]]:
    if not keys:
        return None
    best = min(keys, key=lambda k: abs(_num(k.get("price")) - price))
    if abs(_num(best.get("price")) - price) <= tol:
        return best
    return None


def _snap_price(price: float, keys: List[Dict[str, Any]], tol: float) -> Tuple[float, Optional[float]]:
    hit = _nearest_key(price, keys, tol)
    if hit:
        return _num(hit.get("price")), _num(hit.get("price"))
    return round(price, 2), None


def _mk_zone(
    lo: float,
    hi: float,
    zid: int,
    h: float,
    snapped: Optional[List[Optional[float]]] = None,
) -> Dict[str, Any]:
    lo_r, hi_r = round(min(lo, hi), 2), round(max(lo, hi), 2)
    if hi_r - lo_r < 1:
        hi_r = round(lo_r + h, 2)
    hits = [p for p in (snapped or []) if p is not None]
    return {
        "id": zid,
        "low": lo_r,
        "high": hi_r,
        "eq_50": round((lo_r + hi_r) / 2.0, 2),
        "height": round(hi_r - lo_r, 2),
        "keys_hit": hits,
        "score": len(hits),
    }


def _repair_nonoverlap(zones: List[Dict[str, Any]], h: float, g: float = 0.0) -> List[Dict[str, Any]]:
    """Sort low→high; keep fixed H; push up only enough to clear overlap (min gap g)."""
    if not zones:
        return []
    ordered = sorted(zones, key=lambda z: (_num(z.get("low")), _num(z.get("high"))))
    fixed: List[Dict[str, Any]] = []
    min_g = max(0.0, _num(g))
    for i, z in enumerate(ordered):
        lo = _num(z.get("low"))
        if i > 0:
            min_lo = _num(fixed[-1].get("high")) + min_g
            if lo < min_lo - 1e-9:
                lo = min_lo
        hi = lo + h
        nz = _mk_zone(lo, hi, i, h, list(z.get("keys_hit") or []))
        fixed.append(nz)
    return fixed


def _anchor_zone_on_key(key_px: float, h: float, spot: float) -> Tuple[float, float]:
    """Sit fixed-H rectangle on a 1H key (key = lower edge below spot, upper edge above)."""
    kp = _num(key_px)
    if kp <= 0 or h <= 0:
        return 0.0, 0.0
    if kp >= _num(spot):
        hi, lo = kp, kp - h
    else:
        lo, hi = kp, kp + h
    if hi <= lo:
        lo, hi = kp - h / 2.0, kp + h / 2.0
    return round(lo, 2), round(hi, 2)


def _overlaps(lo: float, hi: float, zones: List[Dict[str, Any]]) -> bool:
    for z in zones:
        zlo, zhi = _num(z.get("low")), _num(z.get("high"))
        if hi > zlo + 1e-9 and lo < zhi - 1e-9:
            return True
    return False


def build_zone_ladder(
    *,
    symbol: str,
    spot: float,
    h1_candles: Optional[List[Dict[str, Any]]] = None,
    keys: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Video ladder: fixed-H zones on successive 1H keys (gap = natural key spacing)."""
    sym = str(symbol or "").upper()
    bars = list(h1_candles or [])
    spot_n = _num(spot) or (_num(bars[-1].get("close")) if bars else 0.0)
    h = zone_height(spot_n, sym)
    key_list = list(keys) if keys is not None else extract_h1_keys(bars, spot=spot_n)

    # Prefer stronger keys near spot, then place low→high without overlap.
    ranked = sorted(
        [k for k in key_list if _num(k.get("price")) > 0],
        key=lambda k: (-_num(k.get("score")), abs(_num(k.get("price")) - spot_n)),
    )
    # Cap candidates so we don't explode the ladder
    ranked = ranked[: max(24, LADDER_HALF * 6)]
    by_price = sorted(ranked, key=lambda k: _num(k.get("price")))

    zones: List[Dict[str, Any]] = []
    for k in by_price:
        kp = _num(k.get("price"))
        lo, hi = _anchor_zone_on_key(kp, h, spot_n)
        if hi - lo < h * 0.7:
            continue
        if _overlaps(lo, hi, zones):
            continue
        zones.append(_mk_zone(lo, hi, len(zones), h, [kp]))

    # Ensure coverage around spot: seed at nearest key / spot if sparse
    if not zones:
        lo0, hi0 = round(spot_n - h / 2.0, 2), round(spot_n + h / 2.0, 2)
        zones.append(_mk_zone(lo0, hi0, 0, h, []))

    # Fill neighbors with next keys above/below active until LADDER_HALF each side
    zones = sorted(zones, key=lambda z: _num(z.get("low")))
    # If still thin near spot, add geometric copies only when a key exists beyond last edge
    key_prices = sorted({_num(k.get("price")) for k in key_list if _num(k.get("price")) > 0})

    def _nearest_outside(above: bool, edge: float) -> Optional[float]:
        if above:
            cands = [p for p in key_prices if p >= edge - 1e-9]
            return cands[0] if cands else None
        cands = [p for p in key_prices if p <= edge + 1e-9]
        return cands[-1] if cands else None

    # Grow upward
    guard = 0
    while guard < LADDER_HALF + 3:
        guard += 1
        top = max(zones, key=lambda z: _num(z.get("high")))
        nxt = _nearest_outside(True, _num(top.get("high")) + 1.0)
        if nxt is None:
            break
        lo, hi = _anchor_zone_on_key(nxt, h, spot_n)
        # Force key-as-low when stacking above so we don't fall back into prior band
        if lo < _num(top.get("high")):
            lo, hi = round(nxt, 2), round(nxt + h, 2)
        if _overlaps(lo, hi, zones):
            # skip this key, try further
            key_prices = [p for p in key_prices if p > nxt + 1e-9]
            continue
        zones.append(_mk_zone(lo, hi, len(zones), h, [nxt]))
        if sum(1 for z in zones if _num(z.get("low")) > spot_n) >= LADDER_HALF + 1:
            break

    # Grow downward
    guard = 0
    while guard < LADDER_HALF + 3:
        guard += 1
        bot = min(zones, key=lambda z: _num(z.get("low")))
        nxt = _nearest_outside(False, _num(bot.get("low")) - 1.0)
        if nxt is None:
            break
        lo, hi = _anchor_zone_on_key(nxt, h, spot_n)
        if hi > _num(bot.get("low")):
            hi, lo = round(nxt, 2), round(nxt - h, 2)
        if _overlaps(lo, hi, zones):
            key_prices = [p for p in key_prices if p < nxt - 1e-9]
            continue
        zones.append(_mk_zone(lo, hi, len(zones), h, [nxt]))
        if sum(1 for z in zones if _num(z.get("high")) < spot_n) >= LADDER_HALF + 1:
            break

    zones = _repair_nonoverlap(zones, h, g=0.0)
    for i, z in enumerate(zones):
        z["id"] = i

    gaps = [
        round(_num(zones[i]["low"]) - _num(zones[i - 1]["high"]), 2)
        for i in range(1, len(zones))
    ]
    avg_gap = round(sum(gaps) / len(gaps), 2) if gaps else 0.0

    active_idx = 0
    best_dist = 1e18
    for i, z in enumerate(zones):
        lo, hi = z["low"], z["high"]
        if lo <= spot_n <= hi:
            active_idx = i
            best_dist = 0
            break
        dist = min(abs(spot_n - lo), abs(spot_n - hi))
        if dist < best_dist:
            best_dist = dist
            active_idx = i

    active = dict(zones[active_idx])
    support = dict(zones[active_idx - 1]) if active_idx > 0 else None
    resistance = dict(zones[active_idx + 1]) if active_idx + 1 < len(zones) else None
    stack: List[Dict[str, Any]] = []
    if support:
        stack.append(support)
    stack.append(active)
    if resistance:
        stack.append(resistance)

    return {
        "symbol": sym,
        "schema": LADDER_SCHEMA,
        "height": round(h, 2),
        "gap": avg_gap,
        "gap_mode": "h1_keys",
        "fib_gap": A_ZONE_FIB_GAP,
        "spot": round(spot_n, 2),
        "zones": zones,
        "stack": stack,
        "active_zone": active,
        "support_zone": support,
        "resistance_zone": resistance,
        "active_index": active_idx,
        "key_count": len(key_list),
        "source": "h1_ladder",
        "frozen": False,
        "status": "built",
        "day_low": active["low"],
        "day_high": active["high"],
        "eq_50": active["eq_50"],
    }


def build_day_range(
    *,
    spot: float,
    h1_candles: Optional[List[Dict[str, Any]]] = None,
    m15_candles: Optional[List[Dict[str, Any]]] = None,
    be_plus: float = 0.0,
    be_minus: float = 0.0,
    symbol: str = "NIFTY",
) -> Dict[str, Any]:
    """Backward-compatible wrapper → active band from ladder.

    be_plus / be_minus are accepted for API compat but intentionally not merged
    into zone edges (BE stays as separate chart lines).
    """
    del be_plus, be_minus
    bars = list(h1_candles or []) or _resample_ohlc(list(m15_candles or []), 60)
    return build_zone_ladder(symbol=symbol, spot=spot, h1_candles=bars)


def _load_persisted_ladder(symbol: str, day: str) -> Optional[Dict[str, Any]]:
    path = _ladder_path(symbol, day)
    try:
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
        if not (isinstance(data, dict) and isinstance(data.get("zones"), list) and data.get("active_zone")):
            return None
        # Discard shared-edge / pre-fib-gap ladders so today's stack rebuilds clean.
        if int(data.get("schema") or 0) < LADDER_SCHEMA:
            return None
        return data
    except Exception:
        return None
    return None


def _save_persisted_ladder(symbol: str, day: str, ladder: Dict[str, Any]) -> None:
    path = _ladder_path(symbol, day)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(ladder)
        payload["persisted_day"] = day
        payload["persisted_at"] = datetime.now(_IST).isoformat()
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception:
        pass


def _extend_frozen_zones(
    zones: List[Dict[str, Any]],
    *,
    spot: float,
    height: float,
) -> Tuple[List[Dict[str, Any]], bool]:
    """When spot leaves the frozen ladder by ~1× height, append neighbor bands."""
    if not zones or height <= 0 or spot <= 0:
        return list(zones or []), False
    out = [dict(z) for z in zones]
    h = max(height, 1.0)
    extended = False
    guard = 0
    while guard < LADDER_HALF + 6:
        guard += 1
        lows = [_num(z.get("low")) for z in out if _num(z.get("low")) > 0]
        highs = [_num(z.get("high")) for z in out if _num(z.get("high")) > 0]
        if not lows or not highs:
            break
        floor = min(lows)
        ceil = max(highs)
        # Still below the day floor → keep stacking fixed-H bands until covered/near
        if spot < floor - max(1.0, h * 0.05):
            new_hi = floor
            new_lo = round(new_hi - h, 2)
            if new_lo <= 0 or _overlaps(new_lo, new_hi, out):
                break
            out.insert(0, _mk_zone(new_lo, new_hi, 0, h))
            extended = True
            continue
        if spot > ceil + max(1.0, h * 0.05):
            new_lo = ceil
            new_hi = round(new_lo + h, 2)
            if _overlaps(new_lo, new_hi, out):
                break
            out.append(_mk_zone(new_lo, new_hi, len(out), h))
            extended = True
            continue
        break
    if extended:
        out = _repair_nonoverlap(out, h, g=0.0)
        for i, z in enumerate(out):
            z["id"] = i
    return out, extended


def maybe_freeze_ladder(
    symbol: str,
    ladder: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
    spot: float = 0.0,
) -> Dict[str, Any]:
    """Persist IST-day ladder; reuse edges all day; retarget active; extend if spot leaves stack."""
    ist = _now_ist(now)
    day = ist.strftime("%Y-%m-%d")
    sess = _session(symbol)
    spot_n = _num(spot) or _num(ladder.get("spot"))

    with _LOCK:
        if sess.get("day") != day:
            sess["day"] = day
            sess["ladder"] = None
            sess["range"] = None
            sess["phase"] = "NO_RANGE"

        locked = sess.get("ladder")
        if isinstance(locked, dict) and int(locked.get("schema") or 0) < LADDER_SCHEMA:
            locked = None
            sess["ladder"] = None
        if not (isinstance(locked, dict) and locked.get("frozen") and isinstance(locked.get("zones"), list)):
            disk = _load_persisted_ladder(symbol, day)
            if isinstance(disk, dict) and disk.get("frozen") and isinstance(disk.get("zones"), list):
                locked = disk
                sess["ladder"] = dict(disk)

        if isinstance(locked, dict) and locked.get("frozen") and isinstance(locked.get("zones"), list):
            out = dict(locked)
            zones = list(out.get("zones") or [])
            # Backfill freeze anchors once (morning reference for session-dump PE)
            if not _num(out.get("freeze_spot")):
                out["freeze_spot"] = _num(out.get("spot")) or spot_n
            if not _num(out.get("freeze_floor")) and zones:
                # floor before any prior extend: prefer persisted, else current min
                out["freeze_floor"] = _num(out.get("freeze_floor")) or min(
                    _num(z.get("low")) for z in zones if _num(z.get("low")) > 0
                )
            h = _num(out.get("height")) or (
                _num((zones[0] or {}).get("height")) if zones else zone_height(spot_n, symbol)
            )
            zones, was_ext = _extend_frozen_zones(zones, spot=spot_n, height=h)
            if was_ext:
                out["zones"] = zones
                out["extended"] = True
                out["extended_at"] = ist.isoformat()
            active_idx = int(out.get("active_index") or 0)
            best_dist = 1e18
            for i, z in enumerate(zones):
                lo, hi = _num(z.get("low")), _num(z.get("high"))
                if lo <= spot_n <= hi:
                    active_idx = i
                    best_dist = 0
                    break
                dist = min(abs(spot_n - lo), abs(spot_n - hi))
                if dist < best_dist:
                    best_dist = dist
                    active_idx = i
            active = dict(zones[active_idx]) if zones else dict(out.get("active_zone") or {})
            support = dict(zones[active_idx - 1]) if active_idx > 0 else None
            resistance = dict(zones[active_idx + 1]) if active_idx + 1 < len(zones) else None
            stack: List[Dict[str, Any]] = []
            if support:
                stack.append(support)
            if active:
                stack.append(active)
            if resistance:
                stack.append(resistance)
            out["active_index"] = active_idx
            out["active_zone"] = active
            out["support_zone"] = support
            out["resistance_zone"] = resistance
            out["stack"] = stack
            out["day_low"] = active.get("low")
            out["day_high"] = active.get("high")
            out["eq_50"] = active.get("eq_50")
            out["height"] = active.get("height") or out.get("height")
            out["spot"] = round(spot_n, 2)
            out["status"] = "frozen"
            out["zones"] = zones
            # Persist AFTER retarget so active_zone matches current price
            if was_ext or _num((out.get("active_zone") or {}).get("low")) != _num((locked.get("active_zone") or {}).get("low")):
                try:
                    _save_persisted_ladder(symbol, day, {**out, "frozen": True})
                except Exception:
                    pass
            sess["ladder"] = out
            sess["range"] = {
                "day_low": out["day_low"],
                "day_high": out["day_high"],
                "eq_50": out["eq_50"],
                "height": out["height"],
                "frozen": True,
                "status": "frozen",
            }
            return out

        out = dict(ladder)
        out["frozen"] = True
        out["status"] = "frozen"
        out["frozen_at"] = ist.isoformat()
        out["persisted_day"] = day
        out["freeze_spot"] = round(spot_n, 2) if spot_n > 0 else out.get("freeze_spot")
        if out.get("zones"):
            out["freeze_floor"] = min(_num(z.get("low")) for z in out["zones"] if _num(z.get("low")) > 0)
        sess["ladder"] = out
        sess["range"] = {
            "day_low": out.get("day_low"),
            "day_high": out.get("day_high"),
            "eq_50": out.get("eq_50"),
            "height": out.get("height"),
            "frozen": True,
            "status": "frozen",
        }
        _save_persisted_ladder(symbol, day, out)
        return out


def maybe_freeze_range(
    symbol: str,
    range_box: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Compat: ladder payloads freeze via maybe_freeze_ladder."""
    if isinstance(range_box, dict) and isinstance(range_box.get("zones"), list):
        return maybe_freeze_ladder(
            symbol,
            range_box,
            now=now,
            spot=_num(range_box.get("spot")),
        )
    ist = _now_ist(now)
    day = ist.strftime("%Y-%m-%d")
    sess = _session(symbol)
    with _LOCK:
        if sess.get("day") != day:
            sess["day"] = day
            sess["range"] = None
            sess["ladder"] = None
            sess["phase"] = "NO_RANGE"
        locked = sess.get("range")
        if isinstance(locked, dict) and locked.get("frozen"):
            return dict(locked)
        out = dict(range_box)
        out["frozen"] = True
        out["status"] = "frozen"
        out["frozen_at"] = ist.isoformat()
        sess["range"] = out
        return out


def classify_h1_trend(h1_candles: List[Dict[str, Any]], lookback: int = 12) -> Dict[str, Any]:
    """Simple HH/HL vs LH/LL on recent 1H bars."""
    bars = [b for b in (h1_candles or []) if _num(b.get("high")) > 0]
    if len(bars) < 4:
        return {"trend": "CHOP", "structure": "thin", "label": "CHOP"}
    window = bars[-max(4, lookback) :]
    highs = [_num(b.get("high")) for b in window]
    lows = [_num(b.get("low")) for b in window]
    mid = len(window) // 2
    hh = max(highs[mid:]) > max(highs[:mid])
    hl = min(lows[mid:]) > min(lows[:mid])
    lh = max(highs[mid:]) < max(highs[:mid])
    ll = min(lows[mid:]) < min(lows[:mid])
    if hh and hl:
        return {"trend": "UP", "structure": "HH_HL", "label": "UP"}
    if lh and ll:
        return {"trend": "DOWN", "structure": "LH_LL", "label": "DOWN"}
    closes = [_num(b.get("close")) for b in window[-5:]]
    if len(closes) >= 3 and closes[-1] > closes[0] * 1.001 and closes[-1] > closes[-2]:
        return {"trend": "UP", "structure": "soft_up", "label": "UP"}
    if len(closes) >= 3 and closes[-1] < closes[0] * 0.999 and closes[-1] < closes[-2]:
        return {"trend": "DOWN", "structure": "soft_down", "label": "DOWN"}
    return {"trend": "CHOP", "structure": "mixed", "label": "CHOP"}


def classify_location(spot: float, range_box: Dict[str, Any]) -> str:
    lo = _num(range_box.get("day_low") or (range_box.get("active_zone") or {}).get("low"))
    hi = _num(range_box.get("day_high") or (range_box.get("active_zone") or {}).get("high"))
    eq = _num(range_box.get("eq_50") or (range_box.get("active_zone") or {}).get("eq_50"))
    px = _num(spot)
    if lo <= 0 or hi <= 0 or px <= 0:
        return "UNKNOWN"
    if px < lo:
        return "BELOW"
    if px > hi:
        return "ABOVE"
    if abs(px - eq) <= max(2.0, (hi - lo) * 0.02):
        return "EQUILIBRIUM"
    if px < eq:
        return "DISCOUNT"
    return "PREMIUM"


def _edge_tol(spot: float, range_box: Dict[str, Any]) -> float:
    height = _num(range_box.get("height") or (range_box.get("active_zone") or {}).get("height"))
    return max(5.0, _num(spot) * EDGE_TOL_PCT, height * 0.05)


def edge_probabilities(
    *,
    spot: float,
    range_box: Dict[str, Any],
    be_plus: float = 0.0,
    be_minus: float = 0.0,
    m15_bias: str = "",
) -> Dict[str, Any]:
    active = range_box.get("active_zone") if isinstance(range_box.get("active_zone"), dict) else range_box
    loc = classify_location(spot, active if isinstance(active, dict) else range_box)
    lo = _num((active or {}).get("low") or range_box.get("day_low"))
    hi = _num((active or {}).get("high") or range_box.get("day_high"))
    px = _num(spot)
    height = max(hi - lo, 1.0)
    dist_up = max(0.0, hi - px)
    dist_dn = max(0.0, px - lo)
    w_up = 1.0 / (1.0 + dist_up / height)
    w_dn = 1.0 / (1.0 + dist_dn / height)
    bias = str(m15_bias or "").upper()
    if loc == "DISCOUNT":
        if bias in ("BEARISH", "DOWN", "PE"):
            w_dn *= 1.25
            w_up *= 0.85
        else:
            w_up *= 1.25
            w_dn *= 0.85
    elif loc == "PREMIUM":
        if bias in ("BULLISH", "UP", "CE"):
            w_up *= 1.25
            w_dn *= 0.85
        else:
            w_dn *= 1.25
            w_up *= 0.85
    elif loc == "BELOW":
        # H1/m15 DOWN → PE continuation under band; else soft bounce lean
        if bias in ("BEARISH", "DOWN", "PE"):
            w_dn *= 1.45
        else:
            w_up *= 1.35
    elif loc == "ABOVE":
        if bias in ("BULLISH", "UP", "CE"):
            w_up *= 1.45
        else:
            w_dn *= 1.35
    if be_plus > 0 and px >= be_plus:
        w_up *= 1.2
    if be_minus > 0 and px <= be_minus:
        w_dn *= 1.2
    if be_plus > 0 and be_minus > 0:
        mid = (be_plus + be_minus) / 2.0
        if px > mid:
            w_up *= 1.1
        elif px < mid:
            w_dn *= 1.1
    if bias in ("BULLISH", "UP", "CE"):
        w_up *= 1.15
    elif bias in ("BEARISH", "DOWN", "PE"):
        w_dn *= 1.15
    total = w_up + w_dn
    p_up = w_up / total if total > 0 else 0.5
    p_dn = w_dn / total if total > 0 else 0.5
    favored = "UPPER" if p_up >= p_dn else "LOWER"
    side = "CE" if favored == "UPPER" else "PE"
    expected = dist_up if favored == "UPPER" else dist_dn
    # Near an edge, projected room is toward the opposite edge (band height), not ~0
    if favored == "UPPER" and dist_up <= max(5.0, height * 0.08):
        expected = max(expected, height * 0.7, dist_dn)
    if favored == "LOWER" and dist_dn <= max(5.0, height * 0.08):
        expected = max(expected, height * 0.7, dist_up)
    return {
        "p_touch_upper": round(p_up, 3),
        "p_touch_lower": round(p_dn, 3),
        "favored_edge": favored,
        "trend_side": side,
        "expected_index_pts": round(expected, 2),
        "location": loc,
    }


def fib_levels_of_candle(candle: Dict[str, Any], direction: str) -> Dict[str, float]:
    o = _num(candle.get("open"))
    h = _num(candle.get("high"))
    l = _num(candle.get("low"))
    c = _num(candle.get("close"))
    lo, hi = min(l, o, c), max(h, o, c)
    span = max(hi - lo, 1e-6)
    d = str(direction or "UP").upper()
    if d in ("UP", "CE", "BULL"):
        f30 = hi - 0.3 * span
        f50 = hi - 0.5 * span
        f60 = hi - 0.6 * span
    else:
        f30 = lo + 0.3 * span
        f50 = lo + 0.5 * span
        f60 = lo + 0.6 * span
    return {
        "fib_30": round(f30, 2),
        "fib_50": round(f50, 2),
        "fib_60": round(f60, 2),
        "span": round(span, 2),
        "high": round(hi, 2),
        "low": round(lo, 2),
    }


def detect_break_candle(
    m15: List[Dict[str, Any]],
    range_box: Dict[str, Any],
    side: str,
) -> Optional[Dict[str, Any]]:
    if not m15:
        return None
    active = range_box.get("active_zone") if isinstance(range_box.get("active_zone"), dict) else range_box
    lo = _num((active or {}).get("low") or range_box.get("day_low"))
    hi = _num((active or {}).get("high") or range_box.get("day_high"))
    last = m15[-1]
    c = _num(last.get("close"))
    if side == "CE" and c > hi:
        return {"candle": last, "direction": "UP", "edge": "UPPER"}
    if side == "PE" and c < lo:
        return {"candle": last, "direction": "DOWN", "edge": "LOWER"}
    return None


def detect_edge_rejection(
    m15: List[Dict[str, Any]],
    range_box: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Wick tags AZ edge then closes back inside → fade (top→PE, bottom→CE)."""
    if not m15:
        return None
    active = range_box.get("active_zone") if isinstance(range_box.get("active_zone"), dict) else range_box
    lo = _num((active or {}).get("low") or range_box.get("day_low"))
    hi = _num((active or {}).get("high") or range_box.get("day_high"))
    if lo <= 0 or hi <= 0:
        return None
    last = m15[-1]
    o = _num(last.get("open"))
    h = _num(last.get("high"))
    l = _num(last.get("low"))
    c = _num(last.get("close"))
    if h <= 0 or l <= 0:
        return None
    tol = _edge_tol((_num(c) or (lo + hi) / 2.0), {"height": hi - lo, "active_zone": active})
    rng = max(h - l, 1e-6)
    upper_wick = h - max(o, c)
    lower_wick = min(o, c) - l

    # Reject from top: tagged AZ↑, closed back below
    if h >= hi - tol and c < hi - max(tol * 0.15, 1.0) and upper_wick >= 0.22 * rng:
        return {
            "candle": last,
            "direction": "DOWN",
            "edge": "UPPER",
            "side": "PE",
            "kind": "reject",
        }
    # Reject from bottom: tagged AZ↓, closed back above
    if l <= lo + tol and c > lo + max(tol * 0.15, 1.0) and lower_wick >= 0.22 * rng:
        return {
            "candle": last,
            "direction": "UP",
            "edge": "LOWER",
            "side": "CE",
            "kind": "reject",
        }
    return None


def score_edge_outcome(
    *,
    spot: float,
    range_box: Dict[str, Any],
    m15: Optional[List[Dict[str, Any]]] = None,
    candles_5m: Optional[List[Dict[str, Any]]] = None,
    order_blocks: Optional[List[Any]] = None,
    order_flow: Optional[Dict[str, Any]] = None,
    favored_edge: str = "",
) -> Dict[str, Any]:
    """Volume + OB + order-flow → p_break / p_reject at the active zone edge."""
    active = range_box.get("active_zone") if isinstance(range_box.get("active_zone"), dict) else range_box
    lo = _num((active or {}).get("low") or range_box.get("day_low"))
    hi = _num((active or {}).get("high") or range_box.get("day_high"))
    px = _num(spot)
    edge = str(favored_edge or "").upper()
    if not edge:
        if abs(px - hi) <= abs(px - lo):
            edge = "UPPER"
        else:
            edge = "LOWER"

    break_score = 0.5
    reject_score = 0.5
    evidence: List[str] = []

    # Volume: recent spike at edge vs baseline
    bars = list(m15 or []) or list(candles_5m or [])
    vols = [_num(b.get("volume")) for b in bars if _num(b.get("volume")) > 0]
    if len(vols) >= 8:
        baseline = sum(vols[-20:-3]) / max(len(vols[-20:-3]), 1) if len(vols) > 3 else sum(vols) / len(vols)
        recent = sum(vols[-3:]) / 3.0
        if baseline > 0 and recent >= baseline * 1.35:
            evidence.append("volume_spike")
            # At upper edge, high volume + close back inside leans reject; beyond leans break
            last = bars[-1] if bars else {}
            c = _num(last.get("close"))
            if edge == "UPPER":
                if c < hi:
                    reject_score += 0.18
                else:
                    break_score += 0.18
            else:
                if c > lo:
                    reject_score += 0.18
                else:
                    break_score += 0.18

    # Order blocks near the edge
    edge_px = hi if edge == "UPPER" else lo
    tol = max(8.0, (hi - lo) * 0.35)
    for ob in order_blocks or []:
        if isinstance(ob, dict):
            ob_type = str(ob.get("ob_type") or ob.get("type") or "").lower()
            zh = _num(ob.get("zone_high") or ob.get("high"))
            zl = _num(ob.get("zone_low") or ob.get("low"))
            fresh = ob.get("fresh", True)
        else:
            ob_type = str(getattr(ob, "ob_type", "") or "").lower()
            zh = _num(getattr(ob, "zone_high", 0))
            zl = _num(getattr(ob, "zone_low", 0))
            fresh = bool(getattr(ob, "fresh", True))
        if not fresh or zh <= 0:
            continue
        mid = (zh + zl) / 2.0
        if abs(mid - edge_px) > tol and not (zl <= edge_px <= zh):
            continue
        if edge == "UPPER":
            if "bear" in ob_type:
                reject_score += 0.22
                evidence.append("bearish_ob_at_az_top")
            elif "bull" in ob_type:
                break_score += 0.16
                evidence.append("bullish_ob_at_az_top")
        else:
            if "bull" in ob_type:
                reject_score += 0.22
                evidence.append("bullish_ob_at_az_bottom")
            elif "bear" in ob_type:
                break_score += 0.16
                evidence.append("bearish_ob_at_az_bottom")

    # Order flow / futures imbalance
    flow = order_flow if isinstance(order_flow, dict) else {}
    bias = str(
        flow.get("bias")
        or flow.get("side")
        or flow.get("label")
        or (flow.get("classification") or {}).get("bias")
        or ""
    ).upper()
    meaning = str(flow.get("meaning") or "").lower()
    if bias in ("PE", "BEAR", "SELL", "DOWN", "ASK") or "breakdown" in meaning or "ask" in meaning:
        if edge == "UPPER":
            reject_score += 0.16
            evidence.append("flow_sell_at_top")
        else:
            break_score += 0.16
            evidence.append("flow_sell_at_bottom")
    elif bias in ("CE", "BULL", "BUY", "UP", "BID") or "breakout" in meaning or "bid" in meaning:
        if edge == "UPPER":
            break_score += 0.16
            evidence.append("flow_buy_at_top")
        else:
            reject_score += 0.16
            evidence.append("flow_buy_at_bottom")

    total = break_score + reject_score
    p_break = round(break_score / total, 3) if total > 0 else 0.5
    p_reject = round(reject_score / total, 3) if total > 0 else 0.5
    if p_reject >= p_break + 0.08:
        edge_bias = "REJECT"
    elif p_break >= p_reject + 0.08:
        edge_bias = "BREAK"
    else:
        edge_bias = "UNCLEAR"
    return {
        "edge": edge,
        "p_break": p_break,
        "p_reject": p_reject,
        "edge_bias": edge_bias,
        "evidence": evidence[:8],
    }


def in_fib_pullback(spot: float, fibs: Dict[str, float], direction: str) -> bool:
    px = _num(spot)
    a, b = _num(fibs.get("fib_30")), _num(fibs.get("fib_50"))
    lo, hi = min(a, b), max(a, b)
    return lo <= px <= hi


def breakthrough_sl(spot: float, fibs: Dict[str, float], direction: str) -> bool:
    px = _num(spot)
    f60 = _num(fibs.get("fib_60"))
    d = str(direction or "UP").upper()
    if d in ("UP", "CE", "BULL"):
        return px < f60
    return px > f60


def build_gann_ticket(
    *,
    side: str,
    seed_ltp: float,
    current_ltp: float,
    strike: float,
    expected_index_pts: float,
    delta: float = 0.5,
    fibs: Optional[Dict[str, float]] = None,
    spot: float = 0.0,
) -> Dict[str, Any]:
    seed = _num(seed_ltp) or _num(current_ltp)
    center = premium_center(seed)
    targets = premium_targets(center, count=3) if center > 0 else []
    t1 = targets[0] if targets else 0.0
    g_stop = premium_stop(center) if center > 0 else 0.0
    ltp = _num(current_ltp) or seed
    need = max(t1 - center, 0.0) if t1 > center else 0.0
    travel = max(_num(delta, 0.5), 0.15) * max(_num(expected_index_pts), 0.0)
    fit = (travel / need) if need > 0 else 0.0
    tol = max(3.0, center * 0.025) if center > 0 else 3.0
    at_center = center > 0 and abs(ltp - center) <= tol
    sl_index = _num((fibs or {}).get("fib_60"))
    sl_pts = 0.0
    if sl_index > 0 and spot > 0 and delta > 0:
        sl_pts = abs(spot - sl_index) * delta
    if sl_pts <= 0 and center > 0 and g_stop > 0:
        sl_pts = max(center - g_stop, 1.0)
    sl_premium = round(max(0.05, ltp - sl_pts), 2) if ltp > 0 else 0.0
    satisfied = bool(center > 0 and t1 > center and fit >= 0.85 and at_center)
    return {
        "side": str(side or "").upper(),
        "strike": round(_num(strike), 2),
        "seed": round(seed, 2),
        "center": round(center, 2),
        "t1": round(t1, 2),
        "t2": round(targets[1], 2) if len(targets) > 1 else 0.0,
        "gann_stop": round(g_stop, 2),
        "ltp": round(ltp, 2),
        "at_center": at_center,
        "need_pts": round(need, 2),
        "travel_pts": round(travel, 2),
        "fit": round(fit, 3),
        "sl_index": sl_index,
        "sl_pts": round(sl_pts, 2),
        "sl_premium": sl_premium,
        "entry": round(center, 2),
        "target": round(t1, 2),
        "target_pts": round(max(t1 - center, 0.0), 2),
        "satisfied": satisfied,
    }


def _compute_buy_ok_from_ticket(
    *,
    phase_name: str,
    ticket: Optional[Dict[str, Any]],
    trend_ok: bool,
    h1_trend: str,
) -> Tuple[bool, str]:
    """Shared buy_ok gates for initial evaluate and post-rank strike bind."""
    phase = str(phase_name or "").upper()
    if not ticket:
        return False, phase.lower() or "no_ticket"
    if not trend_ok:
        return False, f"trend_block_{h1_trend or 'CHOP'}"
    if phase == "APPROACHING":
        buy_ok = bool(ticket.get("fit", 0) >= 0.85 and ticket.get("at_center"))
        if ticket.get("fit", 0) >= 0.85 and not ticket.get("at_center"):
            return False, "wait_premium_center"
        return buy_ok, ("approach_gann_ok" if buy_ok else "wait_gann")
    if phase in ("PULLBACK_OK", "EDGE_TOUCH", "EDGE_REJECT"):
        buy_ok = bool(ticket.get("satisfied"))
        if phase == "EDGE_REJECT":
            return buy_ok, ("reject_gann_ok" if buy_ok else "wait_gann_reject")
        return buy_ok, ("edge_gann_ok" if buy_ok else "wait_gann")
    return False, str(phase.lower() or "wait")


def bind_selected_strike(
    az: Dict[str, Any],
    *,
    strike: float,
    premium_ltp: float,
    seed_ltp: float = 0.0,
    delta: float = 0.5,
    spot: float = 0.0,
) -> Dict[str, Any]:
    """Rebuild Gann ticket + buy_ok on the unified ranked strike (mutates and returns az)."""
    if not isinstance(az, dict) or not az.get("available", True):
        return az if isinstance(az, dict) else {}

    side = str(az.get("side") or az.get("allowed_side") or "").upper()
    phase_detail = az.get("phase_detail") if isinstance(az.get("phase_detail"), dict) else {}
    if side not in ("CE", "PE"):
        side = str(phase_detail.get("side") or "").upper()
    phase_name = str(az.get("phase") or phase_detail.get("phase") or "").upper()
    start_premium = bool(phase_detail.get("start_premium")) or phase_name in (
        "APPROACHING", "EDGE_TOUCH", "PULLBACK_OK", "EDGE_REJECT"
    )
    h1 = az.get("h1_trend") if isinstance(az.get("h1_trend"), dict) else {}
    h1_trend = str(h1.get("trend") or "").upper()
    probs = az.get("probs") if isinstance(az.get("probs"), dict) else {}
    fibs = phase_detail.get("fibs") if isinstance(phase_detail.get("fibs"), dict) else {}

    strike_n = _num(strike)
    ltp = _num(premium_ltp) or _num(seed_ltp)
    seed = _num(seed_ltp) or ltp
    az["selected_strike"] = round(strike_n, 2) if strike_n > 0 else None

    if not start_premium or side not in ("CE", "PE") or strike_n <= 0 or ltp <= 0:
        az["ticket"] = None
        az["buy_ok"] = False
        if strike_n <= 0:
            az["reason"] = az.get("reason") or "no_selected_strike"
        elif ltp <= 0:
            az["reason"] = "no_premium_ltp"
        return az

    trend_ok = _trend_allows(side, h1_trend, phase_name)
    ticket = build_gann_ticket(
        side=side,
        seed_ltp=seed,
        current_ltp=ltp,
        strike=strike_n,
        expected_index_pts=_num(probs.get("expected_index_pts")),
        delta=delta,
        fibs=fibs,
        spot=_num(spot),
    )
    buy_ok, reason = _compute_buy_ok_from_ticket(
        phase_name=phase_name,
        ticket=ticket,
        trend_ok=trend_ok,
        h1_trend=h1_trend,
    )
    az["ticket"] = ticket
    az["buy_ok"] = bool(buy_ok and auto_enabled() and trend_ok)
    az["reason"] = reason
    return az


def recent_edge_touch(
    candles: List[Dict[str, Any]],
    range_box: Dict[str, Any],
    *,
    lookback: int = 8,
) -> Optional[Dict[str, Any]]:
    """If a recent bar wicked into zone high/low, return that edge (spot may already be mid)."""
    bars = list(candles or [])
    if not bars:
        return None
    active = range_box.get("active_zone") if isinstance(range_box.get("active_zone"), dict) else range_box
    lo = _num((active or {}).get("low") or range_box.get("day_low"))
    hi = _num((active or {}).get("high") or range_box.get("day_high"))
    if lo <= 0 or hi <= 0:
        return None
    mid = (lo + hi) / 2.0
    tol = _edge_tol(mid, {"height": hi - lo, "active_zone": active})
    window = bars[-max(1, int(lookback)) :]
    # Prefer most recent touch
    for bar in reversed(window):
        low = _num(bar.get("low"))
        high = _num(bar.get("high"))
        tagged_lo = low > 0 and low <= lo + tol
        tagged_hi = high > 0 and high >= hi - tol
        if tagged_lo and not tagged_hi:
            return {"edge": "LOWER", "low": low, "high": high, "tol": round(tol, 2)}
        if tagged_hi and not tagged_lo:
            return {"edge": "UPPER", "low": low, "high": high, "tol": round(tol, 2)}
        if tagged_lo and tagged_hi:
            # Both — pick closer extreme by close
            c = _num(bar.get("close")) or mid
            edge = "LOWER" if abs(c - lo) <= abs(c - hi) else "UPPER"
            return {"edge": edge, "low": low, "high": high, "tol": round(tol, 2), "both": True}
    return None


def resolve_phase(
    *,
    spot: float,
    range_box: Dict[str, Any],
    probs: Dict[str, Any],
    m15: Optional[List[Dict[str, Any]]] = None,
    candles_5m: Optional[List[Dict[str, Any]]] = None,
    edge_score: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    active = range_box.get("active_zone") if isinstance(range_box.get("active_zone"), dict) else range_box
    if not active or _num(active.get("high") or range_box.get("day_high")) <= 0:
        return {"phase": "NO_RANGE", "start_premium": False, "side": "", "confirm": ""}
    box = {
        "day_low": _num(active.get("low") or range_box.get("day_low")),
        "day_high": _num(active.get("high") or range_box.get("day_high")),
        "eq_50": _num(active.get("eq_50") or range_box.get("eq_50")),
        "height": _num(active.get("height") or range_box.get("height")),
        "active_zone": active,
    }
    loc = str(probs.get("location") or classify_location(spot, box))
    p_up = _num(probs.get("p_touch_upper"))
    p_dn = _num(probs.get("p_touch_lower"))
    favored = str(probs.get("favored_edge") or "")
    side = str(probs.get("trend_side") or "")
    tol = _edge_tol(spot, box)
    lo = box["day_low"]
    hi = box["day_high"]
    px = _num(spot)
    at_upper = abs(px - hi) <= tol or loc == "ABOVE"
    at_lower = abs(px - lo) <= tol or loc == "BELOW"
    score = edge_score if isinstance(edge_score, dict) else {}
    bias = str(score.get("edge_bias") or "").upper()

    if at_upper or at_lower:
        edge = "UPPER" if at_upper else "LOWER"
        # 1) Breakout path (video)
        brk = detect_break_candle(list(m15 or []), box, "CE" if edge == "UPPER" else "PE")
        if brk and bias != "REJECT":
            fibs = fib_levels_of_candle(brk["candle"], brk["direction"])
            if breakthrough_sl(px, fibs, brk["direction"]):
                return {
                    "phase": "INVALID",
                    "start_premium": False,
                    "side": "CE" if edge == "UPPER" else "PE",
                    "confirm": "failed_through_060",
                    "edge": edge,
                    "fibs": fibs,
                    "break": brk,
                }
            if in_fib_pullback(px, fibs, brk["direction"]):
                return {
                    "phase": "PULLBACK_OK",
                    "start_premium": True,
                    "side": "CE" if edge == "UPPER" else "PE",
                    "confirm": "pullback",
                    "edge": edge,
                    "fibs": fibs,
                    "break": brk,
                }
            return {
                "phase": "BREAK_OUT",
                "start_premium": False,
                "side": "CE" if edge == "UPPER" else "PE",
                "confirm": "wait_pullback",
                "edge": edge,
                "fibs": fibs,
                "break": brk,
            }
        # 2) Rejection fade path (both ways)
        rej = detect_edge_rejection(list(m15 or []), box)
        if rej and (bias != "BREAK" or _num(score.get("p_reject")) >= 0.55):
            return {
                "phase": "EDGE_REJECT",
                "start_premium": True,
                "side": str(rej.get("side") or ("PE" if edge == "UPPER" else "CE")),
                "confirm": "edge_reject",
                "edge": str(rej.get("edge") or edge),
                "fibs": {},
                "break": None,
                "reject": rej,
            }
        # Soft reject from vol/OB bias even without perfect wick if at edge
        if bias == "REJECT":
            return {
                "phase": "EDGE_REJECT",
                "start_premium": True,
                "side": "PE" if edge == "UPPER" else "CE",
                "confirm": "edge_bias_reject",
                "edge": edge,
                "fibs": {},
                "break": None,
                "reject": {"kind": "bias", "edge": edge},
            }
        # Default touch = bounce/fade (support→CE, resistance→PE), not breakout side
        return {
            "phase": "EDGE_TOUCH",
            "start_premium": True,
            "side": "CE" if edge == "LOWER" else "PE",
            "confirm": "at_edge",
            "edge": edge,
            "fibs": {},
            "break": None,
        }

    p_fav = p_up if favored == "UPPER" else p_dn
    # Wick-reject can leave spot mid-zone — still capture the fade
    rej_mid = detect_edge_rejection(list(m15 or []), box)
    if rej_mid and (bias != "BREAK" or _num(score.get("p_reject")) >= 0.55):
        return {
            "phase": "EDGE_REJECT",
            "start_premium": True,
            "side": str(rej_mid.get("side") or ("PE" if rej_mid.get("edge") == "UPPER" else "CE")),
            "confirm": "edge_reject",
            "edge": str(rej_mid.get("edge") or favored),
            "fibs": {},
            "break": None,
            "reject": rej_mid,
        }
    # Recent bar wick into edge while spot already drifted mid-zone (5m then 15m)
    recent = recent_edge_touch(list(candles_5m or []), box, lookback=36)
    if not recent:
        recent = recent_edge_touch(list(m15 or []), box, lookback=16)
    if recent:
        edge = str(recent.get("edge") or "")
        if edge == "LOWER":
            return {
                "phase": "EDGE_TOUCH",
                "start_premium": True,
                "side": "CE",
                "confirm": "recent_lower_wick",
                "edge": "LOWER",
                "fibs": {},
                "break": None,
                "recent_touch": recent,
            }
        if edge == "UPPER":
            # Prefer reject fade at resistance after a wick tag
            return {
                "phase": "EDGE_REJECT" if bias != "BREAK" else "EDGE_TOUCH",
                "start_premium": True,
                "side": "PE",
                "confirm": "recent_upper_wick",
                "edge": "UPPER",
                "fibs": {},
                "break": None,
                "recent_touch": recent,
            }
    if p_fav >= TOUCH_PROB_MIN and side in ("CE", "PE"):
        return {
            "phase": "APPROACHING",
            "start_premium": True,
            "side": side,
            "confirm": "p_touch",
            "edge": favored,
            "fibs": {},
            "break": None,
        }
    return {
        "phase": "IN_RANGE",
        "start_premium": False,
        "side": side if side in ("CE", "PE") else "",
        "confirm": "wait",
        "edge": favored,
        "fibs": {},
        "break": None,
    }


def _trend_allows(side: str, h1_trend: str, phase_name: str) -> bool:
    """1H trend is informational only — square scalps are gated by the 1m engine.

    Kept as a function so call sites stay stable; always allows CE/PE when side set.
    """
    side_u = str(side or "").upper()
    _ = (h1_trend, phase_name)  # retained for API compatibility / logging
    return side_u in ("CE", "PE")


def ladder_chart_overlays(ladder: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Fixed gray rails for all day zones; blue AZ↑/AZ↓ on both edges of the active band.

    Contiguous zones share an edge price. Active edges must win that price so both
    AZ↓ and AZ↑ stay highlighted (not one gray rail + one blue).
    """
    if not isinstance(ladder, dict):
        return []
    zones = ladder.get("zones") if isinstance(ladder.get("zones"), list) else []
    if not zones:
        stack = ladder.get("stack") if isinstance(ladder.get("stack"), list) else []
        zones = stack
    if not zones:
        active_only = ladder.get("active_zone")
        zones = [active_only] if isinstance(active_only, dict) else []
    lines: List[Dict[str, Any]] = []
    active = ladder.get("active_zone") if isinstance(ladder.get("active_zone"), dict) else {}
    alo, ahi = _num(active.get("low")), _num(active.get("high"))
    seen: set = set()

    # 1) Active band both edges first (highlighted)
    if alo > 0 and ahi > alo:
        for px, title in ((alo, "AZ↓"), (ahi, "AZ↑")):
            key = round(px, 2)
            if key in seen:
                continue
            seen.add(key)
            lines.append(
                {
                    "price": px,
                    "title": title,
                    "color": "#38bdf8",
                    "lineWidth": 2,
                    "lineStyle": 2,
                    "axisLabelVisible": True,
                    "active": True,
                }
            )

    # 2) Remaining zone rails (gray); skip prices already claimed by active
    for z in zones:
        if not isinstance(z, dict):
            continue
        lo, hi = _num(z.get("low")), _num(z.get("high"))
        if lo <= 0 or hi <= 0:
            continue
        for px in (lo, hi):
            key = round(px, 2)
            if key in seen:
                continue
            seen.add(key)
            lines.append(
                {
                    "price": px,
                    "title": "AZ",
                    "color": "#64748b",
                    "lineWidth": 1,
                    "lineStyle": 2,
                    "axisLabelVisible": False,
                    "active": False,
                }
            )
    return lines


def evaluate_a_zone(
    *,
    symbol: str,
    spot: float,
    candles_5m: Optional[List[Dict[str, Any]]] = None,
    candles_h1: Optional[List[Dict[str, Any]]] = None,
    be_plus: float = 0.0,
    be_minus: float = 0.0,
    side_seed_ltp: Optional[Dict[str, float]] = None,
    side_ltp: Optional[Dict[str, float]] = None,
    candidate_strike: float = 0.0,
    delta: float = 0.5,
    m15_bias: str = "",
    now: Optional[datetime] = None,
    order_blocks: Optional[List[Any]] = None,
    order_flow: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if not enabled():
        return {
            "available": False,
            "enabled": False,
            "setup_valid": False,
            "buy_ok": False,
            "side": "",
            "reason": "a_zone_disabled",
        }
    sym = str(symbol or "").upper()
    bars5 = list(candles_5m or [])
    m15 = _resample_ohlc(bars5, 15)
    h1 = list(candles_h1 or [])
    if not h1:
        h1 = load_h1_history(sym)
    if not h1 and bars5:
        h1 = _resample_ohlc(bars5, 60)

    keys = extract_h1_keys(h1, spot=spot)
    provisional = build_zone_ladder(symbol=sym, spot=spot, h1_candles=h1, keys=keys)
    # BE stays separate — do not expand active zone into BE± (keeps ladder non-overlapping).

    ladder = maybe_freeze_ladder(sym, provisional, now=now, spot=spot)

    # Hourly H1 recency: when a new 1H bar opens, force-refresh history + reclassify
    def _h1_bar_open(bars):
        if not bars:
            return 0
        t = bars[-1].get("time") or bars[-1].get("timestamp") or bars[-1].get("ts")
        try:
            n = int(float(t))
        except (TypeError, ValueError):
            return 0
        if n > 10_000_000_000:
            n //= 1000
        return (n // 3600) * 3600

    sess_early = _session(sym)
    h1_open = _h1_bar_open(h1)
    if h1_open and sess_early.get("h1_bar_open") != h1_open:
        h1 = load_h1_history(sym, force=True) or h1
        if not h1 and bars5:
            h1 = _resample_ohlc(bars5, 60)
        sess_early["h1_bar_open"] = h1_open
        keys = extract_h1_keys(h1, spot=spot)
        provisional = build_zone_ladder(symbol=sym, spot=spot, h1_candles=h1, keys=keys)
        ladder = maybe_freeze_ladder(sym, provisional, now=now, spot=spot)

    h1_trend = classify_h1_trend(h1)
    h1_trend["bar_time"] = h1_open or _h1_bar_open(h1)
    h1_trend["asof"] = time.time()
    probs = edge_probabilities(
        spot=spot,
        range_box=ladder,
        be_plus=be_plus,
        be_minus=be_minus,
        m15_bias=m15_bias or str(h1_trend.get("trend") or ""),
    )
    edge_score = score_edge_outcome(
        spot=spot,
        range_box=ladder,
        m15=m15,
        candles_5m=bars5,
        order_blocks=order_blocks,
        order_flow=order_flow,
        favored_edge=str(probs.get("favored_edge") or ""),
    )
    phase = resolve_phase(
        spot=spot,
        range_box=ladder,
        probs=probs,
        m15=m15,
        candles_5m=bars5,
        edge_score=edge_score,
    )
    side = str(phase.get("side") or probs.get("trend_side") or "").upper()
    # Prefer fresh classify — ignore stale/UNKNOWN from probs
    loc_raw = str(probs.get("location") or "").upper()
    loc = loc_raw if loc_raw and loc_raw != "UNKNOWN" else classify_location(
        spot, ladder.get("active_zone") or ladder
    )
    continuation = False
    active_lo = _num((ladder.get("active_zone") or {}).get("low"))
    active_hi = _num((ladder.get("active_zone") or {}).get("high"))
    active_h = _num((ladder.get("active_zone") or {}).get("height")) or max(0.0, active_hi - active_lo)
    far_below = bool(active_lo > 0 and _num(spot) < active_lo - max(8.0, active_h * 0.28))
    far_above = bool(active_hi > 0 and _num(spot) > active_hi + max(8.0, active_h * 0.28))
    freeze_spot = _num(ladder.get("freeze_spot") or ladder.get("spot"))
    freeze_floor = _num(ladder.get("freeze_floor"))
    # Session dump vs morning freeze: still PE even after ladder extended under price
    dump_vs_freeze = bool(
        freeze_spot > 0
        and _num(spot) < freeze_spot - max(40.0, active_h * 0.5)
    )
    if freeze_floor > 0 and _num(spot) < freeze_floor - max(5.0, active_h * 0.1):
        dump_vs_freeze = True

    h1_t = str(h1_trend.get("trend") or "").upper()
    phase_name0 = str(phase.get("phase") or "").upper()

    # Hard rule during dump: H1 DOWN never arms CE except edge fades
    if h1_t == "DOWN" and side == "CE" and phase_name0 != "EDGE_REJECT":
        side = "PE"
    if h1_t == "UP" and side == "PE" and phase_name0 != "EDGE_REJECT":
        side = "CE"

    # H1 DOWN + under/broken / session dump → PE continuation
    if h1_t == "DOWN" and (loc == "BELOW" or far_below or dump_vs_freeze):
        side = "PE"
        continuation = True
        if loc != "BELOW" and not far_below:
            loc = loc or "DISCOUNT"
        phase = dict(phase or {})
        phase["side"] = "PE"
        phase["confirm"] = "h1_down_below_cont" if (loc == "BELOW" or far_below) else "h1_down_session_dump"
        # Far under original band = breakdown follow-through
        if loc == "BELOW" or far_below or dump_vs_freeze:
            if phase_name0 in ("", "NO_RANGE", "INVALID", "IN_RANGE", "APPROACHING", "EDGE_TOUCH"):
                phase["phase"] = "BREAK_OUT"
                phase["start_premium"] = False
                phase["edge"] = "LOWER"
    elif h1_t == "UP" and (loc == "ABOVE" or far_above):
        side = "CE"
        continuation = True
        loc = "ABOVE"
        phase = dict(phase or {})
        phase["side"] = "CE"
        phase["confirm"] = "h1_up_above_cont"
        phase["phase"] = "BREAK_OUT"
        phase["start_premium"] = False
        phase["edge"] = "UPPER"

    ticket = None
    buy_ok = False
    reason = str(phase.get("confirm") or phase.get("phase") or "")
    trend_ok = _trend_allows(side, str(h1_trend.get("trend") or ""), str(phase.get("phase") or ""))
    if continuation and side in ("CE", "PE"):
        trend_ok = True

    if phase.get("start_premium") and side in ("CE", "PE"):
        seeds = side_seed_ltp or {}
        ltps = side_ltp or {}
        seed = _num(seeds.get(side)) or _num(ltps.get(side))
        ltp = _num(ltps.get(side)) or seed
        strike = _num(candidate_strike)
        if strike <= 0 and spot > 0:
            step = 100.0 if sym == "SENSEX" else 50.0
            strike = round(spot / step) * step
        ticket = build_gann_ticket(
            side=side,
            seed_ltp=seed,
            current_ltp=ltp,
            strike=strike,
            expected_index_pts=_num(probs.get("expected_index_pts")),
            delta=delta,
            fibs=phase.get("fibs") if isinstance(phase.get("fibs"), dict) else {},
            spot=spot,
        )
        buy_ok, reason = _compute_buy_ok_from_ticket(
            phase_name=str(phase.get("phase") or ""),
            ticket=ticket,
            trend_ok=trend_ok,
            h1_trend=str(h1_trend.get("trend") or ""),
        )

    setup_valid = (
        bool(ladder.get("frozen") or ladder.get("status") == "frozen")
        and side in ("CE", "PE")
        and str(phase.get("phase")) not in ("NO_RANGE", "INVALID")
        and trend_ok
    )
    phase_name = str(phase.get("phase") or "")
    # BREAK_OUT / mid-range must keep side so MoveBubble can prepare while waiting pullback
    bubble_arm = phase_name in (
        "APPROACHING", "EDGE_TOUCH", "PULLBACK_OK", "EDGE_REJECT", "BREAK_OUT", "IN_RANGE",
    )
    setup_for_bubble = bool(
        setup_valid and (buy_ok or phase.get("start_premium") or bubble_arm)
    )

    out = {
        "available": True,
        "enabled": True,
        "auto": auto_enabled(),
        "range": {
            "day_low": ladder.get("day_low"),
            "day_high": ladder.get("day_high"),
            "eq_50": ladder.get("eq_50"),
            "height": ladder.get("height"),
            "frozen": True,
            "status": "frozen",
            "source": "h1_ladder",
        },
        "ladder": {
            "zones": ladder.get("zones"),
            "stack": ladder.get("stack"),
            "active_zone": ladder.get("active_zone"),
            "support_zone": ladder.get("support_zone"),
            "resistance_zone": ladder.get("resistance_zone"),
            "active_index": ladder.get("active_index"),
            "height": ladder.get("height"),
            "gap": ladder.get("gap"),
            "gap_mode": ladder.get("gap_mode"),
            "key_count": ladder.get("key_count"),
            "frozen": True,
            "extended": bool(ladder.get("extended")),
        },
        "active_zone": ladder.get("active_zone"),
        "support_zone": ladder.get("support_zone"),
        "resistance_zone": ladder.get("resistance_zone"),
        "h1_trend": h1_trend,
        "probs": probs,
        "edge_score": edge_score,
        "phase": phase.get("phase"),
        "phase_detail": phase,
        # Emit side on continuation even before full setup_valid — stops CE sticky fight
        "side": side if (setup_valid or continuation) and side in ("CE", "PE") else "",
        "allowed_side": side if (setup_valid or continuation) and side in ("CE", "PE") else "",
        "setup_valid": setup_for_bubble or (continuation and side in ("CE", "PE") and trend_ok),
        "buy_ok": bool(buy_ok and auto_enabled() and trend_ok),
        "ticket": ticket,
        "reason": reason if not (continuation and not buy_ok) else (reason or "h1_down_below_cont"),
        "continuation": continuation,
        "location": loc,
        "ladder_extended": bool(ladder.get("extended")),
        "chart_lines": ladder_chart_overlays(ladder),
        "updated_at": time.time(),
    }
    sess = _session(sym)
    with _LOCK:
        sess["last"] = out
        sess["phase"] = out["phase"]
    return out


def funds_check(
    *,
    available_balance: float,
    premium_ltp: float,
    lot_size: int,
    num_lots: int = 1,
) -> Dict[str, Any]:
    """Amount needed vs balance; shortfall warning; block place if underfunded."""
    ltp = max(_num(premium_ltp), 0.0)
    ls = max(int(lot_size or 1), 1)
    lots = max(int(num_lots or 1), 1)
    qty = ls * lots
    needed = round(ltp * qty, 2)
    bal = _num(available_balance)
    shortfall = round(max(0.0, needed - bal), 2)
    ok = bal + 1e-6 >= needed and needed > 0
    out = {
        "ok": ok,
        "available_balance": round(bal, 2),
        "amount_needed": needed,
        "shortfall": shortfall,
        "num_lots": lots,
        "lot_size": ls,
        "qty": qty,
        "warning": (
            None
            if ok
            else f"Not enough funds — need ₹{shortfall:,.0f} more (need ₹{needed:,.0f}, have ₹{bal:,.0f})"
        ),
        "block_order": not ok,
    }
    # #region agent log
    try:
        import json as _json, time as _time
        with open("/Users/akash/Documents/Nifty-OB/.cursor/debug-d4f40f.log", "a") as _f:
            _f.write(_json.dumps({
                "sessionId": "d4f40f",
                "hypothesisId": "B_D_E",
                "location": "a_zone.py:funds_check",
                "message": "funds_check result",
                "data": {
                    "premium_ltp": ltp,
                    "lot_size": ls,
                    "num_lots": lots,
                    "qty": qty,
                    "needed": needed,
                    "bal": bal,
                    "ok": ok,
                    "shortfall": shortfall,
                },
                "timestamp": int(_time.time() * 1000),
            }) + "\n")
    except Exception:
        pass
    # #endregion
    return out
