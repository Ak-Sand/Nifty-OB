"""Exit qty must square open units — never 2x."""

from __future__ import annotations

import webapp.app as app


def test_resolve_exit_sell_qty_not_doubled(monkeypatch):
    monkeypatch.setattr(app, "_broker_open_qty_for_security", lambda sec: 65)
    monkeypatch.setattr(app, "_default_symbol_lot_size", lambda sym: 65)
    # Doubled local lot_size 130 with 1 lot → correct to 65
    qty = app._resolve_exit_sell_qty(
        lot_size=130,
        num_lots=1,
        symbol="NIFTY",
        security_id="123",
        exit_lots=0,
    )
    assert qty == 65


def test_resolve_exit_sell_qty_caps_to_broker(monkeypatch):
    monkeypatch.setattr(app, "_broker_open_qty_for_security", lambda sec: 65)
    monkeypatch.setattr(app, "_default_symbol_lot_size", lambda sym: 65)
    qty = app._resolve_exit_sell_qty(
        lot_size=65,
        num_lots=1,
        symbol="NIFTY",
        security_id="123",
        exit_lots=0,
    )
    assert qty == 65
