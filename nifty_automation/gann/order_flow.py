"""ATM option-book + OI liquidity overlays for the MMM charts.

Display-only. Does not change Gann / trade-intelligence lifecycle.
No footprint tape — imbalance, absorption, stacked book, OI walls, large resters.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

IMBALANCE_RATIO = 3.0
STACKED_MIN = 3
ABSORB_THRESHOLD = 0.18
IMBALANCE_THRESHOLD = 0.22
NEAR_LEVEL_PCT = 0.0012  # 0.12% of spot
NEAR_LEVEL_MIN = 12.0
FLOW_ZONE_TTL_SECONDS = 15.0
FLOW_ZONE_DROP_MISSES = 2
FUTURES_HISTORY_WINDOW = 6

_FLOW_ZONE_CACHE: Dict[str, Dict[str, Dict[str, Any]]] = {}


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _strike_row(oc_data: Dict[str, Any], strike: float) -> Dict[str, Any]:
    for fmt in (f"{strike:.6f}", str(int(strike)), str(strike), f"{strike:.2f}"):
        if fmt in (oc_data or {}):
            return oc_data[fmt] or {}
    return {}


def _leg(row: Dict[str, Any], side: str) -> Dict[str, Any]:
    if (side or "").upper() == "CE":
        return (row or {}).get("ce") or (row or {}).get("CE") or {}
    return (row or {}).get("pe") or (row or {}).get("PE") or {}


def _sec_id(leg: Dict[str, Any]) -> str:
    raw = (leg or {}).get("security_id") or (leg or {}).get("securityId") or ""
    sid = str(raw).strip()
    return sid if sid and sid != "0" else ""


def stacked_imbalance(bids: List[Dict], asks: List[Dict]) -> Dict[str, Any]:
    """Consecutive book levels where one side is ≥3× the other."""
    n = min(len(bids or []), len(asks or []), 10)
    buy_run = sell_run = 0
    max_buy = max_sell = 0
    for i in range(n):
        bq = _num((bids[i] or {}).get("qty"))
        aq = _num((asks[i] or {}).get("qty"))
        if bq >= IMBALANCE_RATIO * max(aq, 1.0):
            buy_run += 1
            sell_run = 0
        elif aq >= IMBALANCE_RATIO * max(bq, 1.0):
            sell_run += 1
            buy_run = 0
        else:
            buy_run = sell_run = 0
        max_buy = max(max_buy, buy_run)
        max_sell = max(max_sell, sell_run)
    return {
        "buy_stack": max_buy,
        "sell_stack": max_sell,
        "stacked_buy": max_buy >= STACKED_MIN,
        "stacked_sell": max_sell >= STACKED_MIN,
    }


def features_from_history(history: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Imbalance / absorption / large resters from a single contract's depth."""
    empty = {
        "available": False,
        "imbalance": 0.0,
        "absorption": 0.0,
        "large_bids": 0,
        "large_asks": 0,
        "buy_stack": 0,
        "sell_stack": 0,
        "stacked_buy": False,
        "stacked_sell": False,
        "clusters": [],
        "large_orders": [],
    }
    if not history:
        return empty
    latest = history[-1] or {}
    bids = list(latest.get("bids") or [])
    asks = list(latest.get("asks") or [])
    if not bids or not asks:
        return empty

    bid_qty_5 = sum(_num(b.get("qty")) for b in bids[:5])
    ask_qty_5 = sum(_num(a.get("qty")) for a in asks[:5])
    total = bid_qty_5 + ask_qty_5 + 1.0
    imbalance = (bid_qty_5 - ask_qty_5) / total

    qtys = [_num(x.get("qty")) for snap in history[-10:] for x in (snap.get("bids") or [])[:10] + (snap.get("asks") or [])[:10]]
    threshold = 1.0
    if qtys:
        ranked = sorted(qtys)
        threshold = max(ranked[int(len(ranked) * 0.9)] if ranked else 1.0, 1.0)
    large_bids = sum(1 for b in bids[:10] if _num(b.get("qty")) >= threshold)
    large_asks = sum(1 for a in asks[:10] if _num(a.get("qty")) >= threshold)

    absorption = 0.0
    if len(history) >= 5:
        recent = history[-5:]
        bid_p = sum(sum(_num(b.get("qty")) for b in (snap.get("bids") or [])[:3]) for snap in recent) / 5.0
        ask_p = sum(sum(_num(a.get("qty")) for a in (snap.get("asks") or [])[:3]) for snap in recent) / 5.0
        absorption = (bid_p - ask_p) / (bid_p + ask_p + 1.0)

    stacked = stacked_imbalance(bids, asks)
    clusters = _premium_clusters(bids, asks)
    large_orders = []
    for side, rows in (("bid", bids[:10]), ("ask", asks[:10])):
        for row in rows:
            qty = _num(row.get("qty"))
            px = _num(row.get("price"))
            if px > 0 and qty >= threshold:
                large_orders.append({"side": side, "price": round(px, 2), "qty": int(qty)})
    large_orders.sort(key=lambda r: -r["qty"])

    out = {
        "available": True,
        "imbalance": round(imbalance, 4),
        "absorption": round(absorption, 4),
        "large_bids": large_bids,
        "large_asks": large_asks,
        "clusters": clusters,
        "large_orders": large_orders[:6],
    }
    out.update(stacked)
    return out


