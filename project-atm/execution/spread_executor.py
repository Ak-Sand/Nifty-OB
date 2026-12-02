"""Wing-first credit spread executor (paper or live)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from loguru import logger

from broker.delta_client import DeltaClient
from config.settings import Settings
from schemas.contracts import ActiveSpread, OptionLeg, TradePlan


class SpreadExecutor:
    def __init__(self, client: DeltaClient, settings: Settings):
        self.client = client
        self.settings = settings

    async def deploy(self, plan: TradePlan) -> ActiveSpread:
        """Buy wing first, then sell short. Abort / flatten on partial failure."""
        if len(plan.legs) < 2:
            raise RuntimeError("TradePlan needs at least wing + short")

        # Preserve wing-first order: buys before sells of same type
        ordered = sorted(plan.legs, key=lambda l: 0 if l.side == "buy" else 1)
        filled: list[OptionLeg] = []

        for leg in ordered:
            payload = {
                "product_id": leg.product_id or None,
                "product_symbol": leg.symbol,
                "size": leg.size,
                "side": leg.side,
                "order_type": "limit_order",
                "limit_price": str(round(leg.limit_price or leg.mark_price or 0, 2)),
                "time_in_force": "gtc",
                "client_order_id": f"atm{uuid.uuid4().hex[:12]}",
            }
            # product_id 0 is invalid — prefer symbol
            if not leg.product_id:
                payload.pop("product_id", None)
            try:
                resp = await self.client.place_order(payload)
                if isinstance(resp, dict) and str(resp.get("state") or "").lower() in ("cancelled", "rejected"):
                    raise RuntimeError(f"Order {resp.get('state')}: {resp}")
                logger.info("Leg filled {} {} -> {}", leg.side, leg.symbol, resp.get("id") or resp)
                filled.append(leg)
            except Exception as exc:
                logger.error("Leg failed {} {}: {}", leg.side, leg.symbol, exc)
                if filled and filled[-1].side == "buy":
                    await self._flatten_leg(filled[-1])
                raise RuntimeError(f"Spread deploy aborted: {exc}") from exc

        spread = ActiveSpread(
            id=f"spr-{uuid.uuid4().hex[:10]}",
            strategy=plan.strategy,
            expiry=plan.expiry,
            dte_at_entry=plan.dte,
            legs=plan.legs,
            size=plan.size,
            entry_credit=plan.estimated_credit,
            max_loss=plan.max_loss,
            short_strike=plan.short_strike,
            wing_strike=plan.wing_strike,
            spot_at_entry=plan.spot_at_entry,
            opened_at=datetime.now(timezone.utc),
            thesis=plan.thesis,
            stop_fraction=self.settings.stop_fraction_of_max_loss,
            tp_capture=self.settings.tp_capture,
            mark=0.0,
            pnl=0.0,
            status="open",
        )
        return spread

    async def close(self, spread: ActiveSpread) -> ActiveSpread:
        """Buy short back, then sell wing. Prefer market/IOC-style aggressive limits."""
        shorts = [l for l in spread.legs if l.side == "sell"]
        wings = [l for l in spread.legs if l.side == "buy"]
        for leg in shorts:
            await self._close_leg(leg, close_side="buy")
        for leg in wings:
            await self._close_leg(leg, close_side="sell")
        spread.status = "closed"
        return spread

    async def _flatten_leg(self, leg: OptionLeg) -> None:
        side = "sell" if leg.side == "buy" else "buy"
        await self._close_leg(leg, close_side=side)

    async def _close_leg(self, leg: OptionLeg, close_side: str) -> None:
        px = float(leg.mark_price or leg.limit_price or 0)
        # Slippage buffer so reduce closes fill; buy above mark, sell below mark.
        if close_side == "buy":
            px = round(px * 1.05 + 1.0, 1)
        else:
            px = round(max(px * 0.95 - 1.0, 0.1), 1)
        payload = {
            "product_symbol": leg.symbol,
            "size": abs(int(leg.size)),
            "side": close_side,
            "order_type": "limit_order",
            "limit_price": str(px),
            "time_in_force": "gtc",
            "reduce_only": True,
            "client_order_id": f"atm{uuid.uuid4().hex[:12]}",
        }
        if leg.product_id:
            payload["product_id"] = leg.product_id
        await self.client.place_order(payload)
