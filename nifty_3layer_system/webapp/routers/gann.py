"""
webapp/routers/gann.py
======================
FastAPI APIRouter for all Gann Square of 9 endpoints.
Mounted at prefix /api/gann in app.py.

This module reads from app.py global state (_GANN_SEEDS, _GANN_BREAKEVEN, OPTION_LTP_CACHE)
and computes Gann levels, signals, and option premium snapshots on demand.

State is injected via module-level references imported from app.py after router is included.
To avoid circular imports, we import app state lazily inside each route function via
the state provider functions at the bottom of this file.
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable, Dict, Any, Optional

from fastapi import APIRouter, HTTPException, Query

from gann import calculator, oi_confluence, order_block, signal_engine, breakeven, trade_strategy

router = APIRouter(tags=["Gann"])

# ── State provider slots (set by app.py after import) ──
# These are filled by _register_gann_state() called from app.py startup.
_state: Dict[str, Any] = {}


def _today_str() -> str:
    today_fn = _state.get("today_str")
    if callable(today_fn):
        return str(today_fn())
    return datetime.now().strftime("%Y-%m-%d")


def _is_current_gann_date(value: Optional[str]) -> bool:
    return bool(value) and str(value) == _today_str()


def _candles_for_today(candles: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    today = _today_str()
    session_candles = []
    for candle in candles or []:
        try:
            candle_date = datetime.fromtimestamp(int(candle.get("time", 0))).strftime("%Y-%m-%d")
        except Exception:
            continue
        if candle_date == today:
            session_candles.append(candle)
    return session_candles


def _raise_route_error(exc: Exception, prefix: str) -> None:
    message = str(exc)
    status_code = 401 if "Token expired" in message else 502
    detail = f"{prefix}: {message}" if prefix else message
    raise HTTPException(status_code=status_code, detail=detail)


def _resolve_seed(sym: str, seed_price: Optional[float]) -> tuple[float, Optional[Dict[str, Any]]]:
    if seed_price is not None and seed_price > 0:
        return float(seed_price), None

    seed_data = _state.get("seeds", lambda: {})().get(sym)
    stored_seed = seed_data.get("price") if seed_data else None
    if stored_seed and _is_current_gann_date(seed_data.get("date")):
        return float(stored_seed), seed_data

    try:
        first_session_close = _state.get("first_session_close")
        if callable(first_session_close):
            resolved_seed = first_session_close(sym, 5)
            if resolved_seed:
                return float(resolved_seed), {"price": float(resolved_seed), "date": _today_str()}

        candles, last_close = _state["fetch_candles"](sym, 5, 1)
        today_candles = _candles_for_today(candles)
        if today_candles:
            resolved_seed = float(today_candles[0]["close"])
            return resolved_seed, {"price": resolved_seed, "date": _today_str()}
        return float(last_close), None
    except Exception as e:
        _raise_route_error(e, "Could not get seed price")


def _first_option_close(security_id: str, exchange_segment: str) -> float:
    if not security_id or security_id == "0":
        return 0.0

    df = _state["dhan_client"].get_historical_candles(
        security_id=security_id,
        exchange_segment=exchange_segment,
        instrument="OPTIDX",
        interval=5,
        days=2,
    )
    if df is None or getattr(df, "empty", True):
        return 0.0

    if hasattr(df, "index"):
        try:
            session_df = df[df.index.strftime("%Y-%m-%d") == _today_str()]
            if not session_df.empty:
                df = session_df
        except Exception:
            pass

    try:
        first_close = float(df.iloc[0]["close"])
    except Exception:
        return 0.0
    return first_close if first_close > 0 else 0.0


def _resolve_breakeven(sym: str) -> Optional[Dict[str, Any]]:
    breakeven_store = _state.get("breakeven", lambda: {})()
    existing = breakeven_store.get(sym)
    if existing and _is_current_gann_date(existing.get("date")):
        return existing

    try:
        resolved_seed, seed_data = _resolve_seed(sym, None)
    except HTTPException:
        return None
    if not resolved_seed:
        return None

    expiry_fn = _state.get("expiry_fn")
    oc_cfg = (_state.get("oc_underlying") or {}).get(sym)
    expiry = expiry_fn(sym) if callable(expiry_fn) else None
    if not oc_cfg or not expiry:
        return None

    try:
        raw_oc = _state["dhan_client"].get_option_chain(
            underlying_scrip=oc_cfg["scrip"],
            underlying_seg=oc_cfg["seg"],
            expiry=expiry,
        )
    except Exception as e:
        _raise_route_error(e, "Breakeven option chain fetch failed")

    oc_data = raw_oc.get("data", {}).get("oc", {})
    strike_round = float(oc_cfg.get("strike_round", 100))
    atm_strike = round(float(resolved_seed) / strike_round) * strike_round
    strike_data = _get_oc_strike_data(oc_data, atm_strike)
    ce_data = strike_data.get("ce") or strike_data.get("CE") or {}
    pe_data = strike_data.get("pe") or strike_data.get("PE") or {}
    ce_sec_id = str(ce_data.get("security_id") or "0")
    pe_sec_id = str(pe_data.get("security_id") or "0")

    exchange_segment = "BSE_FNO" if sym == "SENSEX" else "NSE_FNO"
    try:
        ce_ltp = _first_option_close(ce_sec_id, exchange_segment)
        pe_ltp = _first_option_close(pe_sec_id, exchange_segment)
    except Exception as e:
        _raise_route_error(e, "Breakeven premium fetch failed")

    if ce_ltp <= 0 or pe_ltp <= 0:
        return None

    computed = breakeven.compute(
        symbol=sym,
        seed_price=float(resolved_seed),
        ce_ltp=ce_ltp,
        pe_ltp=pe_ltp,
        date=(seed_data or {}).get("date") or _today_str(),
        captured_at=datetime.now().strftime("%H:%M"),
    )
    resolved = {
        "symbol": computed.symbol,
        "atm_strike": computed.atm_strike,
        "ce_ltp": computed.ce_ltp,
        "pe_ltp": computed.pe_ltp,
        "avg_premium": computed.avg_premium,
        "straddle_cost": computed.straddle_cost,
        "upper_breakeven": computed.upper_breakeven,
        "lower_breakeven": computed.lower_breakeven,
        "date": computed.date,
        "captured_at": computed.captured_at,
    }
    breakeven_store[sym] = resolved

    sec_meta = _state.get("sec_meta", lambda: {})()
    ltp_cache = _state.get("ltp_cache", lambda: {})()
    if ce_sec_id and ce_sec_id != "0":
        sec_meta[ce_sec_id] = {"strike": atm_strike, "type": "CE", "symbol": sym}
        ltp_cache.setdefault(ce_sec_id, float(ce_ltp))
    if pe_sec_id and pe_sec_id != "0":
        sec_meta[pe_sec_id] = {"strike": atm_strike, "type": "PE", "symbol": sym}
        ltp_cache.setdefault(pe_sec_id, float(pe_ltp))

    return resolved


def _get_oc_strike_data(oc_data: Dict[str, Any], strike: float) -> Dict[str, Any]:
    for fmt in [f"{strike:.6f}", str(int(strike)), str(strike), f"{strike:.2f}"]:
        if fmt in oc_data:
            return oc_data[fmt]
    return {}


def register_state(
    get_gann_seeds: Callable[[], Dict],
    get_gann_breakeven: Callable[[], Dict],
    get_option_ltp_cache: Callable[[], Dict[str, float]],
    get_oc_sec_id_meta: Callable[[], Dict[str, dict]],
    get_premium_snapshot_fn: Callable[[str], Optional[Dict[str, Any]]],
    get_premium_history_fn: Callable[..., list],
    fetch_candles_fn: Callable,
    fetch_first_session_close_fn: Callable,
    dhan_client_ref,
    oc_underlying: Dict,
    get_nearest_expiry_fn: Callable,
    get_today_str_fn: Callable[[], str],
):
    """Called from app.py startup to wire up shared state."""
    _state["seeds"] = get_gann_seeds
    _state["breakeven"] = get_gann_breakeven
    _state["ltp_cache"] = get_option_ltp_cache
    _state["sec_meta"] = get_oc_sec_id_meta
    _state["premium_snapshot"] = get_premium_snapshot_fn
    _state["premium_history"] = get_premium_history_fn
    _state["fetch_candles"] = fetch_candles_fn
    _state["first_session_close"] = fetch_first_session_close_fn
    _state["dhan_client"] = dhan_client_ref
    _state["oc_underlying"] = oc_underlying
    _state["expiry_fn"] = get_nearest_expiry_fn
    _state["today_str"] = get_today_str_fn


# ─────────────────────────────────────────────────────
# GET /api/gann/levels?symbol=NIFTY
# ─────────────────────────────────────────────────────
@router.get("/levels")
def gann_levels(symbol: str = Query("NIFTY"), seed_price: Optional[float] = Query(None, gt=0)):
    """
    Return Gann Square of 9 levels for today's seed price.
    Seed = first 5-min candle close after 9:15 IST stored in _GANN_SEEDS.
    Falls back to latest 5-min close if seed not yet captured.
    """
    sym = symbol.upper()

    resolved_seed, seed_data = _resolve_seed(sym, seed_price)
    levels = calculator.get_levels(resolved_seed)

    return {
        "symbol": sym,
        "seed_price": resolved_seed,
        "seed_date": seed_data.get("date") if seed_data else None,
        "ring": calculator.get_ring(resolved_seed),
        "levels": [
            {
                "angle": l.angle,
                "price": l.price,
                "direction": l.direction,
                "strength": l.strength,
                "distance": l.distance,
                "distance_pct": l.distance_pct,
            }
            for l in levels
        ],
    }


# ─────────────────────────────────────────────────────
# GET /api/gann/signals?symbol=NIFTY
# ─────────────────────────────────────────────────────
@router.get("/signals")
def gann_signals(
    symbol: str = Query("NIFTY"),
    spot: Optional[float] = Query(None),
    seed_price: Optional[float] = Query(None, gt=0),
    expiry: Optional[str] = Query(None),
):
    """
    Return confluent Gann signals for current spot context.
    Fetches OC data, detects order blocks, and scores Gann levels.
    """
    sym = symbol.upper()

    resolved_seed, _seed_data = _resolve_seed(sym, seed_price)

    # ── Candles for OB detection + current spot ──
    try:
        candles, last_close = _state["fetch_candles"](sym, 5, 5)
    except Exception as e:
        _raise_route_error(e, "Candle fetch failed")

    current_spot = spot if spot else last_close

    # ── Build DataFrame for order block detection ──
    try:
        import pandas as pd
        df = pd.DataFrame(candles)
        df["timestamp"] = pd.to_datetime(df["time"], unit="s")
        df = df.set_index("timestamp")
    except Exception:
        df = None

    # ── Gann levels ──
    levels = calculator.get_levels(resolved_seed)

    # ── Order blocks ──
    obs = order_block.detect(df, current_spot) if df is not None else []

    # ── OI confluence ──
    oi_scores: Dict = {}
    try:
        oc_cfg = _state["oc_underlying"].get(sym)
        expiry_to_use = expiry or _state["expiry_fn"](sym)
        if oc_cfg and expiry_to_use:
            raw_oc = _state["dhan_client"].get_option_chain(
                underlying_scrip=oc_cfg["scrip"],
                underlying_seg=oc_cfg["seg"],
                expiry=expiry_to_use,
            )
            oc_data = raw_oc.get("data", {}).get("oc", {})
            oi_scores = oi_confluence.score_levels(levels, oc_data, current_spot)
    except Exception:
        pass  # OI confluence is best-effort

    # ── Signals ──
    sigs = signal_engine.generate(sym, current_spot, levels, oi_scores, obs)

    return {
        "symbol": sym,
        "spot": current_spot,
        "seed_price": resolved_seed,
        "signals": [
            {
                "direction": s.direction,
                "gann_level": s.gann_level,
                "sl": s.sl,
                "target": s.target,
                "angle": s.angle,
                "strength": s.strength,
                "oi_score": s.oi_score,
                "ob_score": s.ob_score,
                "total_score": s.total_score,
                "confidence": s.confidence,
                "reasons": s.reasons,
            }
            for s in sigs
        ],
    }


# ─────────────────────────────────────────────────────
# GET /api/gann/breakeven?symbol=NIFTY
# ─────────────────────────────────────────────────────
@router.get("/breakeven")
def gann_breakeven(symbol: str = Query("NIFTY")):
    """
    Return ATM straddle breakeven data captured at 9:20 IST from first 5-min candle.
    """
    sym = symbol.upper()
    be_data = _resolve_breakeven(sym)
    if not be_data:
        raise HTTPException(status_code=404, detail=f"No breakeven data yet for {sym} today")
    return be_data


# ─────────────────────────────────────────────────────
# GET /api/gann/premium-chart?symbol=NIFTY
# ─────────────────────────────────────────────────────
@router.get("/premium-chart")
def gann_premium_chart(symbol: str = Query("NIFTY")):
    """
    Return current ATM CE + ATM PE LTP plus persisted intraday history.
    Also returns breakeven reference lines.
    """
    sym = symbol.upper()
    be_data = _resolve_breakeven(sym)
    if not be_data:
        raise HTTPException(status_code=404, detail=f"No breakeven data for {sym}")

    snapshot_fn = _state.get("premium_snapshot")
    if not snapshot_fn:
        raise HTTPException(status_code=503, detail="Gann premium snapshot not available")

    snapshot = snapshot_fn(sym)
    if not snapshot or not _is_current_gann_date(snapshot.get("date")):
        snapshot = {
            "symbol": sym,
            "date": be_data.get("date"),
            "atm_strike": be_data.get("atm_strike"),
            "ce_ltp": be_data.get("ce_ltp"),
            "pe_ltp": be_data.get("pe_ltp"),
            "avg_premium": be_data.get("avg_premium"),
            "upper_breakeven": be_data.get("upper_breakeven"),
            "lower_breakeven": be_data.get("lower_breakeven"),
            "straddle_cost": be_data.get("straddle_cost"),
        }
    else:
        if not snapshot.get("ce_ltp") and be_data.get("ce_ltp"):
            snapshot["ce_ltp"] = be_data.get("ce_ltp")
        if not snapshot.get("pe_ltp") and be_data.get("pe_ltp"):
            snapshot["pe_ltp"] = be_data.get("pe_ltp")

    history = _state.get("premium_history", lambda *_args, **_kwargs: [])(
        sym,
        trade_date=snapshot.get("date"),
        limit=240,
    )

    return {
        "symbol": sym,
        "atm_strike": snapshot.get("atm_strike"),
        "ce_ltp": snapshot.get("ce_ltp"),
        "pe_ltp": snapshot.get("pe_ltp"),
        "avg_premium": snapshot.get("avg_premium"),
        "upper_breakeven": snapshot.get("upper_breakeven"),
        "lower_breakeven": snapshot.get("lower_breakeven"),
        "straddle_cost": snapshot.get("straddle_cost"),
        "history": history,
    }


# ─────────────────────────────────────────────────────
# GET /api/gann/seed?symbol=NIFTY
# ─────────────────────────────────────────────────────
@router.get("/seed")
def gann_seed(symbol: str = Query("NIFTY")):
    """Return the current day's Gann seed price (first 5-min close)."""
    sym = symbol.upper()
    try:
        resolved_seed, seed_data = _resolve_seed(sym, None)
    except HTTPException:
        resolved_seed, seed_data = 0.0, None

    if not resolved_seed:
        return {"symbol": sym, "seed": None, "message": "Not captured yet — captured at 9:20 IST"}
    return {
        "symbol": sym,
        "seed": {
            "price": resolved_seed,
            "date": seed_data.get("date") if seed_data else _today_str(),
        },
    }


