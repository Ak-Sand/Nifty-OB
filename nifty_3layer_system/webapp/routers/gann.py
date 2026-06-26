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
