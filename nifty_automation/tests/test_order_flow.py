"""Order-flow overlays: stacked imbalance, absorption, OI liquidity walls."""

from gann.order_flow import (
    _FLOW_ZONE_CACHE,
    _stable_zone_lines,
    build_order_flow,
    classify_flow,
    classify_flow_from_futures,
    features_from_history,
    futures_liquidity_on_index,
    index_liquidity_from_oi,
    stacked_imbalance,
)


def _lvl(price, qty):
    return {"price": price, "qty": qty, "orders": 1}


def test_stacked_buy_three_consecutive_levels():
    bids = [_lvl(100 - i, 300) for i in range(5)]
    asks = [_lvl(101 + i, 50) for i in range(5)]
    stacked = stacked_imbalance(bids, asks)
    assert stacked["stacked_buy"] is True
    assert stacked["buy_stack"] >= 3
    assert stacked["stacked_sell"] is False


def test_stacked_sell_three_consecutive_levels():
    bids = [_lvl(100 - i, 40) for i in range(5)]
    asks = [_lvl(101 + i, 280) for i in range(5)]
    stacked = stacked_imbalance(bids, asks)
    assert stacked["stacked_sell"] is True
    assert stacked["stacked_buy"] is False


def test_buying_absorption_at_resistance_hints_pe():
    out = classify_flow(
        ce={"available": True, "imbalance": 0.4, "absorption": -0.3, "large_asks": 3, "stacked_buy": True, "stacked_sell": False},
        pe={"available": True, "imbalance": 0.0, "absorption": 0.0, "large_asks": 0, "stacked_buy": False, "stacked_sell": False},
        spot=24500,
        support=24380,
        resistance=24505,
    )
    assert out["signal"] == "BUYING_ABSORPTION"
    assert out["side_hint"] == "PE"
    assert out["move"] == "BUY PE"


def test_selling_absorption_at_support_hints_ce():
    out = classify_flow(
        ce={"available": True, "imbalance": 0.0, "absorption": 0.0, "large_asks": 0, "stacked_buy": False, "stacked_sell": False},
        pe={"available": True, "imbalance": 0.35, "absorption": -0.25, "large_asks": 3, "stacked_buy": True, "stacked_sell": False},
        spot=24100,
        support=24095,
        resistance=24300,
    )
    assert out["signal"] == "SELLING_ABSORPTION"
    assert out["side_hint"] == "CE"
    assert out["move"] == "BUY CE"


def test_stacked_buying_across_ce_pe_books():
    out = classify_flow(
        ce={"available": True, "imbalance": 0.5, "absorption": 0.1, "large_asks": 0, "stacked_buy": True, "stacked_sell": False},
        pe={"available": True, "imbalance": -0.4, "absorption": 0.0, "large_asks": 0, "stacked_buy": False, "stacked_sell": True},
        spot=24500,
        support=24000,
        resistance=25000,
    )
    assert out["signal"] == "STACKED_BUYING"
    assert out["move"] == "BUY CE"


def test_index_liquidity_uses_ce_oi_above_spot():
    oc = {
        "24600": {"ce": {"oi": 900000, "security_id": 1}, "pe": {"oi": 10000, "security_id": 2}},
        "24400": {"ce": {"oi": 8000, "security_id": 3}, "pe": {"oi": 700000, "security_id": 4}},
        "24500": {"ce": {"oi": 50000, "security_id": 5}, "pe": {"oi": 40000, "security_id": 6}},
    }
    bands = index_liquidity_from_oi(oc, 24500, strike_round=100, limit=6)
    prices = {b["price"] for b in bands}
    assert 24600.0 in prices
    assert 24400.0 in prices
    ce_wall = next(b for b in bands if b["price"] == 24600)
    pe_wall = next(b for b in bands if b["price"] == 24400)
    assert ce_wall["wall"] == "ce_wall"
    assert pe_wall["wall"] == "pe_wall"


def test_features_from_history_marks_available():
    snap = {
        "bids": [_lvl(80 - i, 200) for i in range(5)],
        "asks": [_lvl(81 + i, 40) for i in range(5)],
    }
    feat = features_from_history([snap] * 6)
    assert feat["available"] is True
    assert feat["stacked_buy"] is True
    assert feat["imbalance"] > 0


