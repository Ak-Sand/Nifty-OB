"""Compact live state reader & deterministic ground-truth header builder for ATM Desk."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import httpx

IST = ZoneInfo("Asia/Kolkata")


def compute_blackout_status(
    now_utc: Optional[datetime] = None,
    *,
    us_cash_open_block_utc: Tuple[str, str] = ("13:30", "14:00"),
    funding_block_minutes: int = 30,
) -> Tuple[bool, str]:
    """Deterministically evaluate Delta 8h funding and US cash open blackout windows in UTC."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    utc_dt = now.astimezone(timezone.utc)

    if len(us_cash_open_block_utc) == 2:
        try:
            sh, sm = (int(x) for x in us_cash_open_block_utc[0].split(":"))
            eh, em = (int(x) for x in us_cash_open_block_utc[1].split(":"))
            cur_min = utc_dt.hour * 60 + utc_dt.minute
            if (sh * 60 + sm) <= cur_min < (eh * 60 + em):
                return True, f"us_cash_open_{us_cash_open_block_utc[0]}_{us_cash_open_block_utc[1]}_UTC"
        except (ValueError, AttributeError):
            pass

    if funding_block_minutes > 0:
        half = funding_block_minutes / 2.0
        for fh in (0, 8, 16):
            anchor = utc_dt.replace(hour=fh, minute=0, second=0, microsecond=0)
            diff_min = abs((utc_dt - anchor).total_seconds()) / 60.0
            wrap_diff = abs((utc_dt - (anchor + timedelta(days=1))).total_seconds()) / 60.0
            if min(diff_min, wrap_diff) <= half:
                return True, f"funding_window_{fh:02d}:00_UTC"

    return False, ""


def _summarize_open_spread(spread: Dict[str, Any]) -> Dict[str, Any]:
    """Extract only essential trade fields so chat prompts stay under 400 tokens."""
    legs_compact: List[Dict[str, Any]] = []
    for leg in spread.get("legs") or []:
        legs_compact.append(
            {
                "symbol": leg.get("symbol"),
                "side": leg.get("side"),
                "size": leg.get("size"),
                "strike": leg.get("strike"),
                "mark": leg.get("mark_price") or leg.get("limit_price"),
                "delta": round(float(leg["delta"]), 4) if leg.get("delta") is not None else None,
            }
        )
    return {
        "spread_id": spread.get("spread_id") or spread.get("id"),
        "strategy": spread.get("strategy"),
        "expiry": spread.get("expiry"),
        "dte": spread.get("dte_at_entry") or spread.get("dte"),
        "legs": legs_compact,
        "net_credit": round(float(spread.get("net_credit") if spread.get("net_credit") is not None else (spread.get("entry_credit") or 0.0)), 4),
        "max_loss": round(float(spread.get("max_loss") or 0.0), 4),
        "live_upnl": round(float(spread.get("live_upnl") if spread.get("live_upnl") is not None else (spread.get("pnl") or 0.0)), 4),
        "credit_captured_pct": round(float(spread.get("credit_captured_pct") or 0.0), 4),
        "opened_at": spread.get("opened_at"),
    }


def build_compact_live_state(
    raw_context: Optional[Dict[str, Any]],
    *,
    include_raw: bool = False,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a crisp deterministic LIVE_STATE header (< 400 tokens) from raw desk context."""
    ctx = raw_context or {}
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_ist = now.astimezone(IST)

    open_raw = ctx.get("open_spread")
    existing_summary = ctx.get("open_spread_summary")
    if isinstance(existing_summary, dict) and existing_summary.get("spread_id"):
        open_summary = existing_summary
    elif isinstance(open_raw, dict) and (open_raw.get("id") or open_raw.get("spread_id") or open_raw.get("strategy")):
        open_summary = _summarize_open_spread(open_raw)
    else:
        open_summary = None

    position_status = "OPEN" if open_summary is not None else "FLAT"

    if "in_blackout" in ctx:
        in_blackout = bool(ctx.get("in_blackout"))
        blackout_reason = str(ctx.get("blackout_reason") or "")
    else:
        in_blackout, blackout_reason = compute_blackout_status(now)

    last_struct = ctx.get("last_structure") or {}
    last_strat = ctx.get("last_strategist") or {}
    cfo = ctx.get("cfo") or {}

    guardrails = ctx.get("active_guardrails")
    if not isinstance(guardrails, dict):
        guardrails = {
            "mode": ctx.get("mode", "LIVE"),
            "equity": ctx.get("equity"),
            "paused": bool(ctx.get("paused", False)),
            "kill_switch": bool(ctx.get("kill_switch", False)),
            "next_trigger_ist": ctx.get("next_trigger_ist"),
            "min_win_probability": 0.65,
            "market_condition": last_strat.get("market_condition") or last_struct.get("market_condition"),
            "spot": last_struct.get("spot"),
            "cfo_total_trades": cfo.get("total_trades"),
            "cfo_win_rate": cfo.get("win_rate"),
            "cfo_net_pnl": cfo.get("net_pnl"),
        }

    header: Dict[str, Any] = {
        "now_utc": str(ctx.get("now_utc") or now.isoformat()),
        "now_ist": str(ctx.get("now_ist") or now_ist.isoformat()),
        "position_status": position_status,
        "open_spread_summary": open_summary,
        "in_blackout": in_blackout,
        "blackout_reason": blackout_reason,
        "active_guardrails": guardrails,
    }
    if include_raw and ctx:
        header["raw_payload"] = ctx
    return header


def format_live_state_header(state: Dict[str, Any]) -> str:
    """Serialize compact LIVE_STATE block for prompt injection."""
    return "LIVE_STATE (PRIORITY 1 GROUND TRUTH):\n" + json.dumps(state, default=str, ensure_ascii=False)


async def fetch_atm_desk_state(
    base_url: str = "http://127.0.0.1:8787",
    *,
    include_raw: bool = False,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Fetch live ATM Desk `/api/status` and return compact LIVE_STATE dictionary."""
    url = f"{base_url.rstrip('/')}/api/status"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url)
            if resp.status_code >= 400:
                return build_compact_live_state({"desk_http_error": resp.status_code}, include_raw=include_raw)
            data = resp.json()
            raw_ctx = {
                "mode": "PAPER" if data.get("dry_run") else "LIVE",
                "equity": data.get("equity"),
                "paused": False,
                "kill_switch": False,
                "next_trigger_ist": data.get("next_trigger_ist"),
                "open_spread": data.get("open_spread"),
                "last_structure": (data.get("market_summary") or {}).get("structure"),
                "last_strategist": (data.get("market_summary") or {}).get("strategist"),
                "cfo": data.get("cfo"),
            }
            return build_compact_live_state(raw_ctx, include_raw=include_raw)
    except (httpx.HTTPError, ValueError, OSError) as exc:
        state = build_compact_live_state(None, include_raw=include_raw)
        state["desk_unreachable"] = str(exc)
        return state