@router.get("/order-blocks")
def gann_order_blocks(
    symbol: str = Query("NIFTY"),
    ce_short_chg_pct: Optional[float] = Query(None),
    pe_short_chg_pct: Optional[float] = Query(None),
):
    """
    Order blocks for MMM index chart: fresh + nearby/strong mitigated zones,
    each enriched with OI-at-zone status and expected-move hint.
    """
    sym = symbol.upper()
    try:
        # 10 sessions of 5m history — OB zones often sit a few days back
        candles, last_close = _state["fetch_candles"](sym, 5, 10)
    except Exception as e:
        _raise_route_error(e, "Candle fetch failed")

    current_spot = float(last_close or 0.0)
    try:
        import pandas as pd
        df = pd.DataFrame(candles)
        if df.empty:
            return {"symbol": sym, "spot": current_spot, "blocks": [], "bias": "neutral"}
        df["timestamp"] = pd.to_datetime(df["time"], unit="s")
        df = df.set_index("timestamp")
    except Exception:
        return {"symbol": sym, "spot": current_spot, "blocks": [], "bias": "neutral"}

    if current_spot <= 0:
        current_spot = float(df["close"].iloc[-1])

    oc_data = {}
    try:
        oc_cfg = (_state.get("oc_underlying") or {}).get(sym)
        expiry_fn = _state.get("expiry_fn")
        expiry = expiry_fn(sym) if callable(expiry_fn) else None
        dhan_client = _state.get("dhan_client")
        if oc_cfg and expiry and dhan_client:
            raw_oc = dhan_client.get_option_chain(
                underlying_scrip=oc_cfg["scrip"],
                underlying_seg=oc_cfg["seg"],
                expiry=expiry,
            )
            current_spot = float(raw_oc.get("data", {}).get("last_price") or current_spot or 0.0)
            oc_data = raw_oc.get("data", {}).get("oc", {}) or {}
    except Exception:
        pass

    blocks_raw = order_block.detect_for_chart(df, current_spot)
    serialized = []
    for ob in blocks_raw:
        mid = (ob.zone_high + ob.zone_low) / 2.0
        oi = order_block.zone_oi_status(oc_data, mid)
        serialized.append(order_block.serialize_ob(ob, current_spot, oi))

    serialized.sort(key=lambda row: (not row.get("in_zone"), not row.get("fresh"), -float(row.get("strength") or 0)))

    # Scalp decision: nearby Gann/BE + OI lean -> named strike + premium plan
    gann_level_rows = []
    be_data = None
    expiry = None
    try:
        resolved_seed, _ = _resolve_seed(sym, None)
        if resolved_seed:
            gann_level_rows = [
                {
                    "angle": l.angle,
                    "price": l.price,
                    "direction": l.direction,
                    "distance": abs(current_spot - l.price),
                }
                for l in calculator.get_levels(resolved_seed)
            ]
    except Exception:
        pass
    try:
        be_data = _resolve_breakeven(sym) or {}
    except Exception:
        be_data = {}
    try:
        expiry_fn = _state.get("expiry_fn")
        expiry = expiry_fn(sym) if callable(expiry_fn) else None
    except Exception:
        expiry = None

    from gann import scalp_journal
    scalp_journal.init_scalp_offer_journal()
    weights = scalp_journal.load_adaptive_weights(sym)
    strike_round = 100.0
    try:
        strike_round = float(((_state.get("oc_underlying") or {}).get(sym) or {}).get("strike_round") or 100)
        # Gann path standardizes to 100 for all index scalp offers
        if sym in ("NIFTY", "SENSEX", "BANKNIFTY"):
            strike_round = 100.0
    except Exception:
        strike_round = 100.0

    prefer_itm = bool(weights.get("prefer_itm"))
    # Prefer fresh strikes — exclude strikes already suggested today (EoD dedupe)
    ce_exclude, pe_exclude = [], []
    try:
        atm_guess = round(current_spot / strike_round) * strike_round if current_spot > 0 else 0
        for i in range(-4, 5):
            sk = atm_guess + i * strike_round
            if sk > 0 and scalp_journal.is_strike_offered_today(sym, "CE", sk):
                ce_exclude.append(sk)
            if sk > 0 and scalp_journal.is_strike_offered_today(sym, "PE", sk):
                pe_exclude.append(sk)
    except Exception:
        ce_exclude, pe_exclude = [], []

    ce_contract = scalp_journal.resolve_scalp_contract(
        spot=current_spot,
        side="CE",
        oc_data=oc_data,
        strike_round=strike_round,
        prefer_itm=prefer_itm,
        fallback_ltp=float((be_data or {}).get("ce_ltp") or 0),
        symbol=sym,
        exclude_strikes=ce_exclude,
    )
    pe_contract = scalp_journal.resolve_scalp_contract(
        spot=current_spot,
        side="PE",
        oc_data=oc_data,
        strike_round=strike_round,
        prefer_itm=prefer_itm,
        fallback_ltp=float((be_data or {}).get("pe_ltp") or 0),
        symbol=sym,
        exclude_strikes=pe_exclude,
    )
    ce_contract["expiry"] = expiry or ""
    pe_contract["expiry"] = expiry or ""
    be_enriched = dict(be_data or {})
    if ce_contract.get("ltp"):
        be_enriched["ce_ltp"] = ce_contract["ltp"]
    if pe_contract.get("ltp"):
        be_enriched["pe_ltp"] = pe_contract["ltp"]
    be_enriched["atm_strike"] = ce_contract.get("atm") or pe_contract.get("atm") or be_enriched.get("atm_strike")
    # Preserve session premium seeds for momentum vs live LTP
    be_enriched["seed_ce_ltp"] = float((be_data or {}).get("ce_ltp") or 0)
    be_enriched["seed_pe_ltp"] = float((be_data or {}).get("pe_ltp") or 0)

    # Realistic market regime inputs (day trend vs PREV CLOSE + OI + premium momentum)
    market_ctx = {"day_change_pct": None, "session_change_pct": None, "total_ce_oi": 0.0, "total_pe_oi": 0.0, "pcr": None}
    try:
        # Official day% = vs previous session close (matches header), not Gann seed
        import pandas as pd
        if len(df) >= 2:
            day_col = df.index.date if hasattr(df.index, "date") else pd.to_datetime(df.index).date
            daily_close = df.groupby(day_col)["close"].last()
            if len(daily_close) >= 2:
                prev_close = float(daily_close.iloc[-2])
                if prev_close > 0 and current_spot > 0:
                    market_ctx["day_change_pct"] = round((current_spot - prev_close) / prev_close * 100.0, 3)
                    market_ctx["prev_close"] = round(prev_close, 2)
    except Exception:
        pass
    try:
        seed_px = float((be_data or {}).get("seed_price") or 0)
        if seed_px <= 0:
            try:
                seed_px = float(_resolve_seed(sym, None)[0] or 0)
            except Exception:
                seed_px = 0.0
        if seed_px > 0 and current_spot > 0:
            market_ctx["session_change_pct"] = round((current_spot - seed_px) / seed_px * 100.0, 3)
            # Fallback only if prev-close day% missing
            if market_ctx.get("day_change_pct") is None:
                market_ctx["day_change_pct"] = market_ctx["session_change_pct"]
    except Exception:
        pass
    try:
        tot_ce = tot_pe = 0.0
        for _k, row in (oc_data or {}).items():
            ce = (row or {}).get("ce") or (row or {}).get("CE") or {}
            pe = (row or {}).get("pe") or (row or {}).get("PE") or {}
            tot_ce += float(ce.get("oi") or 0)
            tot_pe += float(pe.get("oi") or 0)
        market_ctx["total_ce_oi"] = tot_ce
        market_ctx["total_pe_oi"] = tot_pe
        if tot_ce > 0:
            market_ctx["pcr"] = round(tot_pe / tot_ce, 3)
        seed_ce = float(be_enriched.get("seed_ce_ltp") or 0)
        seed_pe = float(be_enriched.get("seed_pe_ltp") or 0)
        live_ce = float(be_enriched.get("ce_ltp") or 0)
        live_pe = float(be_enriched.get("pe_ltp") or 0)
        if seed_ce > 0 and live_ce > 0:
            market_ctx["ce_premium_chg_pct"] = round((live_ce - seed_ce) / seed_ce * 100.0, 2)
        if seed_pe > 0 and live_pe > 0:
            market_ctx["pe_premium_chg_pct"] = round((live_pe - seed_pe) / seed_pe * 100.0, 2)
        # Live short-term premium expansion from MMM option charts (last few bars)
        if ce_short_chg_pct is not None:
            market_ctx["ce_short_chg_pct"] = float(ce_short_chg_pct)
        if pe_short_chg_pct is not None:
            market_ctx["pe_short_chg_pct"] = float(pe_short_chg_pct)
    except Exception:
        pass

    decision = order_block.build_trade_decision(
        serialized,
        current_spot,
        gann_levels=gann_level_rows,
        breakeven=be_enriched,
        contract={
            "contracts": {"CE": ce_contract, "PE": pe_contract},
            "expiry": expiry or "",
            "market": market_ctx,
        },
        adaptive=weights,
        symbol=sym,
    )

    # EoD strike dedupe: never keep BUY/PREPARE on a strike already offered today
    try:
        from gann.intelligent_suggestion import apply_eod_strike_dedupe
        plan = (decision or {}).get("premium_plan") or {}
        side = str(plan.get("side") or "").upper()
        strike = float(plan.get("strike") or 0)
        if side in ("CE", "PE") and strike > 0:
            already = scalp_journal.is_strike_offered_today(sym, side, strike)
            decision = apply_eod_strike_dedupe(decision, symbol=sym, already_offered=already)
    except Exception:
        pass

    try:
        scalp_journal.journal_scalp_offer(sym, decision, expiry=expiry)
    except Exception:
        pass

    # Attach intelligent strike metadata for UI/debug
    try:
        if isinstance(decision, dict):
            decision["intelligence"] = {
                "ce_contract": {
                    "strike": ce_contract.get("strike"),
                    "ltp": ce_contract.get("ltp"),
                    "gann_center": ce_contract.get("gann_center"),
                    "gann_high": ce_contract.get("gann_high"),
                    "upside_pts": ce_contract.get("upside_pts"),
                    "in_gann_range": ce_contract.get("in_gann_range"),
                    "reason": ce_contract.get("reason"),
                },
                "pe_contract": {
                    "strike": pe_contract.get("strike"),
                    "ltp": pe_contract.get("ltp"),
                    "gann_center": pe_contract.get("gann_center"),
                    "gann_high": pe_contract.get("gann_high"),
                    "upside_pts": pe_contract.get("upside_pts"),
                    "in_gann_range": pe_contract.get("in_gann_range"),
                    "reason": pe_contract.get("reason"),
                },
                "excluded_today": {"CE": ce_exclude, "PE": pe_exclude},
            }
    except Exception:
        pass

    return {
        "symbol": sym,
        "spot": current_spot,
        "bias": (decision or {}).get("bias") or order_block.ob_bias(blocks_raw),
        "market": market_ctx,
        "decision": decision,
        "blocks": serialized,
        "adaptive": {
            "samples": weights.get("samples"),
            "win_rate": weights.get("win_rate"),
            "avg_pnl": weights.get("avg_pnl"),
            "updated_at": weights.get("updated_at"),
            "symbol": weights.get("symbol"),
            "scalp_label": weights.get("scalp_label"),
            "premium_t1": weights.get("premium_t1"),
            "premium_t2": weights.get("premium_t2"),
        },
        "counts": {
            "fresh": sum(1 for b in serialized if b.get("fresh")),
            "huge_mitigated": sum(1 for b in serialized if (not b.get("fresh")) and b.get("huge")),
            "total": len(serialized),
        },
    }


