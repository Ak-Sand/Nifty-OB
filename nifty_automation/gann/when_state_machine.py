"""WHEN engine: setup vs trigger state machine.

Pure transitions. Orchestrator owns persistence and sticky Best strike.
States: WAIT → ARMED → TRIGGERED → IN_TRADE → EXITED → COOLDOWN → WAIT

Playbooks (via snapshot['playbook']):
  BREAK_CAPTURE  — pre-break arm / expansion impulse enter
  FAILED_RECLAIM — late enter only on reject after bounce
  SWEEP_WATCH    — never chase the break direction
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

STATES = (
    "WAIT",
    "ARMED",
    "TRIGGERED",
    "IN_TRADE",
    "EXITED",
    "COOLDOWN",
)

_SETUP_STAGES = {
    "CONTINUE_TREND",
    "SWEEP_REVERSAL",
    "RANGE_EDGE",
    "PREPARE",
    "ENTER",
    "WATCH_BREAK",
}

_TRIGGER_STAGES = {
    "CONTINUE_TREND",
    "SWEEP_REVERSAL",
}

DEFAULT_COOLDOWN_BARS = 3


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def normalize_state(state: Optional[str]) -> str:
    s = str(state or "WAIT").upper()
    return s if s in STATES else "WAIT"


def _playbook(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    pb = snapshot.get("playbook")
    return pb if isinstance(pb, dict) else {}


def setup_aligned(snapshot: Dict[str, Any], best: Optional[Dict[str, Any]]) -> bool:
    """SETUP: favourable conditions + Best strike present."""
    if not best or not best.get("strike"):
        return False
    side = str(best.get("side") or "").upper()
    if side not in ("CE", "PE"):
        return False

    # MTF permission gate: higher TF + micro must validate before ARMED
    if snapshot.get("mtf_available"):
        if not snapshot.get("mtf_setup_valid"):
            return False
        allowed = str(snapshot.get("mtf_allowed_side") or "").upper()
        if allowed in ("CE", "PE") and allowed != side:
            return False

    pb = _playbook(snapshot)
    # Playbook-driven arm (pre-break coil / failed reclaim / impulse)
    if pb.get("arm") and str(pb.get("side") or "").upper() == side:
        if pb.get("playbook") == "SWEEP_WATCH":
            return False
        fit = str(best.get("fit") or "")
        if fit == "Hard" and not snapshot.get("allow_hard_fit"):
            return False
        return True

    cpr = snapshot.get("cpr_rules") or {}
    bias = str(cpr.get("bias") or snapshot.get("side") or "").upper()
    if bias not in ("CE", "PE"):
        bias = str(snapshot.get("bias") or "").upper()
    if bias and bias != side:
        return False
    stage = str(cpr.get("stage") or snapshot.get("stage") or "").upper()
    if stage in ("NO_TRADE", "IDLE", "SCAN_LEVEL"):
        return False
    if stage == "WATCH_BREAK":
        # Arm only if playbook says so (handled above) or force
        return bool(snapshot.get("force_setup"))
    if stage and stage not in _SETUP_STAGES and stage not in ("ARMED",):
        confirm = snapshot.get("confirm") or cpr.get("confirm") or {}
        scores = confirm.get("scores") or {}
        if max(_num(scores.get("sweep")), _num(scores.get("continue"))) < 3:
            if not snapshot.get("force_setup"):
                return False
    fit = str(best.get("fit") or "")
    if fit == "Hard" and not snapshot.get("allow_hard_fit"):
        return False
    return True


def trigger_confirmed(snapshot: Dict[str, Any], best: Optional[Dict[str, Any]]) -> bool:
    """TRIGGER: playbook enter_ok + no conflict. Never chase dead impulse."""
    if not setup_aligned(snapshot, best):
        return False
    if not snapshot.get("bar_closed"):
        return False

    pb = _playbook(snapshot)
    if pb:
        if pb.get("conflict", {}).get("veto"):
            return False
        if pb.get("playbook") == "SWEEP_WATCH":
            return False
        # Explicit playbook gate
        if pb.get("enter_ok") is True:
            return True
        if pb.get("enter_ok") is False:
            return False

    # Legacy fallback when playbook missing
    if snapshot.get("trigger_ok") is True and not snapshot.get("conflict_veto"):
        return True

    cpr = snapshot.get("cpr_rules") or {}
    stage = str(cpr.get("stage") or snapshot.get("stage") or "").upper()
    if stage in _TRIGGER_STAGES:
        confirm = snapshot.get("confirm") or cpr.get("confirm") or {}
        path = str(confirm.get("reclaim_or_reject") or cpr.get("path") or "").upper()
        bars_ago = cpr.get("bars_ago")
        # Stale continuation without playbook → do not auto-enter
        if bars_ago is not None and int(bars_ago) > 2 and path in ("HELD", "HOLD"):
            return False
        if stage == "CONTINUE_TREND" and path == "REJECT":
            return True
        if stage == "SWEEP_REVERSAL" and path in ("RECLAIM",):
            # Sweep reclaim = opposite side already in bias; still require no conflict
            return not snapshot.get("conflict_veto")
        scores = confirm.get("scores") or {}
        if max(_num(scores.get("sweep")), _num(scores.get("continue"))) >= 5:
            return True
    return False


def step(
    state: str,
    *,
    snapshot: Optional[Dict[str, Any]] = None,
    best: Optional[Dict[str, Any]] = None,
    has_open_position: bool = False,
    cooldown_bars_left: int = 0,
    signal_lock: bool = False,
) -> Dict[str, Any]:
    """Advance WHEN state. Returns new_state, events, flags."""
    snapshot = dict(snapshot or {})
    state = normalize_state(state)
    events: List[str] = []
    signal = None
    new_lock = bool(signal_lock)
    new_cooldown = int(cooldown_bars_left)
    pb = _playbook(snapshot)

    # Position recover always wins
    if has_open_position:
        if state != "IN_TRADE":
            events.append("recover_position")
        return {
            "state": "IN_TRADE",
            "events": events,
            "signal": None,
            "signal_lock": True,
            "cooldown_bars_left": 0,
            "ui_timing": "IN TRADE",
            "ui_action": "Managing position",
            "playbook": pb.get("playbook"),
        }

    if state == "COOLDOWN":
        if new_cooldown > 0:
            new_cooldown -= 1
            return {
                "state": "COOLDOWN",
                "events": events,
                "signal": None,
                "signal_lock": False,
                "cooldown_bars_left": new_cooldown,
                "ui_timing": "COOLDOWN",
                "ui_action": f"Cooldown · {new_cooldown} bar(s)",
                "playbook": pb.get("playbook"),
            }
        events.append("cooldown_done")
        state = "WAIT"

    if state == "IN_TRADE":
        if snapshot.get("exit_hit"):
            events.append("exit")
            return {
                "state": "EXITED",
                "events": events,
                "signal": None,
                "signal_lock": False,
                "cooldown_bars_left": DEFAULT_COOLDOWN_BARS,
                "ui_timing": "EXITED",
                "ui_action": "Trade closed",
                "playbook": pb.get("playbook"),
            }
        if not has_open_position and not snapshot.get("force_in_trade"):
            events.append("advisory_release")
            new_lock = False
            state = "WAIT"
        else:
            return {
                "state": "IN_TRADE",
                "events": events,
                "signal": None,
                "signal_lock": True,
                "cooldown_bars_left": 0,
                "ui_timing": "IN TRADE",
                "ui_action": "Managing",
                "playbook": pb.get("playbook"),
            }

    if state == "EXITED":
        return {
            "state": "COOLDOWN",
            "events": events + ["enter_cooldown"],
            "signal": None,
            "signal_lock": False,
            "cooldown_bars_left": max(new_cooldown, DEFAULT_COOLDOWN_BARS),
            "ui_timing": "COOLDOWN",
            "ui_action": "Cooldown after exit",
            "playbook": pb.get("playbook"),
        }

    if state == "TRIGGERED":
        if has_open_position or snapshot.get("force_in_trade"):
            return {
                "state": "IN_TRADE",
                "events": events + ["entered"],
                "signal": None,
                "signal_lock": True,
                "cooldown_bars_left": 0,
                "ui_timing": "IN TRADE",
                "ui_action": "Managing",
                "playbook": pb.get("playbook"),
            }
        events.append("advisory_trigger_pulse")
        new_lock = False
        state = "ARMED" if setup_aligned(snapshot, best) else "WAIT"
        if state == "ARMED":
            return {
                "state": "ARMED",
                "events": events,
                "signal": None,
                "signal_lock": False,
                "cooldown_bars_left": new_cooldown,
                "ui_timing": "ARMED",
                "ui_action": _armed_action(pb),
                "playbook": pb.get("playbook"),
            }
        return {
            "state": "WAIT",
            "events": events,
            "signal": None,
            "signal_lock": False,
            "cooldown_bars_left": new_cooldown,
            "ui_timing": "WAIT",
            "ui_action": "No setup yet",
            "playbook": pb.get("playbook"),
        }

    if new_lock and state not in ("IN_TRADE", "TRIGGERED"):
        new_lock = False

    # Abort display when playbook vetoes while we had a side thesis
    if pb.get("playbook") == "SWEEP_WATCH" or (pb.get("abort_reasons") and not pb.get("arm") and not pb.get("enter_ok")):
        if not setup_aligned(snapshot, best):
            return {
                "state": "WAIT",
                "events": events + ["abort"],
                "signal": None,
                "signal_lock": False,
                "cooldown_bars_left": new_cooldown,
                "ui_timing": "ABORT",
                "ui_action": (pb.get("abort_reasons") or ["Stand down"])[0],
                "playbook": pb.get("playbook"),
            }

    armed = setup_aligned(snapshot, best)
    if not armed:
        return {
            "state": "WAIT",
            "events": events,
            "signal": None,
            "signal_lock": False,
            "cooldown_bars_left": new_cooldown,
            "ui_timing": "WAIT",
            "ui_action": "No setup yet",
            "playbook": pb.get("playbook"),
        }

    if trigger_confirmed(snapshot, best) and not new_lock:
        strike = best.get("strike")
        side = best.get("side")
        prem = best.get("premium")
        pb_name = pb.get("playbook") or ""
        signal = {
            "action": "BUY",
            "side": side,
            "strike": strike,
            "premium": prem,
            "symbol": snapshot.get("symbol"),
            "playbook": pb_name,
            "mode": pb.get("mode"),
            "label": f"BUY {snapshot.get('symbol', '')} {strike} {side} @ {prem} [{pb_name}]",
        }
        events.append("trigger")
        return {
            "state": "TRIGGERED",
            "events": events,
            "signal": signal,
            "signal_lock": True,
            "cooldown_bars_left": 0,
            "ui_timing": "ENTER",
            "ui_action": f"ENTER NOW · {pb.get('playbook_label') or pb_name}",
            "playbook": pb_name,
        }

    return {
        "state": "ARMED",
        "events": events,
        "signal": None,
        "signal_lock": False,
        "cooldown_bars_left": new_cooldown,
        "ui_timing": "ARMED",
        "ui_action": _armed_action(pb),
        "playbook": pb.get("playbook"),
        "context": pb.get("arm_reason") or pb.get("mode") or "",
    }


def _armed_action(pb: Dict[str, Any]) -> str:
    mode = str(pb.get("mode") or "")
    if mode == "PREBREAK":
        return "Pre-break armed — wait expansion breach"
    if mode == "IMPULSE":
        if pb.get("abort_reasons"):
            return pb["abort_reasons"][0]
        return "Impulse window — wait hold below/above"
    if mode == "RECLAIM":
        return "Wait failed reclaim"
    if pb.get("abort_reasons"):
        return pb["abort_reasons"][0]
    return "Wait for trigger"