def test_futures_liquidity_maps_book_to_index_with_basis():
    hist = [{
        "bids": [{"price": 24520, "qty": 500, "orders": 1}],
        "asks": [{"price": 24525, "qty": 300, "orders": 1}],
    }]
    rows = futures_liquidity_on_index(hist, basis=20.0, spot=24500, symbol="NIFTY", strike_round=50)
    assert rows
    bid = next(r for r in rows if r["side"] == "bid")
    assert bid["price"] == 24500.0
    assert bid["source"] == "fut_book"


def test_futures_liquidity_buckets_same_wall_to_single_zone():
    hist = [
        {"bids": [{"price": 24521, "qty": 500, "orders": 1}], "asks": []},
        {"bids": [{"price": 24522, "qty": 450, "orders": 1}], "asks": []},
    ]
    rows = futures_liquidity_on_index(hist, basis=20.0, spot=24500, symbol="NIFTY", strike_round=50)
    assert len(rows) == 1
    assert rows[0]["price"] == 24500.0


def test_stable_zone_lines_keep_previous_line_for_short_gap():
    _FLOW_ZONE_CACHE.clear()
    first = _stable_zone_lines(
        symbol="NIFTY",
        source="fut_book",
        rows=[{"price": 24500.0, "wall": "bid_wall", "side": "bid", "qty": 100, "intensity": 1.0}],
    )
    assert len(first) == 1
    second = _stable_zone_lines(symbol="NIFTY", source="fut_book", rows=[])
    assert len(second) == 1
    assert second[0]["price"] == 24500.0
    assert second[0]["stale"] is True


def test_stable_zone_lines_drop_after_repeated_miss():
    _FLOW_ZONE_CACHE.clear()
    _stable_zone_lines(
        symbol="NIFTY",
        source="fut_book",
        rows=[{"price": 24500.0, "wall": "bid_wall", "side": "bid", "qty": 100, "intensity": 1.0}],
    )
    _stable_zone_lines(symbol="NIFTY", source="fut_book", rows=[])
    _stable_zone_lines(symbol="NIFTY", source="fut_book", rows=[])
    third = _stable_zone_lines(symbol="NIFTY", source="fut_book", rows=[])
    assert third == []


def test_classify_futures_stacked_buying():
    out = classify_flow_from_futures(
        {
            "available": True,
            "imbalance": 0.35,
            "absorption": 0.1,
            "large_asks": 0,
            "large_bids": 1,
            "stacked_buy": True,
            "stacked_sell": False,
        },
        spot=24500,
        support=24000,
        resistance=25000,
    )
    assert out["signal"] == "STACKED_BUYING"
    assert out["move"] == "BUY CE"


def test_build_order_flow_oi_only_without_depth():
    oc = {
        "24600.000000": {"ce": {"oi": 500000, "security_id": 11}, "pe": {"oi": 1000, "security_id": 12}},
        "24400.000000": {"ce": {"oi": 1000, "security_id": 13}, "pe": {"oi": 400000, "security_id": 14}},
    }
    flow = build_order_flow(
        extractor=None,
        oc_data=oc,
        spot=24500,
        ce_contract={"strike": 24500},
        pe_contract={"strike": 24500},
        blocks=[{"ob_type": "bearish", "zone_low": 24580, "zone_high": 24620}],
        strike_round=100,
    )
    assert flow["available"] is True
    assert flow["has_depth"] is False
    assert flow["index_liquidity"]
    assert flow["signal"] == "NO_DEPTH"


class _FakeBook:
    def __init__(self, sid, hist):
        self._hist = {sid: hist}

    def book_history(self, sid):
        return self._hist.get(str(sid), [])


def test_build_order_flow_futures_index_liquidity():
    hist = [{
        "bids": [{"price": 77450, "qty": 800, "orders": 2}],
        "asks": [{"price": 77455, "qty": 400, "orders": 1}],
    }]
    extractor = _FakeBook("825622", hist)
    flow = build_order_flow(
        extractor=extractor,
        oc_data={},
        spot=77427,
        symbol="SENSEX",
        futures_ctx={"security_id": "825622", "basis": 23.0, "fut_ltp": 77450, "trading_symbol": "SENSEX-Aug2026-FUT"},
        ce_contract={},
        pe_contract={},
        blocks=[],
        strike_round=100,
    )
    assert flow["has_futures_book"] is True
    assert flow["index_liquidity"]
    assert flow["index_liquidity"][0]["source"] == "fut_book"