@router.get("/trade-debug")
def gann_trade_debug(symbol: str = Query("NIFTY")):
    sym = symbol.upper()

    try:
        resolved_seed, seed_data = _resolve_seed(sym, None)
    except HTTPException:
        resolved_seed, seed_data = 0.0, None

    be_data = _resolve_breakeven(sym)
    seed_date = seed_data.get("date") if seed_data else _today_str()
    if not resolved_seed or not _is_current_gann_date(seed_date) or not be_data or not _is_current_gann_date(be_data.get("date")):
        return {
            "symbol": sym,
            "status": "SEED PENDING",
            "headline": "Waiting for 9:20 session anchors",
            "detail": "Index and premium first-5m seeds are not ready for the current session yet.",
            "best_setup": None,
            "setups": [],
        }

    try:
        candles, last_close = _state["fetch_candles"](sym, 5, 5)
    except Exception as e:
        _raise_route_error(e, "Candle fetch failed")

    current_spot = float(last_close or 0.0)
    try:
        import pandas as pd
        df = pd.DataFrame(candles)
        df["timestamp"] = pd.to_datetime(df["time"], unit="s")
        df = df.set_index("timestamp")
    except Exception:
        df = None

    oc_data = {}
    try:
        oc_cfg = _state["oc_underlying"].get(sym)
        expiry_to_use = _state["expiry_fn"](sym)
        if oc_cfg and expiry_to_use:
            raw_oc = _state["dhan_client"].get_option_chain(
                underlying_scrip=oc_cfg["scrip"],
                underlying_seg=oc_cfg["seg"],
                expiry=expiry_to_use,
            )
            current_spot = float(raw_oc.get("data", {}).get("last_price") or current_spot or 0.0)
            oc_data = raw_oc.get("data", {}).get("oc", {})
    except Exception:
        pass

    levels = calculator.get_levels(float(resolved_seed or seed_data.get("price") or 0.0))
    obs = order_block.detect(df, current_spot) if df is not None and current_spot > 0 else []
    snapshot_fn = _state.get("premium_snapshot")
    snapshot = snapshot_fn(sym) if callable(snapshot_fn) else None
    history_fn = _state.get("premium_history", lambda *_args, **_kwargs: [])
    premium_history = history_fn(sym, trade_date=be_data.get("date"), limit=20)
    ce_ltp = float((snapshot or {}).get("ce_ltp") or be_data.get("ce_ltp") or 0.0)
    pe_ltp = float((snapshot or {}).get("pe_ltp") or be_data.get("pe_ltp") or 0.0)

    setups = trade_strategy.inspect_trade_setups(
        symbol=sym,
        spot=current_spot,
        index_levels=levels,
        oc_data=oc_data,
        order_blocks=obs,
        ce_seed=float(be_data.get("ce_ltp") or 0.0),
        pe_seed=float(be_data.get("pe_ltp") or 0.0),
        ce_ltp=ce_ltp,
        pe_ltp=pe_ltp,
        premium_history=premium_history,
    )
    best_setup = max(
        setups,
        key=lambda item: (int(bool(item.get("checks", {}).get("ready"))), int(item.get("score", 0))),
        default=None,
    )
    status = "READY" if best_setup and best_setup.get("checks", {}).get("ready") else "NO TRADE"

    return {
        "symbol": sym,
        "status": status,
        "headline": best_setup.get("headline") if best_setup else "No setup yet",
        "detail": best_setup.get("detail") if best_setup else "No trade context available.",
        "spot": current_spot,
        "best_setup": best_setup,
        "setups": setups,
    }


