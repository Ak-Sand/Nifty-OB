"""Freeze CPR Entry/Target/SL on first place_ok (VWAP+CPR arm; FVG optional).

Levels stop chasing spot/LTP until unlock. Premium mark/LTP still refreshes.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, Optional

# Same horizon as magnet latch (~15m)
FVG_LOCK_SEC = float(os.environ.get("CPR_FVG_LOCK_SEC", "900") or 900)


def _num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v if v is not None else default)
    except (TypeError, ValueError):
        return float(default)


def _fvg_key(fvg: Optional[Dict[str, Any]]) -> str:
    if not isinstance(fvg, dict):
        return ""
    return "|".join(
        str(x)
        for x in (
            fvg.get("side"),
            fvg.get("gap_lo") or fvg.get("lo"),
            fvg.get("gap_hi") or fvg.get("hi"),
            fvg.get("bar_time") or fvg.get("t"),
        )
    )


def _packet_lifecycle(packet: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Same precedence as cockpit: top-level → frozen_rulebook → m1_setup."""
    if not isinstance(packet, dict):
        return {}
    life = packet.get("level_lifecycle")
    if isinstance(life, dict) and life:
        return life
    fr = packet.get("frozen_rulebook") if isinstance(packet.get("frozen_rulebook"), dict) else {}
    life = fr.get("lifecycle") if isinstance(fr.get("lifecycle"), dict) else None
    if isinstance(life, dict) and life:
        return life
    m1 = packet.get("m1_setup") if isinstance(packet.get("m1_setup"), dict) else {}
    m1fr = m1.get("frozen_rulebook") if isinstance(m1.get("frozen_rulebook"), dict) else {}
    life = m1fr.get("lifecycle") if isinstance(m1fr.get("lifecycle"), dict) else None
    return life if isinstance(life, dict) else {}


