"""Format thin cockpit strip snapshots for Telegram (HTML).

State-change alerts only — no full MTF dump.
Dedupe ignores tick noise (micro strength, P&L, trigger text flicker).
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Set

# Only these states push Telegram (WAITING is silent — strip only).
ALERT_STATES: Set[str] = {"ARMED", "BUY", "NO_TRADE", "IN_TRADE"}


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _fmt_px(value: Any, digits: int = 1) -> str:
    n = _num(value)
    if n <= 0:
        return "—"
    return f"{n:.{digits}f}"


def _fmt_strike(value: Any) -> str:
    n = _num(value)
    if n <= 0:
        return "—"
    if abs(n - round(n)) < 0.05:
        return f"{int(round(n)):,}"
    return f"{n:,.1f}"


def _esc(text: Any) -> str:
    s = str(text or "")
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _coarse_status(status: Any) -> str:
    s = str(status or "Open").strip().lower()
    if "stop" in s:
        return "NEAR_STOP"
    if "target" in s:
        return "NEAR_TARGET"
    if "drawdown" in s or "loss" in s:
        return "DRAWDOWN"
    if "profit" in s:
        return "PROFIT"
    return "OPEN"


def cockpit_dedupe_key(cockpit: Optional[Dict[str, Any]], symbol: str = "") -> str:
    """Stable key for Telegram: ignore micro strength, P&L, and trigger wording.

    One alert per (symbol, state, side, strike[, coarse status for IN_TRADE]).
    """
    ck = cockpit or {}
    sym = str(symbol or ck.get("symbol") or "").upper()
    state = str(ck.get("state") or "WAITING").upper()
    cand = ck.get("candidate") if isinstance(ck.get("candidate"), dict) else {}
    pos = ck.get("position") if isinstance(ck.get("position"), dict) else {}

    if state == "IN_TRADE" and pos:
        side = str(pos.get("side") or "").upper()
        strike = _fmt_strike(pos.get("strike"))
        return "|".join([sym, state, side, strike, _coarse_status(pos.get("status"))])

    side = str(cand.get("side") or "").upper()
    strike = _fmt_strike(cand.get("strike"))
    if state == "WAITING":
        return f"{sym}|WAITING"
    if state == "NO_TRADE":
        return f"{sym}|NO_TRADE|{side}|{strike}"
    # ARMED / BUY — contract identity only
    return "|".join([sym, state, side, strike])


def is_priority_transition(prev_state: str, new_state: str) -> bool:
    """Always allow immediate send for these (never cooldown-block)."""
    prev = str(prev_state or "").upper()
    new = str(new_state or "").upper()
    if new == "BUY" and prev != "BUY":
        return True
    if new == "IN_TRADE" and prev != "IN_TRADE":
        return True
    if prev == "BUY" and new == "IN_TRADE":
        return True
    return False


def format_cockpit_message(
    cockpit: Optional[Dict[str, Any]],
    *,
    symbol: str = "",
    spot: Any = None,
    feed: str = "LIVE",
    heartbeat: bool = False,
) -> str:
    """HTML message mirroring the thin strip."""
    ck = cockpit or {}
    sym = str(symbol or ck.get("symbol") or "—").upper()
    state = str(ck.get("state") or "WAITING").upper()
    title = str(ck.get("title") or state)
    clock = str(ck.get("clock") or "")
    spot_n = spot if spot is not None else ck.get("spot")
    spot_s = _fmt_strike(spot_n) if _num(spot_n) > 0 else "—"
    feed_s = str(ck.get("feed") or feed or "LIVE").upper()

    header = f"<b>{_esc(sym)}</b>  {spot_s}"
    if clock:
        header += f"  ·  {_esc(clock)}"
    header += f"  ·  {_esc(feed_s)}"
    if heartbeat:
        header += "  ·  <i>heartbeat</i>"

    lines = [header, ""]

    if state == "BUY":
        lines.append(f"🟢 <b>{_esc(title)}</b>")
    elif state == "ARMED":
        lines.append(f"🔵 <b>{_esc(title)}</b>")
    elif state == "NO_TRADE":
        lines.append(f"🔴 <b>{_esc(title)}</b>")
    elif state == "IN_TRADE":
        lines.append(f"🟣 <b>{_esc(title)}</b>")
    else:
        lines.append(f"🟡 <b>{_esc(title)}</b>")

    cand = ck.get("candidate") if isinstance(ck.get("candidate"), dict) else {}
    ticket = ck.get("ticket") if isinstance(ck.get("ticket"), dict) else {}
    pos = ck.get("position") if isinstance(ck.get("position"), dict) else {}
    micro = ck.get("micro") if isinstance(ck.get("micro"), dict) else {}

    if state == "IN_TRADE" and pos:
        lines.append(
            f"{_fmt_strike(pos.get('strike'))} {_esc(pos.get('side') or '')}"
        )
        lines.append(
            f"Entry ₹{_fmt_px(pos.get('entry'))} · Mark ₹{_fmt_px(pos.get('mark'))} · "
            f"P&amp;L ₹{_fmt_px(pos.get('pnl'))}"
        )
        lines.append(
            f"Target ₹{_fmt_px(pos.get('target'))} · SL ₹{_fmt_px(pos.get('sl'))} · "
            f"Qty {pos.get('qty') or '—'}"
        )
        lines.append(f"Status → {_esc(pos.get('status') or 'Open')}")
    elif state in ("BUY", "ARMED") and (cand or ticket):
        if cand:
            lines.append(
                f"{_fmt_strike(cand.get('strike'))} {_esc(cand.get('side') or '')}"
            )
        if ticket:
            lines.append(
                f"Entry ₹{_fmt_px(ticket.get('entry'))} · "
                f"Target ₹{_fmt_px(ticket.get('target'))} · "
                f"SL ₹{_fmt_px(ticket.get('sl'))} · "
                f"Qty {ticket.get('qty') or '—'}"
            )
    elif cand:
        lines.append(
            f"Candidate: {_fmt_strike(cand.get('strike'))} {_esc(cand.get('side') or '')}"
        )
        if ck.get("bias"):
            lines.append(f"Bias: {_esc(ck.get('bias'))}")

    # Micro + setup score (thin) — display only; not in dedupe key
    micro_lbl = str(micro.get("label") or micro.get("state") or "").replace("MICRO_", "")
    micro_str = micro.get("strength")
    score = ck.get("setup_score")
    meta_bits = []
    if micro_lbl:
        meta_bits.append(f"Micro {_esc(micro_lbl)}" + (f" {micro_str}" if micro_str is not None else ""))
    if score is not None and score != "":
        meta_bits.append(f"Setup score {_esc(score)}")
    if meta_bits:
        lines.append("")
        lines.append(" · ".join(meta_bits))

    if state in ("WAITING", "ARMED") and ck.get("trigger"):
        lines.append(f"Trigger → {_esc(ck.get('trigger'))}")
    if state == "NO_TRADE" and ck.get("reason"):
        lines.append(f"Reason: {_esc(ck.get('reason'))}")

    return "\n".join(lines)
