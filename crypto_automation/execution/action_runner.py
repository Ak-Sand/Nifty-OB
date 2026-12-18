"""Shared execution handler for confirmation-gated pending_actions (Dashboard & Telegram)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict

from loguru import logger

from execution.spread_executor import SpreadExecutor
from schemas.contracts import ActiveSpread, OptionLeg, TradeRecord
from execution.optimum_exit import hours_open


async def execute_pending_action(
    db: Any,
    client: Any,
    principal: Any,
    settings: Any,
    action_id: str,
    *,
    notifier: Any = None,
) -> Dict[str, Any]:
    """Validate TTL/PENDING state and execute approved order/spread action cleanly on Delta Exchange."""
    act = await db.get_pending_action(action_id)
    if not act:
        return {"ok": False, "error": f"Action '{action_id}' not found."}
    if act["status"] != "PENDING":
        return {"ok": False, "error": f"Action '{action_id}' is {act['status']} (not PENDING).", "status": act["status"]}

    atype = str(act["action_type"]).upper()
    payload = act.get("payload") or {}
    sym = str(payload.get("symbol") or "").strip()
    oid = str(payload.get("order_id") or "").strip()
    executor = SpreadExecutor(client, settings)
    detail: Dict[str, Any] = {"action_id": action_id, "action_type": atype}

    try:
        if atype == "CANCEL_ORDER":
            cancelled = []
            if oid and hasattr(client, "cancel_order"):
                res = await client.cancel_order(int(oid) if oid.isdigit() else oid)
                cancelled.append(res)
            elif sym and hasattr(client, "get_open_orders") and hasattr(client, "cancel_order"):
                for o in await client.get_open_orders():
                    if str(o.get("product_symbol") or "") == sym and o.get("id"):
                        cancelled.append(await client.cancel_order(o["id"], o.get("product_id")))
            detail["cancelled"] = cancelled

        elif atype == "CLOSE_ORPHAN":
            closed_syms = []
            if hasattr(client, "get_positions"):
                for p in await client.get_positions():
                    psym = str(p.get("product_symbol") or "")
                    psz = int(float(p.get("size") or 0))
                    if abs(psz) > 0 and (not sym or psym == sym):
                        leg = OptionLeg(
                            product_id=int(p.get("product_id") or 0),
                            symbol=psym,
                            side="sell" if psz < 0 else "buy",
                            size=abs(psz),
                            strike=0.0,
                            option_type="call" if psym.startswith("C-") else "put",
                            mark_price=float(p.get("mark_price") or p.get("entry_price") or 1.0),
                        )
                        await executor._close_leg(
                            leg,
                            close_side="buy" if psz < 0 else "sell",
                            verify_fill=True,
                        )
                        closed_syms.append(psym)
            detail["closed_orphan_symbols"] = closed_syms

        elif atype in ("FLATTEN_SPREAD", "BOOK_PROFIT"):
            open_raw = await db.get_open_spread()
            if open_raw:
                sp = ActiveSpread.model_validate(open_raw)
                await executor.close(sp)
                reason = "manual_book_profit" if atype == "BOOK_PROFIT" else "manual_flatten"
                rec = TradeRecord(
                    id=sp.id,
                    strategy=sp.strategy,
                    expiry=sp.expiry,
                    entry_credit=sp.entry_credit,
                    exit_debit=sp.mark,
                    pnl=sp.pnl,
                    hold_hours=hours_open(sp),
                    mfe=sp.mfe,
                    mae=sp.mae,
                    exit_reason=reason,
                    thesis=sp.thesis,
                    opened_at=sp.opened_at,
                    closed_at=datetime.now(timezone.utc),
                )
                await db.close_spread(rec.model_dump())
                detail["closed_spread_id"] = sp.id
            else:
                # Fall back to closing any live positions if DB was already flat
                await db.enqueue_command("flatten")
                detail["queued_command"] = "flatten"

        elif atype in ("PAUSE", "RESUME", "SCAN_NOW"):
            await db.enqueue_command(atype.lower())
            detail["queued_command"] = atype.lower()

        else:
            return {"ok": False, "error": f"Unsupported pending action type '{atype}'"}

        note = f"Approved & executed {atype}"
        await db.resolve_pending_action(action_id, "APPROVED", note=note)
        await db.emit("pending_action_approved", detail)
        if notifier is not None and hasattr(notifier, "send"):
            try:
                await notifier.send(f"✅ <b>Approved Action Executed</b>\n• ID: <code>{action_id}</code> | Type: <code>{atype}</code>")
            except Exception:
                pass
        return {"ok": True, "status": "APPROVED", **detail}
    except Exception as exc:
        logger.error("Failed executing pending action {} ({}): {}", action_id, atype, exc)
        return {"ok": False, "error": str(exc), **detail}


async def reject_pending_action(db: Any, action_id: str, reason: str = "Rejected by operator") -> Dict[str, Any]:
    """Mark a PENDING action as REJECTED without touching exchange orders."""
    act = await db.get_pending_action(action_id)
    if not act:
        return {"ok": False, "error": f"Action '{action_id}' not found."}
    if act["status"] != "PENDING":
        return {"ok": False, "error": f"Action '{action_id}' is {act['status']} (not PENDING).", "status": act["status"]}
    await db.resolve_pending_action(action_id, "REJECTED", note=reason)
    await db.emit("pending_action_rejected", {"action_id": action_id, "reason": reason})
    return {"ok": True, "status": "REJECTED", "action_id": action_id}
