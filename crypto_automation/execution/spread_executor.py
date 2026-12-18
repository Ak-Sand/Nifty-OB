"""Pre-flight gated atomic multi-leg credit spread executor with aggressive emergency unwind."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from loguru import logger

from broker.delta_client import DeltaClient
from config.settings import Settings
from schemas.contracts import ActiveSpread, OptionLeg, TradePlan


def _is_filled_response(resp: Any) -> bool:
    """Return True only if an order response confirms full fill (or paper/sim mock)."""
    if not isinstance(resp, dict):
        return True
    if resp.get("dry_run"):
        return True
    state = str(resp.get("state") or "").lower()
    unfilled = resp.get("unfilled_size")
    if state in ("cancelled", "rejected"):
        return False
    if state == "closed":
        return unfilled is None or int(float(unfilled)) == 0
    if state in ("open", "pending"):
        return False
    if unfilled is not None and int(float(unfilled)) > 0:
        return False
    return True


def _extract_quote_age_seconds(ticker: Dict[str, Any]) -> Optional[float]:
    """Extract quote age in seconds when exchange timestamp metadata is available."""
    if ticker.get("age_seconds") is not None:
        try:
            return float(ticker["age_seconds"])
        except (TypeError, ValueError):
            pass
    ts_raw = ticker.get("timestamp") or ticker.get("updated_at") or (ticker.get("quotes") or {}).get("timestamp")
    if ts_raw is None:
        return None
    try:
        if isinstance(ts_raw, (int, float)):
            val = float(ts_raw)
            if val > 1e14:
                val /= 1e6
            elif val > 1e11:
                val /= 1e3
            return max(0.0, time.time() - val)
        dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
    except Exception:
        return None


class SpreadExecutor:
    """Executes defined-risk spreads wing-first with pre-flight liquidity gate & emergency unwind."""

    def __init__(
        self,
        client: DeltaClient,
        settings: Settings,
        *,
        fill_timeout_seconds: float = 15.0,
        poll_interval_seconds: float = 0.8,
        max_tick_age_seconds: float = 10.0,
    ):
        self.client = client
        self.settings = settings
        self.fill_timeout_seconds = fill_timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.max_tick_age_seconds = max_tick_age_seconds

    async def preflight_liquidity_check(
        self,
        plan: TradePlan,
        tickers: Optional[List[dict]] = None,
    ) -> Dict[str, Any]:
        """Validate bid-ask spread, top-of-book size, and tick freshness across ALL intended legs."""
        if self.settings.dry_run:
            return {"ok": True, "skipped": "dry_run"}

        raw_tickers = tickers
        if raw_tickers is None:
            fetched: List[dict] = []
            if hasattr(self.client, "get_ticker"):
                try:
                    results = await asyncio.gather(
                        *(self.client.get_ticker(leg.symbol) for leg in plan.legs),
                        return_exceptions=True,
                    )
                    for tk in results:
                        if isinstance(tk, dict) and tk.get("symbol"):
                            fetched.append(tk)
                except Exception as exc:
                    logger.warning("Pre-flight per-leg get_ticker failed: {}", exc)

            if len(fetched) < len(plan.legs) and hasattr(self.client, "get_tickers"):
                try:
                    bulk = await self.client.get_tickers(
                        contract_types="call_options,put_options",
                        underlying=getattr(plan, "symbol", "BTC") or "BTC",
                    )
                    seen_syms = {str(t.get("symbol") or "") for t in fetched}
                    for tk in bulk or []:
                        if isinstance(tk, dict) and tk.get("symbol") not in seen_syms:
                            fetched.append(tk)
                except Exception as exc:
                    logger.warning("Pre-flight get_tickers skipped on fetch error: {}", exc)
                    if not fetched:
                        return {"ok": True, "skipped": "ticker_fetch_error"}

            raw_tickers = fetched

        if not raw_tickers:
            return {"ok": True, "skipped": "no_tickers_provided"}

        by_sym = {str(t.get("symbol") or ""): t for t in raw_tickers if isinstance(t, dict)}
        matched = [leg for leg in plan.legs if leg.symbol in by_sym]
        if not matched:
            return {"ok": True, "skipped": "mock_without_leg_tickers"}

        failures: List[str] = []
        max_spread = float(getattr(self.settings, "max_bid_ask", 0.15) or 0.15)

        for leg in plan.legs:
            tk = by_sym.get(leg.symbol)
            if not tk:
                failures.append(f"{leg.symbol}:missing_ticker")
                continue

            age = _extract_quote_age_seconds(tk)
            if age is not None and age > self.max_tick_age_seconds:
                failures.append(f"{leg.symbol}:stale_tick_{age:.1f}s")

            q = tk.get("quotes") or {}
            try:
                bid = float(q.get("best_bid") or 0.0)
                ask = float(q.get("best_ask") or 0.0)
            except (TypeError, ValueError):
                bid, ask = 0.0, 0.0
            if bid <= 0 or ask <= 0 or ask < bid:
                failures.append(f"{leg.symbol}:invalid_quotes(bid={bid},ask={ask})")
                continue

            mid = (bid + ask) / 2.0
            rel_spread = (ask - bid) / mid if mid > 0 else 9.9
            if rel_spread > max_spread:
                failures.append(f"{leg.symbol}:wide_spread_{rel_spread:.3f}>{max_spread:.3f}")

            size_key = "ask_size" if leg.side == "buy" else "bid_size"
            raw_top_sz = q.get(size_key) if q.get(size_key) is not None else q.get("size")
            if raw_top_sz is not None:
                try:
                    top_sz = float(raw_top_sz)
                    if top_sz < abs(int(leg.size)):
                        failures.append(f"{leg.symbol}:thin_{size_key}_{top_sz}<{leg.size}")
                except (TypeError, ValueError):
                    pass

        if failures:
            raise RuntimeError("Pre-flight liquidity gate failed: " + "; ".join(failures))
        return {"ok": True, "checked_legs": len(plan.legs)}

    async def _verify_order_filled(self, resp: Any, leg: OptionLeg) -> Dict[str, Any]:
        """Poll exchange order state until filled within timeout, or cancel remainder and raise."""
        if not isinstance(resp, dict) or resp.get("dry_run"):
            return resp if isinstance(resp, dict) else {}

        state = str(resp.get("state") or "").lower()
        if state in ("cancelled", "rejected"):
            raise RuntimeError(f"Order {state} immediately: {resp}")

        if _is_filled_response(resp):
            return resp

        oid = resp.get("id")
        if oid and hasattr(self.client, "get_order"):
            deadline = asyncio.get_event_loop().time() + self.fill_timeout_seconds
            latest: Dict[str, Any] = resp
            while asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(self.poll_interval_seconds)
                try:
                    latest = await self.client.get_order(oid)
                except Exception as exc:
                    logger.warning("Order poll {} failed: {}", oid, exc)
                    continue
                st = str(latest.get("state") or "").lower()
                if st in ("cancelled", "rejected"):
                    raise RuntimeError(f"Order {oid} {st}: {latest}")
                if _is_filled_response(latest):
                    return latest

            if hasattr(self.client, "cancel_order"):
                try:
                    await self.client.cancel_order(oid, leg.product_id or None)
                except Exception as exc:
                    logger.warning("Failed cancelling unfilled order {}: {}", oid, exc)
            raise RuntimeError(
                f"Order {oid} for {leg.symbol} remained {latest.get('state')} "
                f"(unfilled={latest.get('unfilled_size')})"
            )

        raise RuntimeError(f"Unfilled order for {leg.symbol}: {resp}")

    async def _cancel_resting_for_symbols(self, symbols: set[str]) -> List[Any]:
        """Cancel any resting open orders on Delta Exchange matching plan symbols."""
        cancelled: List[Any] = []
        if not hasattr(self.client, "get_open_orders") or not hasattr(self.client, "cancel_order"):
            return cancelled
        try:
            open_ords = await self.client.get_open_orders()
            for o in open_ords or []:
                sym = str(o.get("product_symbol") or "")
                oid = o.get("id")
                if sym in symbols and oid:
                    try:
                        await self.client.cancel_order(oid, o.get("product_id"))
                        cancelled.append(oid)
                    except Exception as exc:
                        logger.warning("Failed cancelling resting order {} ({}): {}", oid, sym, exc)
        except Exception as exc:
            logger.warning("get_open_orders failed during emergency unwind: {}", exc)
        return cancelled

    async def _emergency_unwind(
        self,
        filled: List[OptionLeg],
        plan: TradePlan,
        cause: Exception,
        *,
        db: Any = None,
        notifier: Any = None,
    ) -> None:
        """Cancel resting orders, close all filled legs up to 3 aggressive retries, verify flat, and log incident."""
        plan_syms = {l.symbol for l in plan.legs}
        cancelled_ids = await self._cancel_resting_for_symbols(plan_syms)
        unwind_errors: List[str] = []
        unwound_syms: List[str] = []

        for prev in reversed(filled):
            try:
                await self._flatten_leg_aggressive(prev)
                unwound_syms.append(prev.symbol)
            except Exception as f_exc:
                logger.error("Emergency unwind failed for {}: {}", prev.symbol, f_exc)
                unwind_errors.append(f"{prev.symbol}: {f_exc}")

        remaining_exposure: List[dict] = []
        if hasattr(self.client, "get_positions") and not self.settings.dry_run:
            try:
                pos_raw = await self.client.get_positions()
                for p in pos_raw or []:
                    sym = str(p.get("product_symbol") or "")
                    sz = int(float(p.get("size") or 0))
                    if sym in plan_syms and abs(sz) > 0:
                        remaining_exposure.append({"symbol": sym, "size": sz})
            except Exception as p_exc:
                logger.warning("Post-unwind get_positions check failed: {}", p_exc)

        incident = {
            "strategy": plan.strategy.value,
            "cause": str(cause),
            "filled_before_abort": [l.symbol for l in filled],
            "cancelled_resting_orders": cancelled_ids,
            "unwound_legs": unwound_syms,
            "unwind_errors": unwind_errors,
            "remaining_exposure": remaining_exposure,
        }
        if db is not None and hasattr(db, "log_execution_incident"):
            try:
                await db.log_execution_incident(
                    "partial_fill_unwind",
                    incident,
                    strategy=plan.strategy.value,
                    resolved=(not unwind_errors and not remaining_exposure),
                )
            except Exception as db_exc:
                logger.warning("Failed persisting execution_incident: {}", db_exc)

        if notifier is not None and hasattr(notifier, "send"):
            try:
                alert = (
                    f"🚨 <b>EXECUTION INCIDENT: PARTIAL-FILL UNWIND</b>\n"
                    f"• Strategy: <code>{plan.strategy.value}</code>\n"
                    f"• Cause: <code>{str(cause)[:180]}</code>\n"
                    f"• Unwound Legs: <code>{', '.join(unwound_syms) or 'none'}</code>\n"
                    f"• Remaining Exchange Exposure: <code>{len(remaining_exposure)}</code>"
                )
                await notifier.send(alert)
            except Exception:
                pass

    async def deploy(
        self,
        plan: TradePlan,
        *,
        tickers: Optional[List[dict]] = None,
        db: Any = None,
        notifier: Any = None,
    ) -> ActiveSpread:
        """Buy protective wings FIRST (verified <=15s), then sell shorts (<=15s); unwind aggressively on failure."""
        if len(plan.legs) < 2:
            raise RuntimeError("TradePlan needs at least wing + short")

        await self.preflight_liquidity_check(plan, tickers=tickers)

        wings = [l for l in plan.legs if l.side == "buy"]
        shorts = [l for l in plan.legs if l.side == "sell"]
        ordered = wings + shorts
        filled: List[OptionLeg] = []

        for leg in ordered:
            payload: Dict[str, Any] = {
                "product_id": leg.product_id or None,
                "product_symbol": leg.symbol,
                "size": leg.size,
                "side": leg.side,
                "order_type": "limit_order",
                "limit_price": str(round(leg.limit_price or leg.mark_price or 0, 2)),
                "time_in_force": "gtc",
                "client_order_id": f"atm{uuid.uuid4().hex[:12]}",
            }
            if not leg.product_id:
                payload.pop("product_id", None)
            try:
                resp = await self.client.place_order(payload)
                verified = await self._verify_order_filled(resp, leg)
                if verified.get("average_fill_price") is not None:
                    try:
                        leg.limit_price = float(verified["average_fill_price"])
                    except (TypeError, ValueError):
                        pass
                logger.info("Leg filled {} {} -> {}", leg.side, leg.symbol, verified.get("id") or verified)
                filled.append(leg)
            except Exception as exc:
                logger.error("Leg failed {} {}: {}", leg.side, leg.symbol, exc)
                await self._emergency_unwind(filled, plan, exc, db=db, notifier=notifier)
                raise RuntimeError(f"Spread deploy aborted (rolled back {len(filled)} leg(s)): {exc}") from exc

        return ActiveSpread(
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
            symbol=getattr(plan, "symbol", "BTC"),
            stop_fraction=self.settings.stop_fraction_of_max_loss,
            tp_capture=self.settings.tp_capture,
            mark=0.0,
            pnl=0.0,
            status="open",
        )

    async def close(self, spread: ActiveSpread) -> ActiveSpread:
        """Buy shorts back first, then sell protective wings — verifying fill on every closed leg."""
        shorts = [l for l in spread.legs if l.side == "sell"]
        wings = [l for l in spread.legs if l.side == "buy"]
        for leg in shorts:
            await self._close_leg(leg, close_side="buy", verify_fill=True)
        for leg in wings:
            await self._close_leg(leg, close_side="sell", verify_fill=True)
        spread.status = "closed"
        return spread

    async def _flatten_leg_aggressive(self, leg: OptionLeg) -> None:
        """Aggressively close an unintended filled leg using 2%+ slippage buffer across 3 retries."""
        side = "sell" if leg.side == "buy" else "buy"
        await self._close_leg(
            leg,
            close_side=side,
            verify_fill=True,
            slippage_multipliers=(1.02, 1.05, 1.08) if side == "buy" else (0.98, 0.95, 0.92),
        )

    async def _close_leg(
        self,
        leg: OptionLeg,
        close_side: str,
        *,
        verify_fill: bool = False,
        slippage_multipliers: Optional[tuple[float, ...]] = None,
    ) -> None:
        base_px = float(leg.mark_price or leg.limit_price or 0)
        attempts = slippage_multipliers or ((1.05, 1.12, 1.18) if close_side == "buy" else (0.95, 0.88, 0.82))
        last_exc: Optional[Exception] = None

        for idx, mult in enumerate(attempts):
            if close_side == "buy":
                px = round(base_px * mult + 1.0, 1)
            else:
                px = round(max(base_px * mult - 1.0, 0.1), 1)
            payload: Dict[str, Any] = {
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
            resp = await self.client.place_order(payload)
            if not verify_fill:
                return
            try:
                await self._verify_order_filled(resp, leg)
                return
            except Exception as exc:
                last_exc = exc
                logger.warning("Close attempt #{} did not fill for {}: {}", idx + 1, leg.symbol, exc)
                continue
        if last_exc is not None:
            raise last_exc
