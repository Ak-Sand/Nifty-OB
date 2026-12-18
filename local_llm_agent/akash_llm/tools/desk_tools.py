"""Compact live state reader & deterministic ground-truth header builder for ATM Desk."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import httpx

IST = ZoneInfo("Asia/Kolkata")
WORKSPACE_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ATM_ROOT = WORKSPACE_ROOT / "crypto_automation"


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
            "symbols": ctx.get("symbols") or {"BTC": "live_enabled", "ETH": "scan_only"},
        }

    header: Dict[str, Any] = {
        "now_utc": str(ctx.get("now_utc") or now.isoformat()),
        "now_ist": str(ctx.get("now_ist") or now_ist.isoformat()),
        "position_status": position_status,
        "open_spread_summary": open_summary,
        "in_blackout": in_blackout,
        "blackout_reason": blackout_reason,
        "active_guardrails": guardrails,
        "ui_kpi_note": (
            f"When FLAT, Live Desk headline shows realized cfo_net_pnl (${cfo.get('net_pnl', 0)}) across "
            f"{cfo.get('total_trades', 0)} closed trade(s), while live Delta exchange uPnL is $0.00. "
            f"Monitoring runs via {ctx.get('mode', 'LIVE')} Delta REST ({ctx.get('delta_rest_base', 'api.india.delta.exchange')}) every 5-10s."
        ),
    }
    recon = ctx.get("exchange_reconciliation") or ctx.get("exchange_sync")
    if isinstance(recon, dict):
        header["exchange_reconciliation"] = {
            "checked": bool(recon.get("checked")),
            "in_sync": recon.get("in_sync", True),
            "exchange_upnl": recon.get("exchange_upnl"),
            "db_pnl": recon.get("db_pnl"),
            "missing_legs": recon.get("missing_legs") or [],
            "resting_open_orders": recon.get("resting_open_orders") or [],
            "held_positions": recon.get("held_positions") or [],
            "mismatch_summary": recon.get("mismatch_summary") or "",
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
                "exchange_reconciliation": data.get("exchange_sync"),
                "last_structure": (data.get("market_summary") or {}).get("structure"),
                "last_strategist": (data.get("market_summary") or {}).get("strategist"),
                "cfo": data.get("cfo"),
            }
            return build_compact_live_state(raw_ctx, include_raw=include_raw)
    except (httpx.HTTPError, ValueError, OSError) as exc:
        state = build_compact_live_state(None, include_raw=include_raw)
        state["desk_unreachable"] = str(exc)
        return state


def _load_env_vars(env_path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not env_path.exists():
        return out
    for ln in env_path.read_text(encoding="utf-8").splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


async def verify_live_exchange_positions(atm_root: Optional[Path] = None) -> Dict[str, Any]:
    """Directly query Delta Exchange live positions, open orders, and wallet balances (strictly read-only)."""
    root = atm_root or DEFAULT_ATM_ROOT
    env = _load_env_vars(root / ".env")
    api_key = env.get("DELTA_API_KEY", "")
    api_secret = env.get("DELTA_API_SECRET", "")
    delta_env = env.get("DELTA_ENV", "india").lower()
    dry_run = env.get("DRY_RUN", "false").lower() in ("true", "1", "yes")
    if dry_run:
        return {"ok": True, "dry_run": True, "positions": [], "open_orders": [], "note": "DRY_RUN mode active"}
    if not api_key or not api_secret:
        return {"ok": False, "error": "DELTA_API_KEY / DELTA_API_SECRET not configured in .env"}

    base = "https://cdn-ind.testnet.deltaex.org" if delta_env == "testnet" else "https://api.india.delta.exchange"

    async def _signed_get(client: httpx.AsyncClient, path: str, query: str = "") -> Any:
        ts = str(int(time.time()))
        prehash = f"GET{ts}{path}{query}"
        sig = hmac.new(api_secret.encode(), prehash.encode(), hashlib.sha256).hexdigest()
        headers = {
            "api-key": api_key,
            "timestamp": ts,
            "signature": sig,
            "User-Agent": "akash-os/1.0",
            "Accept": "application/json",
        }
        r = await client.get(f"{base}{path}{query}", headers=headers)
        r.raise_for_status()
        data = r.json()
        return data.get("result", data) if isinstance(data, dict) else data

    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            pos_raw = await _signed_get(client, "/v2/positions/margined")
            ord_raw = await _signed_get(client, "/v2/orders", "?states=open,pending")
            bal_raw = await _signed_get(client, "/v2/wallet/balances")
    except Exception as exc:
        return {"ok": False, "error": f"Delta Exchange API error: {exc}"}

    positions = [
        {
            "symbol": p.get("product_symbol"),
            "size": int(float(p.get("size") or 0)),
            "entry_price": p.get("entry_price"),
            "mark_price": p.get("mark_price"),
            "unrealized_pnl": round(float(p.get("unrealized_pnl") or 0.0), 4),
        }
        for p in (pos_raw or [])
        if abs(int(float(p.get("size") or 0))) > 0
    ]
    open_orders = [
        {
            "order_id": o.get("id"),
            "symbol": o.get("product_symbol"),
            "side": o.get("side"),
            "limit_price": o.get("limit_price"),
            "unfilled_size": int(float(o.get("unfilled_size") or o.get("size") or 0)),
            "state": o.get("state"),
        }
        for o in (ord_raw or [])
    ]
    usd_wallet = next(
        (
            {
                "balance": b.get("balance"),
                "available": b.get("available_balance"),
                "blocked_margin": b.get("blocked_margin"),
            }
            for b in (bal_raw or [])
            if b.get("asset_symbol") == "USD"
        ),
        {},
    )
    total_upnl = round(sum(p["unrealized_pnl"] for p in positions), 4)
    return {
        "ok": True,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "total_exchange_upnl": total_upnl,
        "held_count": len(positions),
        "positions": positions,
        "open_orders": open_orders,
        "wallet_usd": usd_wallet,
    }


def tail_service_logs(
    *,
    log_name: str = "factory",
    lines: int = 40,
    grep_filter: str = "",
    atm_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Safely tail recent lines from Project ATM runtime logs or LLM trace."""
    root = atm_root or DEFAULT_ATM_ROOT
    target_map = {
        "factory": root / "logs" / "factory.log",
        "dashboard": root / "logs" / "dashboard.log",
        "llm_trace": Path(__file__).resolve().parents[2] / "logs" / "llm_trace.jsonl",
    }
    path = target_map.get(log_name.strip().lower(), target_map["factory"])
    if not path.exists():
        return {"ok": False, "error": f"Log file missing: {path.name}"}
    all_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if grep_filter.strip():
        needle = grep_filter.strip().lower()
        all_lines = [ln for ln in all_lines if needle in ln.lower()]
    tail = all_lines[-max(1, min(lines, 100)) :]
    return {"ok": True, "log": path.name, "line_count": len(tail), "lines": tail}