def _premium_clusters(bids: List[Dict], asks: List[Dict], limit: int = 3) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for side, book in (("bid", bids), ("ask", asks)):
        ranked = sorted(book or [], key=lambda r: -_num(r.get("qty")))[:limit]
        max_qty = max((_num(r.get("qty")) for r in ranked), default=1.0) or 1.0
        for row in ranked:
            px = _num(row.get("price"))
            qty = _num(row.get("qty"))
            if px <= 0 or qty <= 0:
                continue
            rows.append({
                "side": side,
                "price": round(px, 2),
                "qty": int(qty),
                "intensity": round(min(1.0, qty / max_qty), 2),
            })
    return rows


def index_liquidity_from_oi(
    oc_data: Dict[str, Any],
    spot: float,
    *,
    strike_round: float = 100.0,
    limit: int = 6,
) -> List[Dict[str, Any]]:
    """Strike OI walls drawn on the index chart (liquidity proxy)."""
    spot = _num(spot)
    if spot <= 0 or not oc_data:
        return []
    rows: List[Dict[str, Any]] = []
    for key, raw in oc_data.items():
        strike = _num(key)
        if strike <= 0:
            continue
        if abs(strike - spot) > 12 * max(strike_round, 50.0):
            continue
        ce = _leg(raw or {}, "CE")
        pe = _leg(raw or {}, "PE")
        ce_oi = _num(ce.get("oi") or ce.get("OI"))
        pe_oi = _num(pe.get("oi") or pe.get("OI"))
        if ce_oi <= 0 and pe_oi <= 0:
            continue
        if strike >= spot:
            qty, wall = ce_oi, "ce_wall"
        else:
            qty, wall = pe_oi, "pe_wall"
        if qty <= 0:
            qty = max(ce_oi, pe_oi)
            wall = "ce_wall" if ce_oi >= pe_oi else "pe_wall"
        rows.append({
            "price": round(strike, 2),
            "qty": int(qty),
            "ce_oi": int(ce_oi),
            "pe_oi": int(pe_oi),
            "wall": wall,
            "source": "oi",
            "label": f"OI {int(strike)}",
        })
    if not rows:
        return []
    max_qty = max(r["qty"] for r in rows) or 1
    rows.sort(key=lambda r: -r["qty"])
    out = []
    for row in rows[:limit]:
        intensity = round(min(1.0, row["qty"] / max_qty), 2)
        if intensity < 0.35:
            continue
        row["intensity"] = intensity
        out.append(row)
    return out


