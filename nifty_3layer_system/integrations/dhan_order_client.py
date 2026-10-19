"""
DhanOrderClient – Wrapper around dhanhq SDK for live order placement.
Provides clean, type-safe methods for:
  - Place BUY/SELL orders (market & limit)
  - Get fund limits (balance / margin)
  - Get order book, trade book, positions
  - Cancel / modify orders
"""

import os
import socket
from typing import Optional, Dict, Any
from datetime import datetime, timezone, timedelta
from loguru import logger

try:
    from dotenv import load_dotenv
    load_dotenv()  # ensure .env vars are available regardless of import order
except ImportError:
    pass

# ── Force Python to use IPv4 (Dhan API rejects IPv6) ──
_orig_getaddrinfo = socket.getaddrinfo
def _ipv4_only_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
socket.getaddrinfo = _ipv4_only_getaddrinfo
logger.info("✓ Forced IPv4 for all outbound connections (Dhan API compat)")

try:
    from dhanhq import dhanhq
except ImportError:
    dhanhq = None
    logger.warning("dhanhq not installed — live trading unavailable")


IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_BASE_URL = "https://api.dhan.co/v2"


class DhanOrderClient:
    """Live order placement client wrapping dhanhq SDK."""

    def __init__(self):
        if dhanhq is None:
            raise RuntimeError("dhanhq package not installed")
        load_dotenv(override=True)
        client_id = os.getenv("DHAN_CLIENT_ID", "")
        access_token = os.getenv("DHAN_ACCESS_TOKEN", "")
        if not client_id or not access_token:
            logger.error(f"ENV CHECK: DHAN_CLIENT_ID={'set' if client_id else 'MISSING'}, DHAN_ACCESS_TOKEN={'set' if access_token else 'MISSING'}")
            raise RuntimeError("DHAN_CLIENT_ID / DHAN_ACCESS_TOKEN not set in .env")
        self._client_id = client_id
        self._access_token = access_token
        self.dhan = self._build_client(client_id, access_token)
        logger.info(f"✓ DhanOrderClient initialized | Client: {client_id} | base={self.dhan.base_url}")

    @staticmethod
    def _resolve_base_url() -> str:
        return (os.getenv("DHAN_BASE_URL", "") or DEFAULT_BASE_URL).rstrip("/")

    def _build_client(self, client_id: str, access_token: str):
        client = dhanhq(client_id, access_token)
        # dhanhq 1.3.x defaults to retired v1 host; force v2 for all REST calls.
        client.base_url = self._resolve_base_url()
        return client

    def _refresh_client_if_needed(self):
        load_dotenv(override=True)
        client_id = os.getenv("DHAN_CLIENT_ID", "")
        access_token = os.getenv("DHAN_ACCESS_TOKEN", "")
        if not client_id or not access_token:
            raise RuntimeError("DHAN_CLIENT_ID / DHAN_ACCESS_TOKEN not set in .env")
        if client_id == self._client_id and access_token == self._access_token:
            # Keep base_url pinned even if SDK internals reset it.
            self.dhan.base_url = self._resolve_base_url()
            return
        self._client_id = client_id
        self._access_token = access_token
        self.dhan = self._build_client(client_id, access_token)
        logger.info(f"✓ Reloaded DhanOrderClient credentials | Client: {client_id}")

    # ── Fund Limits ──
    def get_funds(self) -> Dict[str, Any]:
        """Return available margin, used margin, total balance."""
        try:
            self._refresh_client_if_needed()
            resp = self.dhan.get_fund_limits()
            if resp and resp.get("status") == "success":
                data = resp.get("data", {})
                return {
                    "success": True,
                    "available_balance": float(data.get("availabelBalance", 0)),
                    "utilized_amount": float(data.get("utilizedAmount", 0)),
                    "collateral": float(data.get("collateralAmount", 0)),
                    "sod_limit": float(data.get("sodLimit", 0)),
                    "raw": data,
                }
            return {"success": False, "error": str(resp), "available_balance": 0}
        except Exception as e:
            logger.error(f"get_funds error: {e}")
            return {"success": False, "error": str(e), "available_balance": 0}

    # ── Margin Calculator ──
    def calculate_margin(
        self,
        security_id: str,
        exchange_segment: str = "NSE_FNO",
        transaction_type: str = "BUY",
        quantity: int = 1,
        product_type: str = "INTRADAY",
        price: float = 0.0,
        trigger_price: float = 0.0,
    ) -> Dict[str, Any]:
        """Call Dhan /v2/margincalculator for required margin on a proposed order."""
        try:
            import requests

            self._refresh_client_if_needed()
            qty = int(quantity or 0)
            px = float(price or 0)
            if not security_id or qty <= 0 or px <= 0:
                return {
                    "success": False,
                    "error": "security_id, quantity>0 and price>0 required",
                    "total_margin": 0,
                }

            # Margin calculator uses INTRADAY; order placement uses INTRA — map both.
            prod = str(product_type or "INTRADAY").upper()
            if prod in ("INTRA", "MIS"):
                prod = "INTRADAY"

            payload = {
                "dhanClientId": str(self._client_id),
                "exchangeSegment": str(exchange_segment or "NSE_FNO").upper(),
                "transactionType": str(transaction_type or "BUY").upper(),
                "quantity": qty,
                "productType": prod,
                "securityId": str(security_id),
                "price": px,
                "triggerPrice": float(trigger_price or 0),
            }
            url = f"{self._resolve_base_url()}/margincalculator"
            resp = requests.post(
                url,
                json=payload,
                headers={
                    "access-token": self._access_token,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                timeout=8,
            )
            raw = {}
            try:
                raw = resp.json() if resp.content else {}
            except Exception:
                raw = {"raw_text": (resp.text or "")[:500]}

            # Dhan sometimes returns the fields at top-level, sometimes under data
            data = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else raw
            if not isinstance(data, dict):
                data = {}

            total = (
                data.get("totalMargin")
                or data.get("total_margin")
                or data.get("requiredMargin")
                or 0
            )
            ok = resp.status_code < 400 and float(total or 0) >= 0 and (
                raw.get("status") in (None, "success", "Success")
                or "totalMargin" in data
                or "total_margin" in data
            )
            if not ok and resp.status_code >= 400:
                return {
                    "success": False,
                    "error": str(raw.get("remarks") or raw.get("message") or raw or f"HTTP {resp.status_code}"),
                    "total_margin": 0,
                    "raw": raw,
                }
            return {
                "success": True,
                "total_margin": float(total or 0),
                "span_margin": float(data.get("spanMargin") or data.get("span_margin") or 0),
                "exposure_margin": float(data.get("exposureMargin") or data.get("exposure_margin") or 0),
                "available_balance": float(data.get("availableBalance") or data.get("available_balance") or 0),
                "brokerage": float(data.get("brokerage") or 0),
                "leverage": data.get("leverage"),
                "insufficient_balance": float(data.get("insufficientBalance") or 0),
                "raw": raw,
            }
        except Exception as e:
            logger.error(f"calculate_margin error: {e}")
            return {"success": False, "error": str(e), "total_margin": 0}

    # ── Place Order ──
    def place_order(
        self,
        security_id: str,
        exchange_segment: str = "NSE_FNO",
        transaction_type: str = "BUY",       # BUY or SELL
        quantity: int = 75,
        order_type: str = "MARKET",           # MARKET or LIMIT
        product_type: str = "INTRA",          # INTRA (MIS) or CNC
        price: float = 0,
        trigger_price: float = 0,
        tag: str = None,
    ) -> Dict[str, Any]:
        """Place a live order on Dhan."""
        self._refresh_client_if_needed()
        # Market hours guard (9:15 - 15:30 IST)
        now_ist = datetime.now(IST)
        market_open = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
        market_close = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)
        if not (market_open <= now_ist <= market_close):
            return {"success": False, "error": f"Market closed. IST: {now_ist.strftime('%H:%M')}"}

        # Map string params to dhanhq constants
        seg_map = {
            "NSE_FNO": self.dhan.NSE_FNO, "BSE_FNO": self.dhan.BSE_FNO,
            "NSE": self.dhan.NSE, "BSE": self.dhan.BSE,
        }
        txn_map = {"BUY": self.dhan.BUY, "SELL": self.dhan.SELL}
        otype_map = {"MARKET": self.dhan.MARKET, "LIMIT": self.dhan.LIMIT, "SL": self.dhan.SL, "SLM": self.dhan.SLM}
        prod_map = {"INTRA": self.dhan.INTRA, "CNC": self.dhan.CNC, "MARGIN": self.dhan.MARGIN}

        try:
            resp = self.dhan.place_order(
                security_id=str(security_id),
                exchange_segment=seg_map.get(exchange_segment, self.dhan.NSE_FNO),
                transaction_type=txn_map.get(transaction_type, self.dhan.BUY),
                quantity=int(quantity),
                order_type=otype_map.get(order_type, self.dhan.MARKET),
                product_type=prod_map.get(product_type, self.dhan.INTRA),
                price=float(price),
                trigger_price=float(trigger_price),
                tag=tag,
            )
            logger.info(f"📤 Order placed: {transaction_type} {security_id} x{quantity} | resp={resp}")
            if resp and resp.get("status") == "success":
                return {
                    "success": True,
                    "order_id": resp.get("data", {}).get("orderId"),
                    "message": resp.get("remarks", "Order placed"),
                    "raw": resp,
                }
            return {"success": False, "error": str(resp.get("remarks", resp)), "raw": resp}
        except Exception as e:
            logger.error(f"place_order error: {e}")
            return {"success": False, "error": str(e)}

    # ── Cancel Order ──
    def cancel_order(self, order_id: str) -> Dict[str, Any]:
        try:
            self._refresh_client_if_needed()
            resp = self.dhan.cancel_order(order_id=str(order_id))
            logger.info(f"🛑 Cancel order {order_id}: {resp}")
            if resp and resp.get("status") == "success":
                return {"success": True, "order_id": order_id}
            return {"success": False, "error": str(resp)}
        except Exception as e:
            return {"success": False, "error": str(e)}

    # ── Order Book ──
    def get_orders(self) -> Dict[str, Any]:
        try:
            self._refresh_client_if_needed()
            resp = self.dhan.get_order_list()
            if resp and resp.get("status") == "success":
                return {"success": True, "orders": resp.get("data", []) or []}
            # Never pretend a failed broker call is an empty book — sync would
            # otherwise close all local live rows and drop SL tracking.
            return {
                "success": False,
                "orders": [],
                "error": str((resp or {}).get("remarks") or resp or "Dhan get_order_list failed"),
            }
        except Exception as e:
            return {"success": False, "orders": [], "error": str(e)}

    # ── Trade Book ──
    def get_trades(self) -> Dict[str, Any]:
        try:
            self._refresh_client_if_needed()
            resp = self.dhan.get_trade_book()
            if resp and resp.get("status") == "success":
                return {"success": True, "trades": resp.get("data", []) or []}
            return {
                "success": False,
                "trades": [],
                "error": str((resp or {}).get("remarks") or resp or "Dhan get_trade_book failed"),
            }
        except Exception as e:
            return {"success": False, "trades": [], "error": str(e)}

    # ── Positions ──
    def get_positions(self) -> Dict[str, Any]:
        try:
            self._refresh_client_if_needed()
            resp = self.dhan.get_positions()
            if resp and resp.get("status") == "success":
                return {"success": True, "positions": resp.get("data", []) or []}
            return {
                "success": False,
                "positions": [],
                "error": str((resp or {}).get("remarks") or resp or "Dhan get_positions failed"),
            }
        except Exception as e:
            return {"success": False, "positions": [], "error": str(e)}

    # ── Order by ID (for polling status) ──
    def get_order_by_id(self, order_id: str) -> Dict[str, Any]:
        """Get order details by order_id. Used to poll TRADED/REJECTED status."""
        try:
            self._refresh_client_if_needed()
            resp = self.dhan.get_order_by_id(order_id=str(order_id))
            if resp and resp.get("status") == "success":
                d = resp.get("data", {})
                if isinstance(d, list):
                    d = d[0] if d else {}
                if not isinstance(d, dict):
                    return {"success": False, "order_status": "UNKNOWN", "error": f"Unexpected order payload: {type(d).__name__}"}

                filled_qty = d.get("tradedQuantity")
                if filled_qty in (None, ""):
                    filled_qty = d.get("filledQty", 0)
                avg_traded_price = d.get("averageTradedPrice")
                if avg_traded_price in (None, ""):
                    avg_traded_price = d.get("tradedPrice", 0)
                return {
                    "success": True,
                    "order_id": str(d.get("orderId", order_id)),
                    "order_status": d.get("orderStatus", "UNKNOWN"),  # PENDING, TRADED, REJECTED, CANCELLED, TRANSIT
                    "transaction_type": d.get("transactionType", ""),
                    "quantity": int(d.get("quantity", 0)),
                    "traded_qty": int(filled_qty or 0),
                    "price": float(d.get("price", 0)),
                    "avg_traded_price": float(avg_traded_price or 0),
                    "security_id": str(d.get("securityId", "")),
                    "exchange_segment": d.get("exchangeSegment", ""),
                    "product_type": d.get("productType", ""),
                    "order_type": d.get("orderType", ""),
                    "tag": d.get("correlationId", "") or d.get("tag", ""),
                    "message": d.get("omsErrorDescription", "") or d.get("rejectedReason", ""),
                    "raw": d,
                }
            return {"success": False, "order_status": "UNKNOWN", "error": str(resp)}
        except Exception as e:
            logger.error(f"get_order_by_id error: {e}")
            return {"success": False, "order_status": "UNKNOWN", "error": str(e)}
