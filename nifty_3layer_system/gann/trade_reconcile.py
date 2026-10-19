"""Reconcile Dhan trade book into local trade_fills / trade_rounds."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from loguru import logger

from gann import trade_analytics as ta


def ingest_dhan_trades(
    trades: List[Dict[str, Any]],
    *,
    db_path: Optional[str] = None,
    source: str = "dhan_tradebook",
) -> Dict[str, int]:
    """Normalize + upsert Dhan trade-book rows, then rebuild rounds."""
    ta.init_trade_ledger(db_path)
    inserted = 0
    upserted = 0
    with ta._connect(db_path) as conn:
        for raw in trades or []:
            if not isinstance(raw, dict):
                continue
            fill = ta.normalize_dhan_trade(raw)
            if fill.get("side") not in ("BUY", "SELL") or int(fill.get("qty") or 0) <= 0:
                continue
            was_new = ta.upsert_fill(conn, fill, source=source)
            upserted += 1
            if was_new:
                inserted += 1
        conn.commit()
    rebuilt = ta.rebuild_rounds_from_fills(db_path, replace=True)
    return {
        "trades_seen": len(trades or []),
        "fills_upserted": upserted,
        "fills_inserted": inserted,
        **rebuilt,
    }


def reconcile_from_client(
    order_client: Any,
    *,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Pull Dhan trade book and reconcile into local ledger."""
    if order_client is None:
        return {"success": False, "error": "no_order_client"}
    try:
        resp = order_client.get_trades()
    except Exception as e:
        logger.warning(f"trade reconcile get_trades failed: {e}")
        return {"success": False, "error": str(e)}
    if not resp.get("success"):
        return {
            "success": False,
            "error": resp.get("error") or "Dhan get_trades failed",
            "trades": [],
        }
    trades = resp.get("trades") or []
    stats = ingest_dhan_trades(trades, db_path=db_path)
    logger.info(
        f"Trade reconcile: seen={stats.get('trades_seen')} "
        f"fills_new={stats.get('fills_inserted')} rounds={stats.get('rounds_upserted')}"
    )
    return {"success": True, **stats}