def _nearest_ob_levels(blocks: List[Dict[str, Any]], spot: float) -> Tuple[Optional[float], Optional[float]]:
    support = resist = None
    support_d = resist_d = 1e18
    for b in blocks or []:
        low, high = _num(b.get("zone_low")), _num(b.get("zone_high"))
        if low <= 0 or high <= 0:
            continue
        mid = (low + high) / 2.0
        dist = abs(mid - spot)
        if str(b.get("ob_type") or "") == "bullish":
            if dist < support_d:
                support, support_d = mid, dist
        else:
            if dist < resist_d:
                resist, resist_d = mid, dist
    return support, resist


def _near(spot: float, level: Optional[float]) -> bool:
    if not level or spot <= 0:
        return False
    return abs(spot - level) <= max(NEAR_LEVEL_MIN, spot * NEAR_LEVEL_PCT)


def _bucket_size(symbol: str, strike_round: float) -> float:
    sym = str(symbol or "").upper()
    if sym == "NIFTY":
        return 5.0
    if sym in ("SENSEX", "BANKNIFTY"):
        return 10.0
    return max(1.0, float(strike_round or 10.0) / 10.0)


def _bucket_price(price: float, step: float) -> float:
    if step <= 0:
        return round(price, 2)
    return round(round(float(price) / step) * step, 2)