# ─────────────────────────────────────────────────────
# GET /api/gann/option-candles?symbol=NIFTY&expiry=2025-04-24&strike=24000&otype=CE&interval=5
# ─────────────────────────────────────────────────────
@router.get("/option-candles")
def gann_option_candles(
    symbol: str = Query("NIFTY"),
    expiry: str = Query(...),
    strike: float = Query(...),
    otype: str = Query("CE"),
    interval: int = Query(5, ge=1, le=60),
):
    """
    Fetch historical OHLCV candles for a specific option strike/type.
    Looks up security_id from the option chain, then calls Dhan historical API.
    """
    import pandas as pd
    sym = symbol.upper()
    oc_underlying = _state.get("oc_underlying") or {}
    dhan_client = _state.get("dhan_client")
    if not dhan_client:
        raise HTTPException(status_code=503, detail="Dhan client not available")

    oc_cfg = oc_underlying.get(sym)
    if not oc_cfg:
        raise HTTPException(status_code=400, detail=f"Unknown symbol: {sym}")

    try:
        raw = dhan_client.get_option_chain(
            underlying_scrip=oc_cfg["scrip"],
            underlying_seg=oc_cfg["seg"],
            expiry=expiry,
        )
    except Exception as e:
        _raise_route_error(e, "Option chain fetch failed")

    oc_data = raw.get("data", {}).get("oc", {})
    strike_data = _get_oc_strike_data(oc_data, strike)
    side_key = otype.strip().lower()
    side_data = strike_data.get(side_key) or strike_data.get(otype.upper(), {})
    security_id = str(side_data.get("security_id", ""))
    if not security_id or security_id == "0":
        raise HTTPException(status_code=404, detail=f"security_id not found for {sym} {strike} {otype}")

    try:
        exchange_segment = "BSE_FNO" if sym == "SENSEX" else "NSE_FNO"
        df = dhan_client.get_historical_candles(
            security_id=security_id,
            exchange_segment=exchange_segment,
            instrument="OPTIDX",
            interval=interval,
            days=2,
        )
    except Exception as e:
        _raise_route_error(e, "Option candle fetch failed")

    if df is None or (hasattr(df, "empty") and df.empty):
        return {"symbol": sym, "strike": strike, "otype": otype, "candles": []}

    if isinstance(getattr(df, "index", None), pd.DatetimeIndex):
        session_df = df[df.index.strftime("%Y-%m-%d") == _today_str()]
        if not session_df.empty:
            df = session_df

    df = df.copy()
    df.reset_index(inplace=True)
    if "timestamp" not in df.columns:
        df["timestamp"] = pd.to_datetime(df.get("index", pd.Series()), errors="coerce")
    df["time"] = df["timestamp"].apply(lambda x: int(x.timestamp()))

    candles = [
        {
            "time": int(r["time"]),
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
        }
        for r in df[["time", "open", "high", "low", "close"]].to_dict(orient="records")
    ]
    return {"symbol": sym, "strike": strike, "otype": otype, "interval": interval, "candles": candles}
