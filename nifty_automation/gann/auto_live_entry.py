"""Cockpit BUY → auto live 1-lot entry helpers.

Pure edge detection + ticket risk math + high-prob gate + durable dedupe.
Order placement is injected by the app. Signal / MTF / CPR logic is untouched.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from gann.cockpit_view import LOT_SIZES
from gann.strike_ranker import target_band

_LOCK = threading.Lock()
_STICKY_KEYS: Set[str] = set()  # cleared when leaving BUY (poll spam)
_PENDING_KEYS: Set[str] = set()  # in-flight LIVE orders — never clear on leave BUY
_DURABLE_KEYS: Set[str] = set()  # survived fills; loaded from disk
_DAY_LOCKS: Set[str] = set()  # "SYMBOL|YYYY-MM-DD" one auto fill per day
_LAST_STATE: Dict[str, str] = {}  # symbol → last cockpit state
_FIRED_FILE: Optional[Path] = None
_LOADED = False

_IST = timezone(timedelta(hours=5, minutes=30))


def _fired_path() -> Path:
    global _FIRED_FILE
    if _FIRED_FILE is not None:
        return _FIRED_FILE
    override = os.environ.get("AUTO_LIVE_FIRED_PATH", "").strip()
    if override:
        _FIRED_FILE = Path(override)
    else:
        root = Path(__file__).resolve().parents[1]  # nifty_3layer_system/
        _FIRED_FILE = root / "data" / "auto_cockpit_fired.json"
    return _FIRED_FILE


def enabled() -> bool:
    # Re-read .env so flipping AUTO_LIVE_1LOT does not require a full process restart.
    try:
        from pathlib import Path
        from dotenv import load_dotenv

        env_path = Path(__file__).resolve().parents[1] / ".env"
        if env_path.exists():
            load_dotenv(env_path, override=True)
    except Exception:
        pass
    return os.environ.get("AUTO_LIVE_1LOT", "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def min_prob_pct() -> float:
    return _num(os.environ.get("AUTO_LIVE_MIN_PROB", 60), 60.0)


def min_setup_score() -> float:
    return _num(os.environ.get("AUTO_LIVE_MIN_SETUP", 55), 55.0)


def live_conf_floor() -> float:
    from gann.live_confidence import live_conf_min

    return live_conf_min()


def min_target_pts() -> float:
    """Minimum option-premium points (entry→target) required for auto entry."""
    return max(1.0, _num(os.environ.get("MIN_TARGET_PTS", 20), 20.0))


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _today_ist() -> str:
    return datetime.now(_IST).strftime("%Y-%m-%d")


def default_lot_units(symbol: str) -> int:
    return int(LOT_SIZES.get(str(symbol or "").upper(), 65) or 65)


def day_lock_key(symbol: str, day: Optional[str] = None) -> str:
    return f"{str(symbol or '').upper()}|{day or _today_ist()}"


def ticket_pts(symbol: str, ticket: Optional[Dict[str, Any]] = None) -> Tuple[float, float]:
    """Return (target_pts, sl_pts) matching cockpit strip ticket math."""
    t = ticket if isinstance(ticket, dict) else {}
    target_pts = _num(t.get("target_pts"))
    sl_pts = _num(t.get("sl_pts"))
    if target_pts <= 0 or sl_pts <= 0:
        lo, hi = target_band(symbol)
        mid = (lo + hi) / 2.0
        if target_pts <= 0:
            target_pts = mid
        if sl_pts <= 0:
            sl_pts = 0.6 * mid
    return round(target_pts, 2), round(sl_pts, 2)


def risk_levels_from_fill(
    fill: float,
    *,
    symbol: str,
    ticket: Optional[Dict[str, Any]] = None,
) -> Dict[str, float]:
    """Build SL/target after fill.

    Prefer absolute ticket levels (pricing or Gann E/T/SL) when present.
    Only fall back to fill ± pts when the ticket has no usable absolute levels.
    If fill chased too far above planned root → mark chase (caller should not widen SL).
    """
    t = ticket if isinstance(ticket, dict) else {}
    fill_n = _num(fill)
    target_pts, sl_pts = ticket_pts(symbol, t)
    planned_entry = _num(t.get("entry"))
    planned_sl = _num(t.get("sl"))
    planned_target = _num(t.get("target"))
    ticket_src = (
        "pricing_ticket"
        if str(t.get("engine") or "").lower() == "pricing_native"
        else "gann_ticket"
    )

    if fill_n <= 0:
        return {
            "fill": 0.0,
            "target_pts": target_pts,
            "sl_pts": sl_pts,
            "sl": round(planned_sl, 2) if planned_sl > 0 else 0.0,
            "target": round(planned_target, 2) if planned_target > 0 else 0.0,
            "sl_source": ticket_src if planned_sl > 0 else "pts",
        }

    # Chase detection: filled far above planned root
    if planned_entry > 0:
        chase_tol = max(3.0, planned_entry * 0.06)
        if fill_n > planned_entry + chase_tol:
            return {
                "fill": round(fill_n, 2),
                "target_pts": target_pts,
                "sl_pts": sl_pts,
                "sl": round(planned_sl, 2) if planned_sl > 0 else 0.0,
                "target": round(planned_target, 2) if planned_target > 0 else 0.0,
                "rr": 0.0,
                "sl_source": "chase_reject",
                "chase": True,
                "planned_entry": round(planned_entry, 2),
            }

    # Absolute roots from pricing / Gann cockpit ticket
    if planned_sl > 0 and planned_target > planned_sl:
        near_root = (
            planned_entry <= 0
            or abs(fill_n - planned_entry) <= max(3.0, planned_entry * 0.10)
        )
        sl_ok = planned_sl < fill_n - 0.04
        tgt_ok = planned_target > fill_n + 0.04
        if near_root and sl_ok and tgt_ok:
            rr = round((planned_target - fill_n) / max(0.01, fill_n - planned_sl), 2)
            return {
                "fill": round(fill_n, 2),
                "target_pts": round(planned_target - fill_n, 2),
                "sl_pts": round(fill_n - planned_sl, 2),
                "sl": round(planned_sl, 2),
                "target": round(planned_target, 2),
                "rr": rr,
                "sl_source": ticket_src,
                "planned_entry": round(planned_entry, 2) if planned_entry > 0 else 0.0,
            }

    sl = round(max(0.05, fill_n - sl_pts), 2)
    target = round(fill_n + target_pts, 2)
    # If absolute SL still valid under a drifted fill, keep it
    if planned_sl > 0 and planned_sl < fill_n - 0.04:
        sl = round(planned_sl, 2)
        sl_pts = round(fill_n - sl, 2)
    if planned_target > fill_n + 0.04:
        target = round(planned_target, 2)
        target_pts = round(target - fill_n, 2)
    if sl >= fill_n:
        sl = round(max(0.05, fill_n * 0.88), 2)
    if target <= fill_n:
        target = round(fill_n + max(1.0, target_pts), 2)
    rr = round((target - fill_n) / max(0.01, fill_n - sl), 2)
    return {
        "fill": round(fill_n, 2),
        "target_pts": target_pts,
        "sl_pts": sl_pts,
        "sl": sl,
        "target": target,
        "rr": rr,
        "sl_source": ticket_src if planned_sl > 0 and abs(sl - planned_sl) < 0.02 else "pts",
        "planned_entry": round(planned_entry, 2) if planned_entry > 0 else 0.0,
    }


def resolve_prob_pct(live_signal: Optional[Dict[str, Any]], ticket: Optional[Dict[str, Any]] = None) -> float:
    """Prefer p_target_before_sl_est, then mid, then ticket.prob_target_pct."""
    pkt = live_signal if isinstance(live_signal, dict) else {}
    best = pkt.get("best") if isinstance(pkt.get("best"), dict) else {}
    t = ticket if isinstance(ticket, dict) else {}
    ck = pkt.get("cockpit") if isinstance(pkt.get("cockpit"), dict) else {}
    if not t and isinstance(ck.get("ticket"), dict):
        t = ck["ticket"]

    p_before = _num(best.get("p_target_before_sl_est"))
    if p_before > 0:
        return round(p_before * 100.0, 2) if p_before <= 1.5 else round(p_before, 2)

    p_mid = _num(best.get("p_target_mid_est"))
    if p_mid > 0:
        return round(p_mid * 100.0, 2) if p_mid <= 1.5 else round(p_mid, 2)

    pct = _num(t.get("prob_target_pct") or ck.get("confidence_pct"))
    if pct > 0:
        return round(pct, 2)
    return 0.0


def resolve_setup_score(live_signal: Optional[Dict[str, Any]]) -> float:
    pkt = live_signal if isinstance(live_signal, dict) else {}
    ck = pkt.get("cockpit") if isinstance(pkt.get("cockpit"), dict) else {}
    score = _num(pkt.get("setup_score") or ck.get("setup_score") or ck.get("confidence_pct"))
    return score


def resolve_live_confidence(live_signal: Optional[Dict[str, Any]]) -> float:
    """Prefer packet live_confidence_pct, then cockpit Conf, then recompute."""
    pkt = live_signal if isinstance(live_signal, dict) else {}
    ck = pkt.get("cockpit") if isinstance(pkt.get("cockpit"), dict) else {}
    detail = pkt.get("live_confidence") if isinstance(pkt.get("live_confidence"), dict) else {}
    ck_detail = ck.get("live_confidence") if isinstance(ck.get("live_confidence"), dict) else {}

    for src in (
        pkt.get("live_confidence_pct"),
        detail.get("live_confidence_pct"),
        ck.get("confidence_pct"),
        ck_detail.get("live_confidence_pct"),
    ):
        n = _num(src)
        if n > 0:
            return round(n, 2)

    from gann.live_confidence import compute_live_confidence

    computed = compute_live_confidence(pkt, side=pkt.get("side"), market_regime=pkt.get("market_regime"))
    return float(computed.get("live_confidence_pct") or 0)


def resolve_regime_mult(live_signal: Optional[Dict[str, Any]]) -> float:
    pkt = live_signal if isinstance(live_signal, dict) else {}
    detail = pkt.get("live_confidence") if isinstance(pkt.get("live_confidence"), dict) else {}
    ck = pkt.get("cockpit") if isinstance(pkt.get("cockpit"), dict) else {}
    ck_detail = ck.get("live_confidence") if isinstance(ck.get("live_confidence"), dict) else {}
    for src in (detail.get("regime_mult"), ck.get("regime_mult"), ck_detail.get("regime_mult")):
        n = _num(src)
        if n > 0:
            return round(n, 4)
    return 1.0


def _cpr_place_ok(pkt: Dict[str, Any], ck: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
    """True only when frozen/lifecycle place_ok is explicitly True."""
    fr = ck.get("frozen_rulebook") if isinstance(ck.get("frozen_rulebook"), dict) else {}
    life = ck.get("level_lifecycle") if isinstance(ck.get("level_lifecycle"), dict) else {}
    if not life and isinstance(fr.get("lifecycle"), dict):
        life = fr.get("lifecycle") or {}
    m1s = pkt.get("m1_setup") if isinstance(pkt.get("m1_setup"), dict) else {}
    m1_fr = m1s.get("frozen_rulebook") if isinstance(m1s.get("frozen_rulebook"), dict) else {}
    place_ok = fr.get("place_ok")
    if place_ok is None:
        place_ok = life.get("place_ok")
    if place_ok is None:
        place_ok = m1_fr.get("place_ok")
    if place_ok is None:
        place_ok = m1s.get("place_ok")
    meta = {
        "frozen": fr,
        "lifecycle": life,
        "m1_frozen": m1_fr,
        "place_ok": bool(place_ok is True),
    }
    return bool(place_ok is True), meta


def _cpr_side_and_ticket(meta: Dict[str, Any], ck: Dict[str, Any], pkt: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    fr = meta.get("frozen") if isinstance(meta.get("frozen"), dict) else {}
    life = meta.get("lifecycle") if isinstance(meta.get("lifecycle"), dict) else {}
    side = str(
        life.get("side")
        or fr.get("entry_side")
        or ck.get("side")
        or ""
    ).upper()
    ticket = life.get("ticket") if isinstance(life.get("ticket"), dict) else None
    if not ticket and isinstance(fr.get("index_ticket"), dict):
        ticket = fr.get("index_ticket")
    return side, ticket or {}


def extract_buy_intent(
    live_signal: Optional[Dict[str, Any]],
    *,
    oc_data: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """CPR pilot: FVG-locked ticket preferred; fire only when LTP hits frozen entry."""
    pkt = live_signal if isinstance(live_signal, dict) else {}
    if pkt.get("available") is False:
        return None
    ck = pkt.get("cockpit") if isinstance(pkt.get("cockpit"), dict) else {}
    state = str(ck.get("state") or "").upper()

    place_ok, meta = _cpr_place_ok(pkt, ck)
    if not place_ok:
        return None

    _ = state  # cockpit state advisory only for CPR auto

    from gann import cpr_fvg_lock

    lock = pkt.get("cpr_fvg_lock") if isinstance(pkt.get("cpr_fvg_lock"), dict) else {}
    if not lock.get("active"):
        lock = ck.get("cpr_fvg_lock") if isinstance(ck.get("cpr_fvg_lock"), dict) else {}
    # Session-shaped lock may live only on packet after apply
    sess_lock = None
    if lock.get("active") and isinstance(lock.get("premium_ticket"), dict):
        sess_lock = lock
    elif lock.get("active") and _num(lock.get("entry")) > 0:
        sess_lock = {
            "active": True,
            "side": lock.get("side"),
            "premium_ticket": {
                "entry": _num(lock.get("entry")),
                "target": _num(lock.get("target")),
                "sl": _num(lock.get("sl")),
                "strike": _num(lock.get("strike")),
                "mark": _num(lock.get("mark") or lock.get("entry")),
                "side": lock.get("side"),
            },
        }

    side, life_ticket = _cpr_side_and_ticket(meta, ck, pkt)
    if sess_lock and str(sess_lock.get("side") or "").upper() in ("CE", "PE"):
        side = str(sess_lock.get("side") or "").upper()
    if side not in ("CE", "PE"):
        return None

    symbol = str(ck.get("symbol") or pkt.get("symbol") or "").upper()
    spot = _num(ck.get("spot") or pkt.get("spot"))
    index_pts = _num(life_ticket.get("index_pts"), 40.0) or 40.0
    prem_need = _num(life_ticket.get("premium_target_pts"), 20.0) or 20.0
    prem_sl = _num(life_ticket.get("premium_sl_pts"))

    strike = 0.0
    ticket: Dict[str, Any] = {}

    # Prefer frozen FVG-lock premium levels
    if sess_lock:
        prem = sess_lock.get("premium_ticket") if isinstance(sess_lock.get("premium_ticket"), dict) else {}
        strike = _num(prem.get("strike"))
        if strike <= 0:
            best = pkt.get("best") if isinstance(pkt.get("best"), dict) else {}
            strike = _num(best.get("strike") or (ck.get("candidate") or {}).get("strike"))
        live_mark = _num(
            prem.get("mark")
            or (pkt.get("pricing_ticket") or {}).get("mark")
            or (ck.get("candidate") or {}).get("premium")
            or (pkt.get("best") or {}).get("premium")
        )
        if not cpr_fvg_lock.entry_hit(sess_lock, live_mark):
            return None
        ticket = {
            "entry": _num(prem.get("entry")),
            "target": _num(prem.get("target")),
            "t1": _num(prem.get("t1")) or None,
            "sl": _num(prem.get("sl")),
            "mark": live_mark or _num(prem.get("entry")),
            "target_pts": _num(prem.get("target_pts") or prem_need),
            "sl_pts": _num(prem.get("sl_pts") or prem_sl),
            "setup_label": "CPR FVG lock",
            "engine": "cpr_fvg_lock",
            "lot_size": default_lot_units(symbol),
            "recommended_lots": 1,
            "rr": prem.get("rr"),
            "index_pts": index_pts,
            "premium_target_pts": prem_need,
            "fvg_lock": True,
        }

    if strike <= 0 or not ticket:
        # No lock yet — do not chase live rebuild; wait for FVG lock
        if not sess_lock:
            return None
        cpr_px = ck.get("cpr_pricing") if isinstance(ck.get("cpr_pricing"), dict) else {}
        if not cpr_px:
            cpr_px = pkt.get("cpr_pricing") if isinstance(pkt.get("cpr_pricing"), dict) else {}
        if cpr_px.get("ok") and _num(cpr_px.get("strike")) > 0:
            strike = _num(cpr_px.get("strike"))
            px_t = cpr_px.get("ticket") if isinstance(cpr_px.get("ticket"), dict) else {}
            if px_t.get("available") and not px_t.get("blocks_entry"):
                ticket = {
                    "entry": _num(px_t.get("entry")),
                    "target": _num(px_t.get("target")),
                    "t1": _num(px_t.get("t1")) or None,
                    "sl": _num(px_t.get("sl")),
                    "mark": _num(px_t.get("mark") or px_t.get("entry")),
                    "target_pts": _num(px_t.get("target_pts") or prem_need),
                    "sl_pts": _num(px_t.get("sl_pts") or prem_sl),
                    "setup_label": "CPR + pricing strike",
                    "engine": "cpr_pricing",
                    "lot_size": default_lot_units(symbol),
                    "recommended_lots": 1,
                    "rr": px_t.get("rr"),
                    "index_pts": index_pts,
                    "premium_target_pts": prem_need,
                }

    if strike <= 0 or not ticket:
        from gann import pricing_oracle

        chain = oc_data if isinstance(oc_data, dict) else (
            pkt.get("oc_data") if isinstance(pkt.get("oc_data"), dict) else None
        )
        step = 50.0 if symbol in ("NIFTY", "SENSEX") else 100.0
        if symbol == "BANKNIFTY":
            step = 100.0
        # Only if we already have a lock with entry but missing strike
        if not sess_lock:
            return None
        pick = pricing_oracle.select_strike_covering_premium(
            side=side,
            spot=spot,
            index_pts=index_pts,
            premium_target_pts=prem_need,
            oc_data=chain,
            symbol=symbol,
            strike_step=step,
            premium_sl_pts=prem_sl,
        )
        if not pick.get("ok"):
            return None
        strike = _num(pick.get("strike"))
        # Keep frozen entry/target/sl from lock; only take strike from pick
        prem = sess_lock.get("premium_ticket") if isinstance(sess_lock.get("premium_ticket"), dict) else {}
        if _num(prem.get("entry")) > 0:
            ticket = {
                "entry": _num(prem.get("entry")),
                "target": _num(prem.get("target")),
                "t1": _num(prem.get("t1")) or None,
                "sl": _num(prem.get("sl")),
                "mark": _num(prem.get("mark") or prem.get("entry")),
                "target_pts": _num(prem.get("target_pts") or prem_need),
                "sl_pts": _num(prem.get("sl_pts") or prem_sl),
                "setup_label": "CPR FVG lock",
                "engine": "cpr_fvg_lock",
                "lot_size": default_lot_units(symbol),
                "recommended_lots": 1,
                "rr": prem.get("rr"),
                "index_pts": index_pts,
                "premium_target_pts": prem_need,
                "fvg_lock": True,
            }
        else:
            return None

    if side not in ("CE", "PE") or strike <= 0 or _num(ticket.get("entry")) <= 0:
        return None
    if _num(ticket.get("target")) <= _num(ticket.get("entry")):
        return None

    bar_time = pkt.get("bar_time")
    life = meta.get("lifecycle") if isinstance(meta.get("lifecycle"), dict) else {}
    eng = "cpr_fvg_lock" if ticket.get("fvg_lock") else "cpr"
    key = (
        f"{symbol}|{side}|{strike:.0f}|{eng}|"
        f"{int(ticket.get('entry') or 0)}|{bar_time or life.get('phase') or 'cpr'}"
    )
    prob_pct = resolve_prob_pct(pkt, ticket)
    setup = resolve_setup_score(pkt)
    live_conf = resolve_live_confidence(pkt)
    if prob_pct <= 0:
        prob_pct = 70.0
    if setup <= 0:
        setup = 70.0
    if live_conf <= 0:
        live_conf = live_conf_floor()
    regime_mult = resolve_regime_mult(pkt)
    t_pts, _sl_pts = ticket_pts(symbol, ticket)
    return {
        "key": key,
        "symbol": symbol,
        "side": side,
        "strike": strike,
        "ticket": ticket,
        "target_pts": t_pts,
        "premium": _num(ticket.get("entry") or ticket.get("mark")),
        "lot_size": int(_num(ticket.get("lot_size"), default_lot_units(symbol)) or default_lot_units(symbol)),
        "prob_pct": prob_pct,
        "setup_score": setup,
        "live_confidence_pct": live_conf,
        "regime_mult": regime_mult,
        "day_lock": day_lock_key(symbol),
        "source": "cpr_fvg_lock" if ticket.get("fvg_lock") else "cpr_pricing",
        "fvg_lock": bool(ticket.get("fvg_lock")),
    }


def _ensure_loaded() -> None:
    global _LOADED
    with _LOCK:
        if _LOADED:
            return
        _load_fired_unlocked()
        _LOADED = True


def _load_fired_unlocked() -> None:
    path = _fired_path()
    try:
        if not path.exists():
            return
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception:
        return
    keys = data.get("keys") if isinstance(data, dict) else None
    days = data.get("day_locks") if isinstance(data, dict) else None
    if isinstance(keys, list):
        for k in keys:
            if k:
                _DURABLE_KEYS.add(str(k))
    if isinstance(days, list):
        for d in days:
            if d:
                _DAY_LOCKS.add(str(d))
    # Also accept list-of-records shape
    records = data.get("records") if isinstance(data, dict) else None
    if isinstance(records, list):
        for row in records:
            if not isinstance(row, dict):
                continue
            k = row.get("key")
            if k:
                _DURABLE_KEYS.add(str(k))
            dk = row.get("day_lock") or (
                f"{row.get('symbol')}|{row.get('day')}" if row.get("symbol") and row.get("day") else ""
            )
            if dk:
                _DAY_LOCKS.add(str(dk))


def _save_fired_unlocked() -> None:
    path = _fired_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "keys": sorted(_DURABLE_KEYS),
            "day_locks": sorted(_DAY_LOCKS),
            "updated_at": datetime.now(_IST).isoformat(),
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception:
        pass


def note_state(symbol: str, state: str) -> None:
    """Track last cockpit state; clear sticky keys when leaving BUY (not durable/pending/day locks)."""
    _ensure_loaded()
    sym = str(symbol or "").upper()
    st = str(state or "").upper()
    with _LOCK:
        prev = _LAST_STATE.get(sym, "")
        _LAST_STATE[sym] = st
        if prev == "BUY" and st != "BUY":
            dead = [
                k
                for k in _STICKY_KEYS
                if k.startswith(f"{sym}|")
                and k not in _DURABLE_KEYS
                and k not in _PENDING_KEYS
            ]
            for k in dead:
                _STICKY_KEYS.discard(k)


def already_fired(key: str, *, day_lock: str = "") -> bool:
    _ensure_loaded()
    with _LOCK:
        if key in _STICKY_KEYS or key in _DURABLE_KEYS or key in _PENDING_KEYS:
            return True
        if day_lock and day_lock in _DAY_LOCKS:
            return True
        return False


def mark_fired(key: str) -> bool:
    """Sticky mark for this BUY attempt. Return True if newly marked."""
    _ensure_loaded()
    with _LOCK:
        if key in _STICKY_KEYS or key in _DURABLE_KEYS or key in _PENDING_KEYS:
            return False
        _STICKY_KEYS.add(key)
        return True


def mark_pending(key: str) -> None:
    """Keep in-flight LIVE order locked even if cockpit leaves BUY."""
    with _LOCK:
        _PENDING_KEYS.add(key)
        _STICKY_KEYS.add(key)


def clear_pending(key: str) -> None:
    with _LOCK:
        _PENDING_KEYS.discard(key)


def clear_fired(key: str) -> None:
    """Clear sticky attempt key only (not durable fill records)."""
    with _LOCK:
        _STICKY_KEYS.discard(key)
        _PENDING_KEYS.discard(key)


def record_successful_fill(
    *,
    key: str,
    symbol: str,
    side: str,
    strike: float,
    position_id: Any,
    day_lock: Optional[str] = None,
) -> None:
    """Persist fill so restart / later BUY cannot re-fire same key or same symbol-day."""
    _ensure_loaded()
    dk = day_lock or day_lock_key(symbol)
    with _LOCK:
        _STICKY_KEYS.add(key)
        _DURABLE_KEYS.add(key)
        _DAY_LOCKS.add(dk)
        _PENDING_KEYS.discard(key)
        # Keep a small records list for audit by rewriting from sets + last row
        path = _fired_path()
        records: List[Dict[str, Any]] = []
        try:
            if path.exists():
                prev = json.loads(path.read_text(encoding="utf-8") or "{}")
                if isinstance(prev.get("records"), list):
                    records = [r for r in prev["records"] if isinstance(r, dict)]
        except Exception:
            records = []
        records.append(
            {
                "key": key,
                "symbol": str(symbol).upper(),
                "side": str(side).upper(),
                "strike": float(strike),
                "position_id": position_id,
                "day": dk.split("|")[-1] if "|" in dk else _today_ist(),
                "day_lock": dk,
                "ts": datetime.now(_IST).isoformat(),
            }
        )
        # Cap audit trail
        records = records[-200:]
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "keys": sorted(_DURABLE_KEYS),
                        "day_locks": sorted(_DAY_LOCKS),
                        "records": records,
                        "updated_at": datetime.now(_IST).isoformat(),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            _save_fired_unlocked()


def reset_for_tests(*, fired_path: Optional[str] = None) -> None:
    global _LOADED, _FIRED_FILE
    with _LOCK:
        _STICKY_KEYS.clear()
        _DURABLE_KEYS.clear()
        _DAY_LOCKS.clear()
        _LAST_STATE.clear()
        _LOADED = False
        if fired_path is not None:
            _FIRED_FILE = Path(fired_path)
        else:
            _FIRED_FILE = None


def should_auto_exit_on_target(risk: Optional[Dict[str, Any]]) -> bool:
    """True when first premium Target should market-exit (same reliability as SL).

    Explicit ``auto_target_exit=False`` opts out. If the key is missing but a
    target is stamped, default ON so cockpit/CPR fills always flatten at T1.
    """
    if not isinstance(risk, dict):
        return False
    if "auto_target_exit" in risk:
        return bool(risk.get("auto_target_exit"))
    try:
        return float(risk.get("target") or 0) > 0
    except (TypeError, ValueError):
        return False


def structure_abort_auto_enabled() -> bool:
    """When 1, reclaim / stall / structure abort market-flattens open size."""
    return str(os.getenv("STRUCTURE_ABORT_AUTO", "1") or "1").strip().lower() in (
        "1", "true", "yes", "on",
    )


def maybe_exit_open(
    live_signal: Optional[Dict[str, Any]],
    *,
    has_open_position: bool = False,
) -> Dict[str, Any]:
    """Detect CPR manage exit + structure/reclaim/stall abort on an open position.

    Returns advisory always; `should_flatten` is True only when STRUCTURE_ABORT_AUTO is on
    (or CPR manage says flatten). Caller owns broker/paper exit via managed exit.
    """
    if not has_open_position or not isinstance(live_signal, dict):
        return {"abort": False, "should_flatten": False, "reason": "no_position"}

    open_pos = live_signal.get("open_position") if isinstance(live_signal.get("open_position"), dict) else {}
    chain = live_signal.get("bubble_chain") if isinstance(live_signal.get("bubble_chain"), dict) else {}
    action = str(chain.get("action") or "").upper()
    reclaim = bool(live_signal.get("reclaim_abort"))

    # CPR-native manage: trail/advisory only — NEVER flatten.
    # A false magnet_fail on live active PDH previously claimed the exit and
    # blocked the real premium SL for minutes. Canonical SL owns auto-close.
    try:
        from gann import cpr_manage
        ck = live_signal.get("cockpit") if isinstance(live_signal.get("cockpit"), dict) else {}
        life = ck.get("level_lifecycle") if isinstance(ck.get("level_lifecycle"), dict) else {}
        fr = ck.get("frozen_rulebook") if isinstance(ck.get("frozen_rulebook"), dict) else {}
        if not life and isinstance(fr.get("lifecycle"), dict):
            life = fr["lifecycle"]
        side = str(
            open_pos.get("option_type") or open_pos.get("side")
            or life.get("side") or ""
        ).upper()
        spot = _num(live_signal.get("spot") or ck.get("spot"))
        # Only stamped entry magnet (frozen at fill) — never live lifecycle.active
        entry_mag = open_pos.get("entry_magnet") if isinstance(open_pos.get("entry_magnet"), dict) else None
        if entry_mag is None and isinstance(open_pos.get("cpr_entry_magnet"), dict):
            entry_mag = open_pos.get("cpr_entry_magnet")
        tgt = life.get("up_magnet") if side == "CE" else life.get("down_magnet")
        mags = life.get("magnets") if isinstance(life.get("magnets"), list) else None
        if not mags:
            mags = []
            for m in (life.get("up_magnet"), life.get("down_magnet"), entry_mag):
                if isinstance(m, dict):
                    mags.append(m)
        cpr_ex = cpr_manage.evaluate_cpr_manage(
            side=side,
            spot=spot,
            entry_index=_num(open_pos.get("entry_index") or open_pos.get("entry_spot") or 0.0),
            entry_premium=_num(open_pos.get("entry_ltp") or open_pos.get("entry")),
            premium_ltp=_num(open_pos.get("current_ltp") or open_pos.get("mark")),
            delta=_num(open_pos.get("delta"), 0.45),
            atr_1m=_num(live_signal.get("atr_1m"), 10.0),
            entry_magnet=entry_mag,
            target_magnet=tgt if isinstance(tgt, dict) else None,
            magnets=mags,
            candles_1m=live_signal.get("candles_1m") if isinstance(live_signal.get("candles_1m"), list) else None,
            fvg=None,  # do not invalidate from live FVG while in trade without stamp
            current_sl=_num(open_pos.get("sl")),
        )
        if cpr_ex.get("trail_sl") or cpr_ex.get("advisory"):
            return {
                "abort": False,
                "should_flatten": False,
                "reason": str(cpr_ex.get("reason") or cpr_ex.get("action") or "cpr_advise"),
                "detail": cpr_ex.get("detail") or cpr_ex.get("action"),
                "trail_sl": cpr_ex.get("trail_sl"),
                "cpr_manage": cpr_ex,
                "position_id": open_pos.get("id"),
                "current_ltp": open_pos.get("current_ltp") or open_pos.get("mark"),
                "entry_ltp": open_pos.get("entry_ltp") or open_pos.get("entry"),
                "symbol": open_pos.get("symbol") or live_signal.get("symbol"),
            }
    except Exception:
        pass

    reason = ""
    if reclaim:
        reason = "reclaim_abort"
    elif action in ("STALL_KILL", "STRUCTURE_ABORT"):
        reason = action
    else:
        return {"abort": False, "should_flatten": False, "reason": "hold", "chain_action": action or None}

    detail = chain.get("reason") if chain else "spot_reclaim_locked_magnet"
    return {
        "abort": True,
        "should_flatten": structure_abort_auto_enabled(),
        "reason": reason,
        "detail": detail,
        "trail_sl": chain.get("trail_sl"),
        "position_id": open_pos.get("id"),
        "current_ltp": open_pos.get("current_ltp") or open_pos.get("mark") or open_pos.get("entry_ltp"),
        "entry_ltp": open_pos.get("entry_ltp") or open_pos.get("entry"),
        "symbol": open_pos.get("symbol") or live_signal.get("symbol"),
    }


def resolve_leg_from_oc(
    oc_data: Optional[Dict[str, Any]],
    *,
    strike: float,
    side: str,
) -> Dict[str, Any]:
    """Pull security_id / lot / ltp from option chain row."""
    oc = oc_data if isinstance(oc_data, dict) else {}
    row: Dict[str, Any] = {}
    for fmt in (f"{strike:.6f}", str(int(strike)), str(strike), f"{strike:.2f}"):
        if fmt in oc:
            row = oc[fmt] or {}
            break
    side_u = str(side or "").upper()
    leg = (row.get("ce") or row.get("CE") or {}) if side_u == "CE" else (row.get("pe") or row.get("PE") or {})
    sec = str(leg.get("security_id") or leg.get("securityId") or "").strip()
    lot = int(_num(leg.get("lot_size") or leg.get("lotSize"), 0) or 0)
    ltp = _num(leg.get("ltp") or leg.get("last_price") or leg.get("LTP"))
    return {"security_id": sec, "lot_size": lot, "ltp": ltp, "leg": leg}


def should_attempt(
    *,
    intent: Optional[Dict[str, Any]],
    has_open_position: bool,
    trading_live: bool = False,
    auto_enabled: Optional[bool] = None,
    min_prob: Optional[float] = None,
    min_setup: Optional[float] = None,
    min_live_conf: Optional[float] = None,
) -> Tuple[bool, str]:
    """Gate auto entry for both paper and live. `trading_live` is informational only."""
    _ensure_loaded()
    if auto_enabled is None:
        auto_enabled = enabled()
    if not auto_enabled:
        return False, "disabled"
    if has_open_position:
        return False, "already_open"
    if not intent:
        return False, "no_buy"

    floor_live = min_live_conf if min_live_conf is not None else live_conf_floor()
    floor_s = min_setup if min_setup is not None else min_setup_score()
    live_conf = _num(intent.get("live_confidence_pct"))
    # Fall back to ranker prob only when live conf was never attached
    if live_conf <= 0:
        live_conf = _num(intent.get("prob_pct"))
    setup = _num(intent.get("setup_score"))

    if live_conf < floor_live:
        return False, "low_live_conf"
    if setup > 0 and setup < floor_s:
        return False, "low_setup"

    # Minimum premium capture: refuse thin tickets (< MIN_TARGET_PTS, default 20)
    floor_tgt = min_target_pts()
    ticket = intent.get("ticket") if isinstance(intent.get("ticket"), dict) else {}
    t_pts = _num(intent.get("target_pts"))
    if t_pts <= 0:
        t_pts, _ = ticket_pts(str(intent.get("symbol") or ""), ticket)
    if t_pts + 1e-9 < floor_tgt:
        return False, "target_lt_20pts"

    # If setup missing (0), still allow when live conf passes — ranker may be thin
    # Note: min_prob kept for API compat; LIVE_CONF_MIN / min_live_conf is the primary floor.
    _ = trading_live  # mode used by caller for place_order routing

    key = str(intent.get("key") or "")
    dk = str(intent.get("day_lock") or day_lock_key(str(intent.get("symbol") or "")))
    if already_fired(key, day_lock=dk):
        # Distinguish day lock vs same signal
        with _LOCK:
            if dk in _DAY_LOCKS and key not in _STICKY_KEYS and key not in _DURABLE_KEYS:
                return False, "day_locked"
        return False, "already_fired"
    return True, "ok"


PlaceOrderFn = Callable[..., Dict[str, Any]]
SetRiskFn = Callable[..., Any]


def maybe_enter(
    live_signal: Optional[Dict[str, Any]],
    *,
    symbol: str,
    oc_data: Optional[Dict[str, Any]] = None,
    has_open_position: bool = False,
    trading_live: bool = False,
    place_order: Optional[PlaceOrderFn] = None,
    set_risk: Optional[SetRiskFn] = None,
    available_balance: Optional[float] = None,
    require_funds: Optional[bool] = None,
    num_lots: int = 1,
) -> Dict[str, Any]:
    """Rising-edge cockpit BUY → place N lots and set ticket SL/target.

    Live mode: real Dhan order when funds OK. Paper mode: paper fill.
    Underfunded live → never place (no broker spam); return shortfall warning.

    place_order(security_id, quantity, symbol, option_type, strike, lot_size_per_lot, tag) → result dict
    set_risk(position_id, sl, target, auto_target_exit=True)
    """
    from gann import a_zone

    _ensure_loaded()
    sym = str(symbol or "").upper()
    ck = (live_signal or {}).get("cockpit") if isinstance(live_signal, dict) else {}
    note_state(sym, str((ck or {}).get("state") or ""))

    intent = extract_buy_intent(live_signal, oc_data=oc_data)
    if intent and not intent.get("symbol"):
        intent["symbol"] = sym

    if isinstance(live_signal, dict) and live_signal.get("reclaim_abort"):
        return {"attempted": False, "reason": "reclaim_abort", "reclaim_abort": True}

    chain = live_signal.get("bubble_chain") if isinstance(live_signal, dict) else None
    if isinstance(chain, dict) and str(chain.get("action") or "") in ("STALL_KILL", "STRUCTURE_ABORT"):
        return {
            "attempted": False,
            "reason": str(chain.get("action") or "chain_abort"),
            "chain_action": chain.get("action"),
            "trail_sl": chain.get("trail_sl"),
        }

    ok, reason = should_attempt(
        intent=intent,
        has_open_position=has_open_position,
        trading_live=trading_live,
    )
    meta: Dict[str, Any] = {
        "prob_pct": (intent or {}).get("prob_pct"),
        "setup_score": (intent or {}).get("setup_score"),
        "live_confidence_pct": (intent or {}).get("live_confidence_pct"),
        "regime_mult": (intent or {}).get("regime_mult"),
        "target_pts": (intent or {}).get("target_pts"),
        "min_prob": min_prob_pct(),
        "min_setup": min_setup_score(),
        "min_live_conf": live_conf_floor(),
        "min_target_pts": min_target_pts(),
        "trading_live": bool(trading_live),
        "trade_mode": "live" if trading_live else "paper",
    }
    if not ok or not intent:
        return {"attempted": False, "reason": reason, **meta}

    ticket = intent.get("ticket") if isinstance(intent.get("ticket"), dict) else {}
    lot_unit = int(
        _num(
            ticket.get("lot_size") or intent.get("lot_size"),
            default_lot_units(sym),
        )
        or default_lot_units(sym)
    )
    lots = max(1, int(num_lots or ticket.get("recommended_lots") or 1))
    # Gann root (square E) — required; never chase random LTP with MARKET
    root = _num(ticket.get("entry") or intent.get("premium"))
    if root <= 0:
        return {
            "attempted": False,
            "ok": False,
            "reason": "no_gann_root",
            **meta,
            "intent": intent,
        }
    meta["limit_price"] = round(root, 2)
    meta["num_lots"] = lots

    leg = resolve_leg_from_oc(oc_data, strike=float(intent["strike"]), side=str(intent["side"]))
    live_ltp = _num(leg.get("ltp") or ticket.get("mark") or root)
    meta["live_ltp"] = round(live_ltp, 2) if live_ltp > 0 else None
    # Hard no-chase: LTP already past root without pullback confirmation on intent
    chase_tol = max(3.0, root * 0.06)
    if live_ltp > root + chase_tol and not bool(intent.get("pullback_ok") or ticket.get("pullback")):
        return {
            "attempted": False,
            "ok": False,
            "reason": "chase_past_gann",
            **meta,
            "intent": intent,
        }
    bal = _num(available_balance) if available_balance is not None else _num(
        ((live_signal or {}).get("funds") or {}).get("available_balance")
        if isinstance(live_signal, dict)
        else 0
    )
    funds_premium = live_ltp if live_ltp > 0 else root
    funds = a_zone.funds_check(
        available_balance=bal,
        premium_ltp=funds_premium,
        lot_size=lot_unit,
        num_lots=lots,
    )
    meta["funds"] = funds
    if isinstance(live_signal, dict):
        live_signal["funds"] = funds
        if isinstance(live_signal.get("cockpit"), dict):
            live_signal["cockpit"]["funds"] = funds

    must_have_funds = bool(require_funds) if require_funds is not None else (
        bool(trading_live) and available_balance is not None
    )
    if must_have_funds and funds.get("block_order"):
        # Do NOT mark_fired — if balance recovers, same BUY can place once.
        return {
            "attempted": False,
            "reason": "insufficient_funds",
            "ok": False,
            **meta,
            "intent": intent,
            "warning": funds.get("warning"),
        }

    key = str(intent["key"])
    if not mark_fired(key):
        return {"attempted": False, "reason": "already_fired", **meta, "intent": intent}

    if not callable(place_order):
        clear_fired(key)
        return {"attempted": False, "reason": "no_place_fn", **meta, "intent": intent}

    sec_id = str(leg.get("security_id") or "")
    if not sec_id or sec_id == "0":
        clear_fired(key)
        return {"attempted": True, "ok": False, "reason": "no_security_id", **meta, "intent": intent}

    lot_unit = int(leg.get("lot_size") or lot_unit or default_lot_units(sym))
    qty = max(1, lot_unit * lots)

    try:
        result = place_order(
            security_id=sec_id,
            quantity=qty,
            symbol=sym,
            option_type=str(intent["side"]),
            strike=float(intent["strike"]),
            lot_size_per_lot=lot_unit,
            tag="auto_cockpit_paper" if not trading_live else "auto_cockpit",
            num_lots=lots,
            trade_mode="live" if trading_live else "paper",
            fill_price=root,
            order_type="LIMIT",
            price=root,
        ) or {}
    except TypeError:
        # Older place_order callables without LIMIT kwargs
        try:
            result = place_order(
                security_id=sec_id,
                quantity=qty,
                symbol=sym,
                option_type=str(intent["side"]),
                strike=float(intent["strike"]),
                lot_size_per_lot=lot_unit,
                tag="auto_cockpit_paper" if not trading_live else "auto_cockpit",
                num_lots=lots,
                trade_mode="live" if trading_live else "paper",
                fill_price=root,
            ) or {}
        except TypeError:
            try:
                result = place_order(
                    security_id=sec_id,
                    quantity=qty,
                    symbol=sym,
                    option_type=str(intent["side"]),
                    strike=float(intent["strike"]),
                    lot_size_per_lot=lot_unit,
                    tag="auto_cockpit_paper" if not trading_live else "auto_cockpit",
                ) or {}
            except Exception as exc:  # pragma: no cover
                clear_fired(key)
                return {
                    "attempted": True,
                    "ok": False,
                    "reason": "place_error",
                    "error": str(exc),
                    **meta,
                    "intent": intent,
                }
        except Exception as exc:  # pragma: no cover
            clear_fired(key)
            return {
                "attempted": True,
                "ok": False,
                "reason": "place_error",
                "error": str(exc),
                **meta,
                "intent": intent,
            }
    except Exception as exc:  # pragma: no cover
        clear_fired(key)
        return {
            "attempted": True,
            "ok": False,
            "reason": "place_error",
            "error": str(exc),
            **meta,
            "intent": intent,
        }

    status = str(result.get("order_status") or "").upper()
    position_id = result.get("position_id")
    fill = _num(result.get("fill_price") or result.get("avg_traded_price") or root)

    if status in ("PENDING", "TRANSIT") and not position_id:
        # Broker accepted but not final — lock until fill/reject so leave-BUY cannot double-fire
        mark_pending(key)
        return {
            "attempted": True,
            "ok": False,
            "reason": f"order_{status.lower()}",
            "result": result,
            **meta,
            "intent": intent,
        }

    if status != "TRADED" or not position_id:
        if status in ("REJECTED", "FAILED", "CANCELLED"):
            clear_fired(key)
        return {
            "attempted": True,
            "ok": False,
            "reason": f"order_{status.lower() or 'unknown'}",
            "result": result,
            **meta,
            "intent": intent,
        }

    clear_pending(key)

    levels = risk_levels_from_fill(fill, symbol=sym, ticket=intent.get("ticket"))
    if levels.get("chase") or levels.get("sl_source") == "chase_reject":
        # Filled too far above root — keep absolute ticket SL if usable, else skip inventing wide pts SL
        if not (levels.get("sl") and levels.get("target") and _num(levels.get("sl")) < fill - 0.04):
            record_successful_fill(
                key=key,
                symbol=sym,
                side=str(intent["side"]),
                strike=float(intent["strike"]),
                position_id=position_id,
                day_lock=str(intent.get("day_lock") or ""),
            )
            return {
                "attempted": True,
                "ok": True,
                "reason": "filled_chase_no_widen",
                "position_id": position_id,
                "levels": levels,
                "result": result,
                **meta,
                "intent": intent,
            }
    if callable(set_risk) and levels.get("sl") and levels.get("target"):
        try:
            set_risk(
                int(position_id),
                sl=float(levels["sl"]),
                target=float(levels["target"]),
                auto_target_exit=True,
            )
        except Exception as exc:
            # Still record fill so we do not double-buy
            record_successful_fill(
                key=key,
                symbol=sym,
                side=str(intent["side"]),
                strike=float(intent["strike"]),
                position_id=position_id,
                day_lock=str(intent.get("day_lock") or ""),
            )
            return {
                "attempted": True,
                "ok": True,
                "reason": "filled_risk_failed",
                "error": str(exc),
                "position_id": position_id,
                "levels": levels,
                "result": result,
                **meta,
                "intent": intent,
            }

    record_successful_fill(
        key=key,
        symbol=sym,
        side=str(intent["side"]),
        strike=float(intent["strike"]),
        position_id=position_id,
        day_lock=str(intent.get("day_lock") or ""),
    )

    return {
        "attempted": True,
        "ok": True,
        "reason": "filled",
        "position_id": position_id,
        "levels": levels,
        "result": result,
        **meta,
        "intent": intent,
    }