def _stable_zone_lines(
    *,
    symbol: str,
    source: str,
    rows: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Keep zones alive briefly so they do not blink on/off every poll."""
    sym = str(symbol or "").upper() or "GENERIC"
    cache = _FLOW_ZONE_CACHE.setdefault(sym, {})
    now = time.monotonic()
    active_keys = set()
    out: List[Dict[str, Any]] = []

    for row in rows or []:
        key = f"{source}:{row.get('wall') or row.get('side') or ''}:{row.get('price')}"
        active_keys.add(key)
        cached = cache.get(key) or {}
        merged = dict(cached.get("row") or {})
        merged.update(row)
        merged["intensity"] = round(max(_num(cached.get("intensity")), _num(row.get("intensity"))), 2)
        cache[key] = {
            "row": merged,
            "last_seen": now,
            "misses": 0,
            "intensity": merged.get("intensity", 0),
        }
        out.append(dict(merged))

    for key, cached in list(cache.items()):
        if not key.startswith(f"{source}:") or key in active_keys:
            continue
        age = now - float(cached.get("last_seen") or 0.0)
        misses = int(cached.get("misses") or 0) + 1
        if age > FLOW_ZONE_TTL_SECONDS or misses > FLOW_ZONE_DROP_MISSES:
            cache.pop(key, None)
            continue
        cached["misses"] = misses
        stale = dict(cached.get("row") or {})
        stale["stale"] = True
        stale["intensity"] = round(max(0.15, _num(stale.get("intensity")) * 0.75), 2)
        cached["row"] = stale
        out.append(stale)

    out.sort(key=lambda r: (-_num(r.get("intensity")), -_num(r.get("qty")), _num(r.get("price"))))
    return out


def futures_liquidity_on_index(
    history: List[Dict[str, Any]],
    *,
    basis: float,
    spot: float,
    symbol: str = "",
    strike_round: float = 100.0,
    limit: int = 8,
) -> List[Dict[str, Any]]:
    """Map front-month futures book levels onto index price (fut_px - basis)."""
    if not history or basis is None:
        return []
    bucket = _bucket_size(symbol, strike_round)
    recent = list(history[-FUTURES_HISTORY_WINDOW:])
    merged: Dict[Tuple[str, float], Dict[str, Any]] = {}
    if not recent:
        return []
    for snap in recent:
        bids = list((snap or {}).get("bids") or [])
        asks = list((snap or {}).get("asks") or [])
        for side, book in (("bid", bids), ("ask", asks)):
            for lvl in book[:10]:
                fut_px = _num(lvl.get("price"))
                qty = _num(lvl.get("qty"))
                if fut_px <= 0 or qty <= 0:
                    continue
                idx_px = fut_px - float(basis)
                if spot > 0 and abs(idx_px - spot) > max(500.0, spot * 0.025):
                    continue
                zone_px = _bucket_price(idx_px, bucket)
                key = (side, zone_px)
                row = merged.setdefault(
                    key,
                    {
                        "price": zone_px,
                        "qty_sum": 0.0,
                        "hits": 0,
                        "side": side,
                        "source": "fut_book",
                        "wall": "bid_wall" if side == "bid" else "ask_wall",
                        "label": "BID LIQ" if side == "bid" else "ASK LIQ",
                    },
                )
                row["qty_sum"] += qty
                row["hits"] += 1
    if not merged:
        return []
    rows = []
    for row in merged.values():
        avg_qty = row["qty_sum"] / max(1, row["hits"])
        row["qty"] = int(avg_qty)
        rows.append(row)
    max_qty = max(_num(r.get("qty")) for r in rows) or 1
    rows.sort(key=lambda r: (-_num(r.get("qty")), -_num(r.get("hits"))))
    out: List[Dict[str, Any]] = []
    for row in rows[:limit]:
        intensity = round(min(1.0, row["qty"] / max_qty), 2)
        if intensity < 0.25:
            continue
        row["intensity"] = intensity
        out.append(row)
    return out


def classify_flow_from_futures(
    fut: Dict[str, Any],
    *,
    spot: float,
    support: Optional[float],
    resistance: Optional[float],
) -> Optional[Dict[str, Any]]:
    """Futures book → option-buyer cheat sheet (display only)."""
    if not fut.get("available"):
        return None
    at_res = _near(spot, resistance)
    at_sup = _near(spot, support)
    imb = _num(fut.get("imbalance"))
    absorb = _num(fut.get("absorption"))
    large_asks = int(fut.get("large_asks") or 0)
    large_bids = int(fut.get("large_bids") or 0)
    stacked_buy = bool(fut.get("stacked_buy"))
    stacked_sell = bool(fut.get("stacked_sell"))

    if at_res and (stacked_buy or imb >= IMBALANCE_THRESHOLD) and (large_asks >= 2 or absorb <= -ABSORB_THRESHOLD):
        return {
            "signal": "BUYING_ABSORPTION",
            "side_hint": "PE",
            "label": "Buying absorption at resistance",
            "move": "BUY PE",
            "meaning": "Futures bids hit ask wall at resistance — stall/reversal risk.",
        }
    if at_sup and (stacked_sell or imb <= -IMBALANCE_THRESHOLD) and (large_bids >= 2 or absorb >= ABSORB_THRESHOLD):
        return {
            "signal": "SELLING_ABSORPTION",
            "side_hint": "CE",
            "label": "Selling absorption at support",
            "move": "BUY CE",
            "meaning": "Futures offers hit bid wall at support — bounce risk.",
        }
    if stacked_buy and imb >= IMBALANCE_THRESHOLD:
        return {
            "signal": "STACKED_BUYING",
            "side_hint": "CE",
            "label": "Stacked buying imbalance",
            "move": "BUY CE",
            "meaning": "Stacked futures bid imbalance — breakout pressure.",
        }
    if stacked_sell and imb <= -IMBALANCE_THRESHOLD:
        return {
            "signal": "STACKED_SELLING",
            "side_hint": "PE",
            "label": "Stacked selling imbalance",
            "move": "BUY PE",
            "meaning": "Stacked futures ask imbalance — breakdown pressure.",
        }
    if imb >= IMBALANCE_THRESHOLD:
        return {
            "signal": "FUT_BID_PRESSURE",
            "side_hint": "CE",
            "label": "Futures bid pressure",
            "move": "WATCH CE",
            "meaning": "Front-month futures book leaning bid.",
        }
    if imb <= -IMBALANCE_THRESHOLD:
        return {
            "signal": "FUT_ASK_PRESSURE",
            "side_hint": "PE",
            "label": "Futures ask pressure",
            "move": "WATCH PE",
            "meaning": "Front-month futures book leaning ask.",
        }
    return {
        "signal": "NEUTRAL",
        "side_hint": "",
        "label": "Futures book balanced",
        "move": "",
        "meaning": "No stacked imbalance at a key level on futures book.",
    }


def classify_flow(
    *,
    ce: Dict[str, Any],
    pe: Dict[str, Any],
    spot: float,
    support: Optional[float],
    resistance: Optional[float],
) -> Dict[str, Any]:
    """Map ATM CE/PE books to the option-buyer cheat sheet. Display only."""
    at_res = _near(spot, resistance)
    at_sup = _near(spot, support)
    ce_ok = bool(ce.get("available"))
    pe_ok = bool(pe.get("available"))

    ce_buy = bool(ce.get("stacked_buy")) or _num(ce.get("imbalance")) >= IMBALANCE_THRESHOLD
    pe_buy = bool(pe.get("stacked_buy")) or _num(pe.get("imbalance")) >= IMBALANCE_THRESHOLD
    ce_wall = _num(ce.get("absorption")) <= -ABSORB_THRESHOLD or int(ce.get("large_asks") or 0) >= 3
    pe_wall = _num(pe.get("absorption")) <= -ABSORB_THRESHOLD or int(pe.get("large_asks") or 0) >= 3

    if at_res and ce_ok and ce_buy and ce_wall:
        return {
            "signal": "BUYING_ABSORPTION",
            "side_hint": "PE",
            "label": "Buying absorption at resistance",
            "move": "BUY PE",
            "meaning": "Buyers hitting a wall. Price is about to stall/drop.",
        }
    if at_sup and pe_ok and pe_buy and pe_wall:
        return {
            "signal": "SELLING_ABSORPTION",
            "side_hint": "CE",
            "label": "Selling absorption at support",
            "move": "BUY CE",
            "meaning": "Sellers hitting a wall. Price is about to bounce.",
        }
    if ce_ok and pe_ok and bool(ce.get("stacked_buy")) and bool(pe.get("stacked_sell")):
        return {
            "signal": "STACKED_BUYING",
            "side_hint": "CE",
            "label": "Stacked buying imbalance",
            "move": "BUY CE",
            "meaning": "Aggressive CE bids vs PE offers — breakout pressure.",
        }
    if ce_ok and pe_ok and bool(pe.get("stacked_buy")) and bool(ce.get("stacked_sell")):
        return {
            "signal": "STACKED_SELLING",
            "side_hint": "PE",
            "label": "Stacked selling imbalance",
            "move": "BUY PE",
            "meaning": "Aggressive PE bids vs CE offers — breakdown pressure.",
        }
    if ce_ok and bool(ce.get("stacked_buy")) and not pe_buy:
        return {
            "signal": "STACKED_BUYING",
            "side_hint": "CE",
            "label": "Stacked buying imbalance",
            "move": "BUY CE",
            "meaning": "Stacked bid imbalance on CE book.",
        }
    if pe_ok and bool(pe.get("stacked_buy")) and not ce_buy:
        return {
            "signal": "STACKED_SELLING",
            "side_hint": "PE",
            "label": "Stacked selling imbalance",
            "move": "BUY PE",
            "meaning": "Stacked bid imbalance on PE book.",
        }
    if ce_ok and ce_buy and not pe_buy:
        return {
            "signal": "CE_BID_PRESSURE",
            "side_hint": "CE",
            "label": "CE bid pressure",
            "move": "WATCH CE",
            "meaning": "ATM CE book leaning bid.",
        }
    if pe_ok and pe_buy and not ce_buy:
        return {
            "signal": "PE_BID_PRESSURE",
            "side_hint": "PE",
            "label": "PE bid pressure",
            "move": "WATCH PE",
            "meaning": "ATM PE book leaning bid.",
        }
    if ce_ok or pe_ok:
        return {
            "signal": "NEUTRAL",
            "side_hint": "",
            "label": "Book balanced",
            "move": "",
            "meaning": "No stacked imbalance or absorption at a key level.",
        }
    return {
        "signal": "NO_DEPTH",
        "side_hint": "",
        "label": "OI walls only",
        "move": "",
        "meaning": "Waiting for ATM option depth. Index liquidity uses strike OI.",
    }


def build_order_flow(
    *,
    extractor: Any = None,
    oc_data: Optional[Dict[str, Any]] = None,
    spot: float = 0.0,
    symbol: str = "",
    futures_ctx: Optional[Dict[str, Any]] = None,
    ce_contract: Optional[Dict[str, Any]] = None,
    pe_contract: Optional[Dict[str, Any]] = None,
    blocks: Optional[List[Dict[str, Any]]] = None,
    strike_round: float = 100.0,
) -> Dict[str, Any]:
    oc_data = oc_data or {}
    futures_ctx = futures_ctx or {}
    ce_contract = ce_contract or {}
    pe_contract = pe_contract or {}
    ce_strike = _num(ce_contract.get("strike"))
    pe_strike = _num(pe_contract.get("strike"))
    ce_sid = _sec_id(_leg(_strike_row(oc_data, ce_strike), "CE")) if ce_strike else ""
    pe_sid = _sec_id(_leg(_strike_row(oc_data, pe_strike), "PE")) if pe_strike else ""
    fut_sid = str(futures_ctx.get("security_id") or "")

    ce_hist = extractor.book_history(ce_sid) if extractor and ce_sid and hasattr(extractor, "book_history") else []
    pe_hist = extractor.book_history(pe_sid) if extractor and pe_sid and hasattr(extractor, "book_history") else []
    fut_hist = extractor.book_history(fut_sid) if extractor and fut_sid and hasattr(extractor, "book_history") else []
    ce_feat = features_from_history(ce_hist)
    pe_feat = features_from_history(pe_hist)
    fut_feat = features_from_history(fut_hist)
    support, resistance = _nearest_ob_levels(blocks or [], _num(spot))

    basis = futures_ctx.get("basis")
    fut_liq = (
        futures_liquidity_on_index(
            fut_hist,
            basis=float(basis),
            spot=_num(spot),
            symbol=symbol,
            strike_round=strike_round,
        )
        if fut_feat.get("available") and basis is not None
        else []
    )
    oi_liq = index_liquidity_from_oi(oc_data, spot, strike_round=strike_round)

    classified: Dict[str, Any]
    if fut_feat.get("available"):
        classified = classify_flow_from_futures(
            fut_feat, spot=_num(spot), support=support, resistance=resistance
        ) or {}
    else:
        classified = classify_flow(
            ce=ce_feat,
            pe=pe_feat,
            spot=_num(spot),
            support=support,
            resistance=resistance,
        )

    has_fut_book = bool(fut_feat.get("available") and fut_liq)
    has_opt_book = bool(ce_feat.get("available") or pe_feat.get("available"))
    has_oi = bool(oi_liq)
    active_source = "fut_book" if fut_liq else "oi"
    index_liquidity = _stable_zone_lines(
        symbol=str(symbol or "").upper(),
        source=active_source,
        rows=fut_liq if fut_liq else oi_liq,
    )

    return {
        "available": has_fut_book or has_opt_book or has_oi,
        "has_depth": has_fut_book or has_opt_book,
        "has_futures_book": has_fut_book,
        "active_source": active_source,
        "symbol": str(symbol or "").upper(),
        "ce_strike": ce_strike or None,
        "pe_strike": pe_strike or None,
        "futures": fut_feat,
        "futures_meta": futures_ctx,
        "ce": ce_feat,
        "pe": pe_feat,
        "support": round(support, 2) if support else None,
        "resistance": round(resistance, 2) if resistance else None,
        **(classified or {}),
        "index_liquidity": index_liquidity,
        "oi_liquidity": oi_liq,
        "ce_liquidity": ce_feat.get("clusters") or [],
        "pe_liquidity": pe_feat.get("clusters") or [],
        "ce_large": ce_feat.get("large_orders") or [],
        "pe_large": pe_feat.get("large_orders") or [],
    }
