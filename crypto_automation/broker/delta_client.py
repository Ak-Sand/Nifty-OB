"""Async Delta Exchange India REST client (HMAC when keys present)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any, Dict, List, Optional

import httpx
from loguru import logger

from config.settings import Settings


class DeltaClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.base = settings.rest_base.rstrip("/")
        self._client: Optional[httpx.AsyncClient] = None

    async def __aenter__(self) -> "DeltaClient":
        self._client = httpx.AsyncClient(timeout=30.0, headers={"User-Agent": "project-atm/1.0"})
        return self

    async def __aexit__(self, *args) -> None:
        if self._client:
            await self._client.aclose()

    def _sign(self, method: str, path: str, query: str = "", body: str = "") -> Dict[str, str]:
        ts = str(int(time.time()))
        prehash = f"{method}{ts}{path}{query}{body}"
        sig = hmac.new(
            self.settings.delta_api_secret.encode(),
            prehash.encode(),
            hashlib.sha256,
        ).hexdigest()
        return {
            "api-key": self.settings.delta_api_key,
            "timestamp": ts,
            "signature": sig,
            "User-Agent": "project-atm/1.0",
            "Content-Type": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[dict] = None,
        auth: bool = False,
    ) -> Any:
        assert self._client is not None
        query = ""
        if params:
            query = "?" + "&".join(f"{k}={v}" for k, v in params.items() if v is not None)
        body_str = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = {"User-Agent": "project-atm/1.0", "Accept": "application/json"}
        if auth:
            if not self.settings.delta_api_key or not self.settings.delta_api_secret:
                raise RuntimeError("Authenticated Delta call requires API key/secret")
            headers.update(self._sign(method.upper(), path, query, body_str))
        url = f"{self.base}{path}{query}"
        resp = await self._client.request(method.upper(), url, headers=headers, content=body_str or None)
        if resp.status_code >= 400:
            logger.error("Delta {} {} -> {}: {}", method, path, resp.status_code, resp.text[:400])
            resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("success") is False:
            raise RuntimeError(f"Delta error: {data}")
        return data.get("result", data) if isinstance(data, dict) else data

    async def get_products(
        self,
        contract_types: str = "call_options,put_options",
        states: str = "live",
    ) -> List[dict]:
        return await self._request(
            "GET",
            "/v2/products",
            params={"contract_types": contract_types, "states": states},
        )

    async def get_tickers(
        self,
        contract_types: str = "call_options,put_options",
        underlying: str = "BTC",
        expiry_date: Optional[str] = None,
    ) -> List[dict]:
        params: Dict[str, Any] = {
            "contract_types": contract_types,
            "underlying_asset_symbols": underlying,
        }
        if expiry_date:
            params["expiry_date"] = expiry_date
        return await self._request("GET", "/v2/tickers", params=params)

    async def get_ticker(self, symbol: str) -> dict:
        return await self._request("GET", f"/v2/tickers/{symbol}")

    async def get_candles(
        self,
        symbol: str = "BTCUSD",
        resolution: str = "1h",
        start: Optional[int] = None,
        end: Optional[int] = None,
    ) -> List[dict]:
        # Delta history candles: /v2/history/candles
        now = int(time.time())
        end = end or now
        start = start or (end - 60 * 60 * 24 * 60)
        return await self._request(
            "GET",
            "/v2/history/candles",
            params={
                "symbol": symbol,
                "resolution": resolution,
                "start": start,
                "end": end,
            },
        )

    async def place_order(self, payload: dict) -> dict:
        """Place a single order. Never auto-retry — caller owns idempotency."""
        if self.settings.dry_run:
            logger.info("DRY_RUN place_order: {}", payload)
            return {"dry_run": True, "order": payload, "id": f"paper-{int(time.time()*1000)}"}
        return await self._request("POST", "/v2/orders", body=payload, auth=True)

    async def get_order(self, order_id: str | int) -> dict:
        """Fetch current state and fill quantities for a single order."""
        if self.settings.dry_run:
            return {"id": order_id, "state": "closed", "unfilled_size": 0}
        return await self._request("GET", f"/v2/orders/{order_id}", auth=True)

    async def get_open_orders(self, product_id: Optional[int] = None) -> List[dict]:
        """Fetch all open or pending orders on Delta Exchange."""
        if self.settings.dry_run:
            return []
        params: Dict[str, Any] = {"states": "open,pending"}
        if product_id is not None:
            params["product_id"] = product_id
        return await self._request("GET", "/v2/orders", params=params, auth=True)

    async def cancel_order(self, order_id: str | int, product_id: Optional[int] = None) -> dict:
        """Cancel an open resting order on Delta Exchange."""
        if self.settings.dry_run:
            return {"dry_run": True, "id": order_id, "state": "cancelled"}
        body: Dict[str, Any] = {"id": int(order_id) if str(order_id).isdigit() else order_id}
        if product_id is not None:
            body["product_id"] = product_id
        return await self._request("DELETE", "/v2/orders", body=body, auth=True)

    async def get_positions(self) -> List[dict]:
        if self.settings.dry_run:
            return []
        return await self._request("GET", "/v2/positions/margined", auth=True)

    async def get_wallet_balances(self) -> List[dict]:
        return await self._request("GET", "/v2/wallet/balances", auth=True)
