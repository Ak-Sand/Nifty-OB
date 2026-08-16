"""Unit tests for DhanOrderClient broker failure semantics (no live API)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DHAN_CLIENT_ID", "test-client")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "test-token")

    mock_dhanhq = MagicMock(return_value=MagicMock())
    monkeypatch.setattr("integrations.dhan_order_client.dhanhq", mock_dhanhq)

    from integrations.dhan_order_client import DhanOrderClient

    order_client = DhanOrderClient()
    order_client._refresh_client_if_needed = MagicMock()
    return order_client


def test_get_positions_success(client):
    client.dhan.get_positions.return_value = {
        "status": "success",
        "data": [{"securityId": "1", "netQty": 75}],
    }
    resp = client.get_positions()
    assert resp["success"] is True
    assert len(resp["positions"]) == 1


def test_get_positions_broker_failure_is_not_empty_success(client):
    client.dhan.get_positions.return_value = {"status": "failure", "remarks": "auth expired"}
    resp = client.get_positions()
    assert resp["success"] is False
    assert resp["positions"] == []
    assert "auth expired" in str(resp.get("error", ""))


def test_get_orders_broker_failure_is_not_empty_success(client):
    client.dhan.get_order_list.return_value = None
    resp = client.get_orders()
    assert resp["success"] is False
    assert resp["orders"] == []


def test_place_order_shape_on_success(client, monkeypatch):
    # Bypass market-hours guard by freezing IST inside market window.
    from datetime import datetime, timezone, timedelta

    ist = timezone(timedelta(hours=5, minutes=30))
    fixed = datetime(2026, 8, 14, 10, 30, tzinfo=ist)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else fixed.astimezone(tz)

    monkeypatch.setattr("integrations.dhan_order_client.datetime", _FixedDateTime)

    client.dhan.NSE_FNO = "NSE_FNO"
    client.dhan.BSE_FNO = "BSE_FNO"
    client.dhan.NSE = "NSE"
    client.dhan.BSE = "BSE"
    client.dhan.BUY = "BUY"
    client.dhan.SELL = "SELL"
    client.dhan.MARKET = "MARKET"
    client.dhan.LIMIT = "LIMIT"
    client.dhan.SL = "SL"
    client.dhan.SLM = "SLM"
    client.dhan.INTRA = "INTRA"
    client.dhan.CNC = "CNC"
    client.dhan.MARGIN = "MARGIN"
    client.dhan.place_order.return_value = {
        "status": "success",
        "remarks": "ok",
        "data": {"orderId": "OID-1"},
    }

    resp = client.place_order(security_id="12345", quantity=75, transaction_type="BUY")
    assert resp["success"] is True
    assert resp["order_id"] == "OID-1"
    client.dhan.place_order.assert_called_once()