def query_trade_db(
    *,
    section: str = "summary",
    limit: int = 10,
    atm_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read-only inspection of atm.db (open spread, closed trades, recent cycles, reconciliation)."""
    root = atm_root or DEFAULT_ATM_ROOT
    db_path = root / "data" / "atm.db"
    if not db_path.exists():
        return {"ok": False, "error": "atm.db not found"}
    sec = section.strip().lower()
    cap = max(1, min(limit, 25))
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
    try:
        out: Dict[str, Any] = {"ok": True, "section": sec}
        if sec in ("summary", "open", "open_spread"):
            row = con.execute("SELECT id, payload, updated_at FROM active_spreads WHERE status='open' ORDER BY updated_at DESC LIMIT 1").fetchone()
            if row:
                pl = json.loads(row[1])
                pl.pop("rationale", None)
                out["open_spread"] = pl
            else:
                out["open_spread"] = None
            sync_row = con.execute("SELECT value FROM kv_state WHERE key='exchange_sync_status'").fetchone()
            if sync_row:
                out["exchange_sync"] = json.loads(sync_row[0])
        if sec in ("summary", "closed", "closed_trades"):
            rows = con.execute("SELECT id, payload, closed_at FROM closed_trades ORDER BY closed_at DESC LIMIT ?", (cap,)).fetchall()
            out["closed_trades"] = [
                {
                    "id": r[0],
                    "strategy": json.loads(r[1]).get("strategy"),
                    "pnl": json.loads(r[1]).get("pnl"),
                    "exit_reason": json.loads(r[1]).get("exit_reason"),
                    "closed_at": r[2],
                }
                for r in rows
            ]
        if sec in ("summary", "cycles", "decisions"):
            rows = con.execute(
                "SELECT cycle_id, payload, created_at FROM agent_decisions WHERE agent='desk_outcome' ORDER BY id DESC LIMIT ?",
                (cap,),
            ).fetchall()
            out["recent_cycles"] = [{"cycle_id": r[0], "outcome": json.loads(r[1]), "at": r[2]} for r in rows]
        return out
    finally:
        con.close()


def propose_order_action(
    *,
    action: str,
    reason: str,
    order_id: str = "",
    symbol: str = "",
    atm_root: Optional[Path] = None,
    ttl_seconds: int = 300,
) -> Dict[str, Any]:
    """Persist a 5-minute TTL confirmation-gated action into pending_actions without mutating capital."""
    import uuid as _uuid

    alias_map = {
        "cancel_order": "CANCEL_ORDER",
        "close_orphan_leg": "CLOSE_ORPHAN",
        "close_orphan": "CLOSE_ORPHAN",
        "flatten_spread": "FLATTEN_SPREAD",
        "flatten": "FLATTEN_SPREAD",
        "book_profit": "BOOK_PROFIT",
        "book_profit_now": "BOOK_PROFIT",
        "scan_now": "SCAN_NOW",
        "pause": "PAUSE",
        "resume": "RESUME",
    }
    raw_act = action.strip().lower()
    if raw_act not in alias_map:
        return {"ok": False, "error": f"Unsupported action '{raw_act}'. Allowed: {tuple(alias_map.keys())}"}

    action_type = alias_map[raw_act]
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(seconds=max(60, ttl_seconds))).isoformat()
    action_id = f"act-{_uuid.uuid4().hex[:8]}"
    payload = {
        "action_id": action_id,
        "action_type": action_type,
        "proposed_action": raw_act,
        "order_id": order_id,
        "symbol": symbol,
        "reason": reason,
    }

    root = atm_root or DEFAULT_ATM_ROOT
    db_path = root / "data" / "atm.db"
    persisted = False
    if db_path.exists():
        con = sqlite3.connect(str(db_path), timeout=3.0)
        try:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_actions (
                  action_id TEXT PRIMARY KEY,
                  action_type TEXT NOT NULL,
                  payload_json TEXT NOT NULL,
                  status TEXT NOT NULL DEFAULT 'PENDING',
                  decision_note TEXT DEFAULT '',
                  created_at TEXT NOT NULL,
                  expires_at TEXT NOT NULL,
                  resolved_at TEXT DEFAULT ''
                )
                """
            )
            con.execute(
                "INSERT OR REPLACE INTO pending_actions "
                "(action_id, action_type, payload_json, status, decision_note, created_at, expires_at, resolved_at) "
                "VALUES (?, ?, ?, 'PENDING', '', ?, ?, '')",
                (action_id, action_type, json.dumps(payload, default=str), now.isoformat(), expires_at),
            )
            con.commit()
            persisted = True
        except sqlite3.Error:
            persisted = False
        finally:
            con.close()

    return {
        "ok": True,
        "requires_confirmation": True,
        "action_id": action_id,
        "action_type": action_type,
        "proposed_action": raw_act,
        "order_id": order_id,
        "symbol": symbol,
        "reason": reason,
        "expires_at": expires_at,
        "persisted": persisted,
        "note": "Explicit Akash confirmation required before touching any live Delta Exchange order or position.",
    }