def get_lock(sess: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(sess, dict):
        return None
    lock = sess.get("cpr_fvg_lock")
    return lock if isinstance(lock, dict) and lock.get("active") else None


def clear_lock(sess: Dict[str, Any]) -> None:
    if isinstance(sess, dict):
        sess["cpr_fvg_lock"] = None


def lock_expired(lock: Dict[str, Any], *, now: Optional[float] = None) -> bool:
    until = _num(lock.get("until"))
    if until <= 0:
        return True
    return float(now if now is not None else time.time()) >= until


def should_unlock(
    lock: Dict[str, Any],
    life: Optional[Dict[str, Any]],
    *,
    open_position: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
) -> str:
    """Return unlock reason or '' if lock should stay."""
    if lock_expired(lock, now=now):
        return "timeout"
    if open_position and (
        open_position.get("id")
        or open_position.get("security_id")
        or _num(open_position.get("entry") or open_position.get("entry_ltp")) > 0
    ):
        return "filled"
    life = life if isinstance(life, dict) else {}
    # Missing lifecycle on this poll — keep lock (do not treat empty as fvg_invalid)
    if not life:
        return ""
    has_fvg_ctx = bool(life.get("fvg")) or life.get("place_ok") is not None or bool(
        life.get("phase") or life.get("decision") or life.get("side")
    )
    if not has_fvg_ctx:
        return ""
    if not life.get("place_ok"):
        # Unlock only when FVG itself is gone/rejected/changed — not flow flicker
        fvg = life.get("fvg")
        lock_fvg = lock.get("fvg") if isinstance(lock.get("fvg"), dict) else {}
        # Breakout/Rejection synthetic locks: keep until timeout / side flip / filled
        if lock_fvg.get("synthetic") or str(lock.get("playbook") or "") in ("Breakout", "Rejection"):
            return ""
        if not fvg or str(fvg.get("side") or "").upper() != str(lock.get("side") or "").upper():
            return "fvg_invalid"
        if life.get("fvg_reject"):
            return "fvg_reject"
        if _fvg_key(fvg) != str(lock.get("fvg_key") or ""):
            return "fvg_changed"
        # Same FVG still present — keep lock even if place_ok flickered
        return ""
    # Opposite side
    side = str(life.get("side") or "").upper()
    if side in ("CE", "PE") and side != str(lock.get("side") or "").upper():
        return "side_flip"
    # RECLAIM / NO_TRADE style clears
    phase = str(life.get("phase") or "").upper()
    if phase in ("IDLE", "RECLAIM", "ABORT"):
        return "phase_clear"
    decision = str(life.get("decision") or "").upper()
    if decision in ("RECLAIM", "ABORT", "NO_TRADE"):
        return "decision_clear"
    return ""


def _snapshot_index_ticket(life: Dict[str, Any]) -> Dict[str, Any]:
    t = life.get("ticket") if isinstance(life.get("ticket"), dict) else {}
    entry = _num(t.get("entry_index") or t.get("entry"))
    target = _num(t.get("target_index") or t.get("target"))
    sl = _num(t.get("sl_index") or t.get("sl"))
    raw = dict(t)
    raw["entry_index"] = entry
    raw["target_index"] = target
    raw["sl_index"] = sl
    raw["entry"] = entry
    raw["target"] = target
    raw["sl"] = sl
    return {
        "entry": entry,
        "target": target,
        "sl": sl,
        "index_pts": _num(t.get("index_pts")),
        "premium_target_pts": _num(t.get("premium_target_pts")),
        "premium_sl_pts": _num(t.get("premium_sl_pts")),
        "target_label": t.get("target_label"),
        "ok": bool(t.get("ok", True)),
        "raw": raw,
    }


def _snapshot_premium(
    packet: Dict[str, Any],
    life: Dict[str, Any],
) -> Dict[str, Any]:
    px = packet.get("pricing_ticket") if isinstance(packet.get("pricing_ticket"), dict) else {}
    best = packet.get("best") if isinstance(packet.get("best"), dict) else {}
    idx = _snapshot_index_ticket(life)
    entry = _num(px.get("entry"))
    target = _num(px.get("target"))
    sl = _num(px.get("sl"))
    if entry <= 0:
        # Derive from index pts × rough delta if pricing missing
        mark = _num(best.get("premium") or best.get("ltp"))
        entry = mark
        need = _num(idx.get("premium_target_pts"), 20.0) or 20.0
        sl_need = _num(idx.get("premium_sl_pts"), need * 0.5) or need * 0.5
        target = round(entry + need, 2) if entry > 0 else 0.0
        sl = round(max(0.05, entry - sl_need), 2) if entry > 0 else 0.0
    return {
        "entry": entry,
        "target": target,
        "sl": sl,
        "t1": _num(px.get("t1")) or None,
        "mark": _num(px.get("mark") or entry),
        "strike": _num(px.get("strike") or best.get("strike")),
        "side": str(life.get("side") or best.get("side") or "").upper(),
        "rr": px.get("rr"),
        "expected_dp": px.get("expected_dp"),
        "richness": px.get("richness"),
        "setup_label": "CPR FVG lock",
        "engine": "cpr_fvg_lock",
        "available": entry > 0 and target > entry,
        "blocks_entry": False,
        "target_pts": round(max(0.0, target - entry), 2) if entry > 0 else 0.0,
        "sl_pts": round(max(0.0, entry - sl), 2) if entry > 0 and sl > 0 else 0.0,
    }


def try_acquire_lock(
    sess: Dict[str, Any],
    packet: Dict[str, Any],
    *,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """If place_ok and no lock, freeze E/T/SL (VWAP+CPR arm — FVG not required)."""
    life = _packet_lifecycle(packet)
    if not life.get("place_ok"):
        return get_lock(sess)
    side = str(life.get("side") or "").upper()
    if side not in ("CE", "PE"):
        return get_lock(sess)
    playbook = str(life.get("playbook") or "").strip() or "Magnet"
    fvg = life.get("fvg") if isinstance(life.get("fvg"), dict) else None
    fvg_ok = bool(fvg and str(fvg.get("side") or "").upper() == side)

    existing = get_lock(sess)
    if existing:
        return existing

    ts = float(now if now is not None else time.time())
    active = life.get("active") if isinstance(life.get("active"), dict) else {}
    premium = _snapshot_premium(packet, life)
    index_t = _snapshot_index_ticket(life)
    # Mandate: never freeze thin tickets (align with auto_live 20pt + ≥40 index room)
    idx_pts = _num(index_t.get("index_pts"))
    prem_pts = _num(index_t.get("premium_target_pts")) or _num(premium.get("premium_target_pts"))
    if idx_pts > 0 and idx_pts < 40.0:
        return None
    if prem_pts > 0 and prem_pts < 20.0:
        return None
    if _num(index_t.get("entry")) <= 0 and _num(premium.get("entry")) <= 0:
        return None

    # Freeze premium levels — never rewrite from live LTP after this
    premium["frozen"] = True
    premium["setup_label"] = f"CPR {playbook} lock"
    lab = str((active or {}).get("label") or "L")
    lock = {
        "active": True,
        "locked_at": ts,
        "until": ts + FVG_LOCK_SEC,
        "side": side,
        "path": str(life.get("path") or ""),
        "leg": str(life.get("leg") or ""),
        "playbook": playbook,
        "fvg_key": _fvg_key(fvg) if fvg_ok else f"vwap:{playbook}:{side}:{lab}:{int(ts)}",
        "fvg": dict(fvg) if fvg_ok else {
            "side": side,
            "synthetic": True,
            "playbook": playbook,
            "vwap_ok": life.get("vwap_ok"),
            "geometry": (life.get("session_geometry") or {}).get("mode"),
        },
        "active_magnet": dict(active) if active else {},
        "index_ticket": index_t,
        "premium_ticket": premium,
        "unlock_reason": None,
    }
    sess["cpr_fvg_lock"] = lock
    return lock


def _quote_matches_lock(
    quote: Optional[Dict[str, Any]],
    *,
    side: str,
    strike: float,
) -> float:
    """Return premium from quote only when side+strike match the lock."""
    if not isinstance(quote, dict):
        return 0.0
    q_side = str(quote.get("side") or quote.get("option_type") or "").upper()
    q_strike = _num(quote.get("strike"))
    if side in ("CE", "PE") and q_side and q_side != side:
        return 0.0
    if strike > 0 and q_strike > 0 and abs(q_strike - strike) > 0.51:
        return 0.0
    return _num(quote.get("premium") or quote.get("ltp") or quote.get("mark"))


def refresh_lock_mark(
    lock: Dict[str, Any],
    packet: Dict[str, Any],
) -> Dict[str, Any]:
    """Keep frozen E/T/SL; only update mark from locked strike+side LTP."""
    lock = dict(lock)
    prem = dict(lock.get("premium_ticket") or {})
    frozen_entry = _num(prem.get("entry"))
    frozen_target = _num(prem.get("target"))
    frozen_sl = _num(prem.get("sl"))
    side = str(prem.get("side") or lock.get("side") or "").upper()
    strike = _num(prem.get("strike") or lock.get("strike"))
    px = packet.get("pricing_ticket") if isinstance(packet.get("pricing_ticket"), dict) else {}
    best = packet.get("best") if isinstance(packet.get("best"), dict) else {}
    cand = packet.get("candidate") if isinstance(packet.get("candidate"), dict) else {}

    mark = 0.0
    for src in (px, best, cand):
        mark = _quote_matches_lock(src, side=side, strike=strike)
        if mark > 0:
            break
    if mark <= 0:
        # Side-keyed seeds on packet (same strike assumed when lock owns the ticket)
        if side == "CE":
            mark = _num(packet.get("ltp_ce") or packet.get("seed_ce"))
        elif side == "PE":
            mark = _num(packet.get("ltp_pe") or packet.get("seed_pe"))
    if mark > 0:
        prem["mark"] = mark
    # Hard pin — never let live pricing overwrite frozen plan
    if frozen_entry > 0:
        prem["entry"] = frozen_entry
    if frozen_target > 0:
        prem["target"] = frozen_target
    if frozen_sl > 0:
        prem["sl"] = frozen_sl
    if side in ("CE", "PE"):
        prem["side"] = side
    if strike > 0:
        prem["strike"] = strike
    prem["frozen"] = True
    lock["premium_ticket"] = prem
    if mark > 0:
        lock["mark"] = mark
    return lock


def apply_lock_to_packet(packet: Dict[str, Any], lock: Dict[str, Any]) -> Dict[str, Any]:
    """Overwrite lifecycle ticket + pricing_ticket with frozen levels; mark only live."""
    packet = packet
    lock = refresh_lock_mark(lock, packet)
    idx = lock.get("index_ticket") if isinstance(lock.get("index_ticket"), dict) else {}
    prem = lock.get("premium_ticket") if isinstance(lock.get("premium_ticket"), dict) else {}
    raw = dict(idx.get("raw") or {})
    raw["entry"] = _num(idx.get("entry") or raw.get("entry"))
    raw["target"] = _num(idx.get("target") or raw.get("target"))
    raw["sl"] = _num(idx.get("sl") or raw.get("sl"))
    raw["index_pts"] = idx.get("index_pts")
    raw["premium_target_pts"] = idx.get("premium_target_pts")
    raw["premium_sl_pts"] = idx.get("premium_sl_pts")
    raw["ok"] = True
    raw["frozen"] = True
    raw["fvg_lock"] = True

    def _pin_life(life_obj: Dict[str, Any]) -> Dict[str, Any]:
        lc = dict(life_obj)
        lc["ticket"] = raw
        if lock.get("active_magnet"):
            lc["active"] = dict(lock["active_magnet"])
        lc["fvg_lock"] = True
        lc["place_ok"] = True
        lc["side"] = lock.get("side") or lc.get("side")
        return lc

    life = packet.get("level_lifecycle")
    if isinstance(life, dict):
        packet["level_lifecycle"] = _pin_life(life)

    fr = packet.get("frozen_rulebook")
    if isinstance(fr, dict):
        fr = dict(fr)
        fr["place_ok"] = True
        fr["index_ticket"] = raw
        if isinstance(fr.get("lifecycle"), dict):
            fr["lifecycle"] = _pin_life(fr["lifecycle"])
        packet["frozen_rulebook"] = fr

    # Live CPR path: lifecycle lives under m1_setup — pin it so checklist stays frozen
    m1 = packet.get("m1_setup")
    if isinstance(m1, dict):
        m1 = dict(m1)
        m1fr = m1.get("frozen_rulebook") if isinstance(m1.get("frozen_rulebook"), dict) else {}
        m1fr = dict(m1fr) if m1fr else {"lifecycle": {}}
        m1fr["place_ok"] = True
        m1fr["index_ticket"] = raw
        if isinstance(m1fr.get("lifecycle"), dict):
            m1fr["lifecycle"] = _pin_life(m1fr["lifecycle"])
        elif not m1fr.get("lifecycle"):
            m1fr["lifecycle"] = _pin_life(
                {
                    "side": lock.get("side"),
                    "place_ok": True,
                    "fvg": lock.get("fvg"),
                    "ticket": raw,
                }
            )
        m1["frozen_rulebook"] = m1fr
        packet["m1_setup"] = m1

    # Frozen premium E/T/SL — mark live
    px_out = {
        "available": True,
        "blocks_entry": False,
        "entry": _num(prem.get("entry")),
        "target": _num(prem.get("target")),
        "sl": _num(prem.get("sl")),
        "t1": prem.get("t1"),
        "mark": _num(prem.get("mark") or prem.get("entry")),
        "strike": _num(prem.get("strike")),
        "side": prem.get("side") or lock.get("side"),
        "rr": prem.get("rr"),
        "expected_dp": prem.get("expected_dp"),
        "richness": prem.get("richness"),
        "setup_label": prem.get("setup_label") or "CPR FVG lock",
        "engine": "cpr_fvg_lock",
        "target_pts": prem.get("target_pts"),
        "sl_pts": prem.get("sl_pts"),
        "fvg_lock": True,
        "frozen": True,
        "alerts": [],
    }
    packet["pricing_ticket"] = px_out
    packet["cpr_fvg_lock"] = {
        "active": True,
        "side": lock.get("side"),
        "playbook": lock.get("playbook"),
        "until": lock.get("until"),
        "locked_at": lock.get("locked_at"),
        "entry": px_out.get("entry"),
        "target": px_out.get("target"),
        "sl": px_out.get("sl"),
        "strike": px_out.get("strike"),
        "premium_ticket": {
            "entry": px_out.get("entry"),
            "target": px_out.get("target"),
            "sl": px_out.get("sl"),
            "mark": px_out.get("mark"),
            "strike": px_out.get("strike"),
            "frozen": True,
        },
    }
    return packet


def update_session_lock(
    sess: Dict[str, Any],
    packet: Dict[str, Any],
    *,
    open_position: Optional[Dict[str, Any]] = None,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Acquire / refresh / clear FVG lock on sess; apply frozen levels onto packet."""
    life = _packet_lifecycle(packet)

    lock = get_lock(sess)
    if lock:
        reason = should_unlock(lock, life, open_position=open_position, now=now)
        if reason:
            clear_lock(sess)
            packet["cpr_fvg_lock"] = {"active": False, "unlock_reason": reason}
            return None
        lock = refresh_lock_mark(lock, packet)
        sess["cpr_fvg_lock"] = lock
        apply_lock_to_packet(packet, lock)
        return lock

    lock = try_acquire_lock(sess, packet, now=now)
    if lock:
        apply_lock_to_packet(packet, lock)
    return lock


def entry_hit(lock: Optional[Dict[str, Any]], live_ltp: float) -> bool:
    """True when live premium is at/below frozen entry (buy without chase)."""
    if not lock or not lock.get("active"):
        return False
    prem = lock.get("premium_ticket") if isinstance(lock.get("premium_ticket"), dict) else {}
    entry = _num(prem.get("entry"))
    ltp = _num(live_ltp)
    if entry <= 0 or ltp <= 0:
        return False
    # Allow tiny tick above entry (1% or ₹0.50)
    tol = max(0.5, entry * 0.01)
    return ltp <= entry + tol
