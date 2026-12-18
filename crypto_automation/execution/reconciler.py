"""Exchange-first Delta Exchange reconciliation, ghost-spread auto-purge & untracked exposure guard."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from loguru import logger

from config.settings import Settings
from schemas.contracts import ActiveSpread, StrategyName, TradeRecord

GHOST_PURGE_AGE_SECONDS = 60.0


def _ensure_utc(dt_val: Any) -> datetime:
    if isinstance(dt_val, datetime):
        return dt_val if dt_val.tzinfo else dt_val.replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(str(dt_val).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def reconcile_spread_with_exchange(
    spread: ActiveSpread | Dict[str, Any],
    client: Any,
    settings: Settings,
) -> Dict[str, Any]:
    """Compare stored spread legs against live Delta Exchange positions and open orders."""
    sp = ActiveSpread.model_validate(spread) if isinstance(spread, dict) else spread

    if settings.dry_run or not hasattr(client, "get_positions"):
        return {
            "checked": False,
            "in_sync": True,
            "reason": "dry_run_or_mock",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "spread_id": sp.id,
            "db_pnl": round(float(sp.pnl), 4),
            "exchange_upnl": round(float(sp.pnl), 4),
            "held_leg_count": len(sp.legs),
            "expected_leg_count": len(sp.legs),
            "missing_legs": [],
            "resting_open_orders": [],
            "held_positions": [],
            "orphan_positions": [],
            "mismatch_summary": "",
        }

    try:
        raw_positions = await client.get_positions()
        raw_orders = await client.get_open_orders() if hasattr(client, "get_open_orders") else []
    except Exception as exc:
        logger.warning("Exchange reconciliation failed for {}: {!r}", sp.id, exc)
        return {
            "checked": False,
            "in_sync": True,
            "error": repr(exc),
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "spread_id": sp.id,
            "db_pnl": round(float(sp.pnl), 4),
            "exchange_upnl": None,
            "missing_legs": [],
            "resting_open_orders": [],
            "held_positions": [],
            "orphan_positions": [],
            "mismatch_summary": f"Exchange check error: {exc}",
        }

    pos_by_sym: Dict[str, dict] = {}
    for p in raw_positions or []:
        sym = str(p.get("product_symbol") or "")
        if sym and abs(int(float(p.get("size") or 0))) > 0:
            pos_by_sym[sym] = p

    expected_syms = {leg.symbol for leg in sp.legs}
    missing_legs: List[Dict[str, Any]] = []
    held_positions: List[Dict[str, Any]] = []
    exchange_upnl = 0.0

    for leg in sp.legs:
        expected_signed = -abs(int(leg.size)) if leg.side == "sell" else abs(int(leg.size))
        live_pos = pos_by_sym.get(leg.symbol)
        actual_signed = int(float(live_pos.get("size") or 0)) if live_pos else 0
        leg_upnl = float(live_pos.get("unrealized_pnl") or 0.0) if live_pos else 0.0
        if live_pos:
            exchange_upnl += leg_upnl
            held_positions.append(
                {
                    "symbol": leg.symbol,
                    "size": actual_signed,
                    "entry_price": float(live_pos.get("entry_price") or 0.0),
                    "mark_price": float(live_pos.get("mark_price") or 0.0),
                    "unrealized_pnl": round(leg_upnl, 4),
                }
            )
        if actual_signed != expected_signed:
            missing_legs.append(
                {
                    "symbol": leg.symbol,
                    "side": leg.side,
                    "expected_size": expected_signed,
                    "actual_size": actual_signed,
                }
            )

    orphan_positions: List[Dict[str, Any]] = []
    for sym, p in pos_by_sym.items():
        if sym not in expected_syms:
            u = float(p.get("unrealized_pnl") or 0.0)
            orphan_positions.append(
                {
                    "symbol": sym,
                    "size": int(float(p.get("size") or 0)),
                    "unrealized_pnl": round(u, 4),
                }
            )

    resting_open_orders: List[Dict[str, Any]] = []
    for o in raw_orders or []:
        osym = str(o.get("product_symbol") or "")
        unfilled = int(float(o.get("unfilled_size") or o.get("size") or 0))
        if unfilled > 0 and (osym in expected_syms or osym.startswith(("C-BTC-", "P-BTC-", "C-ETH-", "P-ETH-"))):
            resting_open_orders.append(
                {
                    "order_id": o.get("id"),
                    "symbol": osym,
                    "side": o.get("side"),
                    "limit_price": o.get("limit_price"),
                    "unfilled_size": unfilled,
                    "state": o.get("state"),
                }
            )

    in_sync = (not missing_legs) and (not resting_open_orders) and (not orphan_positions)
    summary_parts: List[str] = []
    if missing_legs:
        miss_txt = ", ".join(f"{m['symbol']} (exp {m['expected_size']}, actual {m['actual_size']})" for m in missing_legs)
        summary_parts.append(f"Missing/unfilled leg(s): {miss_txt}")
    if resting_open_orders:
        ord_txt = ", ".join(
            f"order {r['order_id']} {r['side']} {r['symbol']} unfilled={r['unfilled_size']} @ {r['limit_price']}"
            for r in resting_open_orders
        )
        summary_parts.append(f"Open unfilled order(s): {ord_txt}")
    if orphan_positions:
        orp_txt = ", ".join(f"{o['symbol']} size={o['size']}" for o in orphan_positions)
        summary_parts.append(f"Untracked live position(s): {orp_txt}")
    if not in_sync:
        summary_parts.append(f"Real Delta uPnL: ${exchange_upnl:+.4f} vs DB est ${float(sp.pnl):+.4f}")

    return {
        "checked": True,
        "in_sync": in_sync,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "spread_id": sp.id,
        "db_pnl": round(float(sp.pnl), 4),
        "exchange_upnl": round(exchange_upnl, 4),
        "held_leg_count": len(held_positions),
        "expected_leg_count": len(sp.legs),
        "missing_legs": missing_legs,
        "resting_open_orders": resting_open_orders,
        "held_positions": held_positions,
        "orphan_positions": orphan_positions,
        "mismatch_summary": " | ".join(summary_parts),
    }


async def fetch_live_usd_wallet_balance(client: Any, settings: Settings) -> Optional[float]:
    """Fetch exact live USD wallet balance from Delta Exchange when running live."""
    if client is None or settings is None or settings.dry_run or not hasattr(client, "get_wallet_balances"):
        return None
    try:
        balances = await client.get_wallet_balances()
        for b in balances or []:
            if str(b.get("asset_symbol") or "").upper() == "USD":
                raw_bal = b.get("balance")
                if raw_bal is not None:
                    return round(float(raw_bal), 6)
    except Exception as exc:
        logger.warning("Live wallet balance fetch failed: {!r}", exc)
    return None


async def sync_wallet_equity(
    db: Any,
    client: Any,
    settings: Settings,
    *,
    principal: Any = None,
    note: str = "reconciled_wallet_balance",
) -> Optional[Dict[str, Any]]:
    """Synchronize atm.db equity_curve & Principal equity with true Delta Exchange USD balance when FLAT."""
    live_bal = await fetch_live_usd_wallet_balance(client, settings)
    if live_bal is None:
        return None
    open_sp = await db.get_open_spread()
    if open_sp is not None:
        return None  # Only settle realized equity while FLAT so blocked margin/uPnL isn't double-counted

    db_eq = float(await db.latest_equity(settings.starting_capital))
    delta = round(live_bal - db_eq, 4)
    if abs(delta) < 0.005:
        return {"synced": True, "changed": False, "live_wallet_usd": live_bal, "db_equity": db_eq}

    snap = await db.load_principal_snapshot(settings.starting_capital) if hasattr(db, "load_principal_snapshot") else {}
    peak = max(float(snap.get("peak_equity") or settings.starting_capital), live_bal)
    dd = round(max(0.0, (peak - live_bal) / peak), 6) if peak > 0 else 0.0
    await db.record_equity(live_bal, dd, note=note)

    # Backfill realized PnL on most recent reconciled trade if it was recorded as 0.0 before wallet check
    try:
        cur = await db.db.execute("SELECT id, payload, closed_at FROM closed_trades ORDER BY closed_at DESC LIMIT 1")
        row = await cur.fetchone()
        if row:
            tr = json.loads(row[1])
            if abs(float(tr.get("pnl") or 0.0)) < 1e-6 and str(tr.get("exit_reason") or "") == "reconciled_no_exchange_position":
                tr["pnl"] = delta
                ec = float(tr.get("entry_credit") or 0.0)
                tr["exit_debit"] = round(max(0.0, ec - delta), 4)
                meta = dict(tr.get("meta") or {})
                meta["wallet_reconciled_delta"] = delta
                meta["live_wallet_after"] = live_bal
                tr["meta"] = meta
                await db.close_spread(tr)
    except Exception as exc:
        logger.warning("Failed backfilling reconciled closed trade PnL: {}", exc)

    if principal is not None and hasattr(principal, "state"):
        principal.state.equity = live_bal
        principal.state.peak_equity = max(principal.state.peak_equity, live_bal)
        principal.state.day_pnl = round(principal.state.day_pnl + delta, 4)
    await db.emit("wallet_equity_synced", {"previous_equity": db_eq, "live_wallet_usd": live_bal, "delta": delta, "note": note})
    logger.warning("Synced equity to Delta wallet: ${:.4f} -> ${:.4f} (delta={:+.4f})", db_eq, live_bal, delta)
    return {"synced": True, "changed": True, "live_wallet_usd": live_bal, "previous_equity": db_eq, "delta": delta}


async def auto_purge_ghost_spread(
    spread: ActiveSpread | Dict[str, Any],
    recon: Dict[str, Any],
    db: Any,
    *,
    now_utc: Optional[datetime] = None,
    age_seconds: float = GHOST_PURGE_AGE_SECONDS,
    notifier: Any = None,
    force: bool = False,
    client: Any = None,
    settings: Optional[Settings] = None,
    principal: Any = None,
) -> Optional[Dict[str, Any]]:
    """Auto-close stale ghost spreads in atm.db and settle realized PnL from Delta USD wallet."""
    sp = ActiveSpread.model_validate(spread) if isinstance(spread, dict) else spread
    if not recon or not recon.get("checked") or recon.get("in_sync"):
        return None
    if (recon.get("held_leg_count") or 0) > 0 or (recon.get("resting_open_orders") or []) or (recon.get("orphan_positions") or []):
        return None

    now = now_utc or datetime.now(timezone.utc)
    age = max(0.0, (now - _ensure_utc(sp.opened_at)).total_seconds())
    if not force and age < age_seconds:
        return None

    fallback_cap = settings.starting_capital if settings is not None else 0.0
    prev_equity = float(await db.latest_equity(fallback_cap))
    live_bal = await fetch_live_usd_wallet_balance(client, settings) if (client is not None and settings is not None) else None
    realized_pnl = round(live_bal - prev_equity, 4) if (live_bal is not None and prev_equity > 0) else 0.0
    exit_debit = round(max(0.0, sp.entry_credit - realized_pnl), 4) if realized_pnl != 0.0 else 0.0

    record = TradeRecord(
        id=sp.id,
        strategy=sp.strategy,
        expiry=sp.expiry,
        entry_credit=sp.entry_credit,
        exit_debit=exit_debit,
        pnl=realized_pnl,
        hold_hours=round(age / 3600.0, 4),
        mfe=sp.mfe,
        mae=sp.mae,
        exit_reason="reconciled_no_exchange_position",
        thesis=sp.thesis,
        opened_at=_ensure_utc(sp.opened_at),
        closed_at=now,
        meta={"purged_age_seconds": round(age, 1), "forced_sync": force, "live_wallet_usd": live_bal},
    )
    await db.close_spread(record.model_dump())

    if live_bal is not None:
        snap = await db.load_principal_snapshot(fallback_cap) if hasattr(db, "load_principal_snapshot") else {}
        peak = max(float(snap.get("peak_equity") or fallback_cap), live_bal)
        dd = round(max(0.0, (peak - live_bal) / peak), 6) if peak > 0 else 0.0
        await db.record_equity(live_bal, dd, note="reconciled_no_exchange_position")
        if principal is not None and hasattr(principal, "state"):
            principal.state.equity = live_bal
            principal.state.peak_equity = max(principal.state.peak_equity, live_bal)

    clean_sync = {
        "checked": True,
        "in_sync": True,
        "checked_at": now.isoformat(),
        "spread_id": None,
        "db_pnl": realized_pnl,
        "exchange_upnl": 0.0,
        "live_wallet_usd": live_bal,
        "held_leg_count": 0,
        "expected_leg_count": 0,
        "missing_legs": [],
        "resting_open_orders": [],
        "held_positions": [],
        "orphan_positions": [],
        "mismatch_summary": "",
        "purged_spread_id": sp.id,
    }
    await db.set_kv("exchange_sync_status", json.dumps(clean_sync, default=str))
    await db.emit("ghost_spread_purged", {"spread_id": sp.id, "age_seconds": round(age, 1), "realized_pnl": realized_pnl, "live_wallet_usd": live_bal})
    logger.warning("Auto-purged ghost spread {} (age={:.1f}s, realized_pnl=${:+.4f})", sp.id, age, realized_pnl)

    if notifier is not None and hasattr(notifier, "send"):
        try:
            await notifier.send(
                f"🧹 <b>Ghost Spread Auto-Purged</b>\n"
                f"• Closed stale DB record <code>{sp.id}</code> (PnL: <code>${realized_pnl:+.4f}</code>)\n"
                f"• Delta Exchange confirmed 0 open positions -> Desk is now <b>FLAT</b>."
            )
        except Exception:
            pass
    return clean_sync


async def check_untracked_exchange_positions(
    db: Any,
    client: Any,
    settings: Settings,
    *,
    principal: Any = None,
    notifier: Any = None,
) -> Dict[str, Any]:
    """Detect untracked live Delta Exchange positions while atm.db thinks FLAT and block new entries."""
    now = datetime.now(timezone.utc)
    if settings.dry_run or not hasattr(client, "get_positions"):
        sync = {
            "checked": False,
            "in_sync": True,
            "checked_at": now.isoformat(),
            "held_positions": [],
            "orphan_positions": [],
            "resting_open_orders": [],
            "exchange_upnl": 0.0,
            "mismatch_summary": "",
        }
        return sync

    try:
        raw_pos = await client.get_positions()
        raw_orders = await client.get_open_orders() if hasattr(client, "get_open_orders") else []
    except Exception as exc:
        logger.warning("Untracked exchange position check failed: {}", exc)
        return {"checked": False, "in_sync": True, "error": str(exc)}

    live_legs: List[Dict[str, Any]] = []
    upnl = 0.0
    for p in raw_pos or []:
        sz = int(float(p.get("size") or 0))
        if abs(sz) > 0:
            u = float(p.get("unrealized_pnl") or 0.0)
            upnl += u
            live_legs.append(
                {
                    "symbol": str(p.get("product_symbol") or ""),
                    "size": sz,
                    "entry_price": float(p.get("entry_price") or 0.0),
                    "mark_price": float(p.get("mark_price") or 0.0),
                    "unrealized_pnl": round(u, 4),
                }
            )
    open_ords = [
        {
            "order_id": o.get("id"),
            "symbol": str(o.get("product_symbol") or ""),
            "side": o.get("side"),
            "limit_price": o.get("limit_price"),
            "unfilled_size": int(float(o.get("unfilled_size") or o.get("size") or 0)),
        }
        for o in (raw_orders or [])
        if int(float(o.get("unfilled_size") or o.get("size") or 0)) > 0
    ]

    untracked = bool(live_legs or open_ords)
    if principal is not None and hasattr(principal, "state"):
        principal.state.untracked_exchange_position = bool(live_legs)

    summary = ""
    if untracked:
        parts = []
        if live_legs:
            parts.append("Live untracked legs: " + ", ".join(f"{l['symbol']}({l['size']})" for l in live_legs))
        if open_ords:
            parts.append("Open orders: " + ", ".join(f"{o['order_id']}:{o['symbol']}" for o in open_ords))
        summary = f"CRITICAL: UNTRACKED EXCHANGE POSITION | {' | '.join(parts)} | uPnL=${upnl:+.4f}"

    sync = {
        "checked": True,
        "in_sync": not untracked,
        "checked_at": now.isoformat(),
        "spread_id": None,
        "db_pnl": 0.0,
        "exchange_upnl": round(upnl, 4),
        "held_leg_count": len(live_legs),
        "expected_leg_count": 0,
        "missing_legs": [],
        "resting_open_orders": open_ords,
        "held_positions": live_legs,
        "orphan_positions": live_legs,
        "mismatch_summary": summary,
    }
    await db.set_kv("exchange_sync_status", json.dumps(sync, default=str))
    if untracked:
        await db.emit("untracked_exchange_position", sync)
        if notifier is not None and hasattr(notifier, "send"):
            try:
                await notifier.send(f"🚨 <b>CRITICAL: UNTRACKED EXCHANGE POSITION</b>\n<code>{summary}</code>")
            except Exception:
                pass
    return sync
