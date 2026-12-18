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

from datetime import datetime, timedelta
import time
from typing import Callable, Dict, Any, Optional

from fastapi import APIRouter, HTTPException, Query

from gann import calculator, oi_confluence, order_block, signal_engine, breakeven, trade_strategy
from gann.cpr import calculate_cpr, cpr_from_rows
from gann.trade_intelligence import evaluate_trade_intelligence, premium_tape

router = APIRouter(tags=["Gann"])

# ── State provider slots (set by app.py after import) ──
# These are filled by _register_gann_state() called from app.py startup.
_state: Dict[str, Any] = {}
_ML_VOTE_CACHE: Dict[str, Dict[str, Any]] = {}


def _install_square_scalp_1m_fetcher() -> None:
    """Wire Dhan 1m option OHLCV (with volume) into square_scalp cache."""
    try:
        from gann import square_scalp
    except Exception:
        return
    if getattr(_install_square_scalp_1m_fetcher, "_done", False):
        return

    def _fetch(symbol, strike, side, limit=120):
        import pandas as pd

        sym = str(symbol or "").upper()
        otype = str(side or "CE").upper()
        dhan_client = _state.get("dhan_client")
        if not dhan_client:
            return []
        oc_underlying = _state.get("oc_underlying") or {}
        oc_cfg = oc_underlying.get(sym)
        # Prefer live OC cache from last order-blocks / chain snapshot
        oc_data = None
        last_map = _state.get("last_oc_data") if isinstance(_state.get("last_oc_data"), dict) else {}
        oc_data = last_map.get(sym)
        get_oc = _state.get("get_oc_data")
        if (not isinstance(oc_data, dict) or not oc_data) and callable(get_oc):
            try:
                oc_data = get_oc(sym)
            except Exception:
                oc_data = None
        if not isinstance(oc_data, dict) or not oc_data:
            return []
        _ = oc_cfg  # reserved for future chain refresh
        strike_data = _get_oc_strike_data(oc_data, float(strike))
        side_key = otype.lower()
        side_data = strike_data.get(side_key) or strike_data.get(otype) or {}
        security_id = str(side_data.get("security_id") or "")
        if not security_id or security_id == "0":
            return []
        exchange_segment = "BSE_FNO" if sym == "SENSEX" else "NSE_FNO"
        df = dhan_client.get_historical_candles(
            security_id=security_id,
            exchange_segment=exchange_segment,
            instrument="OPTIDX",
            interval=1,
            days=1,
        )
        if df is None or (hasattr(df, "empty") and df.empty):
            return []
        df = df.copy()
        if isinstance(getattr(df, "index", None), pd.DatetimeIndex):
            df = df.reset_index()
        if "timestamp" not in df.columns:
            df["timestamp"] = pd.to_datetime(df.get("index", df.index), errors="coerce")
        df["time"] = pd.to_datetime(df["timestamp"], errors="coerce").astype("int64") // 10**9
        out = []
        for r in df.tail(int(limit or 120)).to_dict(orient="records"):
            try:
                vol = r.get("volume")
                if vol is None:
                    vol = r.get("Volume")
                out.append({
                    "time": int(r["time"]),
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                    "volume": float(vol or 0),
                })
            except Exception:
                continue
        return out

    square_scalp.set_1m_fetcher(_fetch)
    _install_square_scalp_1m_fetcher._done = True  # type: ignore[attr-defined]


def _index_cpr_from_candles(df) -> Dict[str, Any]:
    """Previous completed session CPR plus today's VWAP/opening range context."""
    try:
        import pandas as pd

        if df is None or df.empty:
            return {}
        day_series = pd.Series(df.index.date, index=df.index)
        grouped = df.groupby(day_series).agg(
            {"high": "max", "low": "min", "close": "last", "open": "first"}
        )
        today = datetime.now().date()
        completed = grouped[grouped.index < today]
        if completed.empty:
            return {}
        prev = completed.iloc[-1]
        result = calculate_cpr(prev["high"], prev["low"], prev["close"])
        result["source_date"] = str(completed.index[-1])

        today_df = df[day_series == today]
        if not today_df.empty:
            opening = today_df.iloc[:3]  # 09:15–09:30 on 5m candles
            result["opening_range"] = {
                "high": round(float(opening["high"].max()), 2),
                "low": round(float(opening["low"].min()), 2),
                "complete": len(opening) >= 3,
            }
            if "volume" in today_df.columns:
                volume = today_df["volume"].astype(float).clip(lower=0)
                denom = float(volume.sum())
                if denom > 0:
                    typical = (today_df["high"] + today_df["low"] + today_df["close"]) / 3.0
                    result["vwap"] = round(float((typical * volume).sum() / denom), 2)
        return result
    except Exception:
        return {}


def _weekly_cpr_from_df(df) -> Dict[str, Any]:
    """Weekly CPR proxy from last completed daily sessions in the candle frame."""
    try:
        import pandas as pd
        from gann.cpr_rule_engine import weekly_cpr_from_daily_ohlc

        if df is None or df.empty:
            return {}
        day_series = pd.Series(df.index.date, index=df.index)
        grouped = df.groupby(day_series).agg(
            {"high": "max", "low": "min", "close": "last", "open": "first"}
        )
        today = datetime.now().date()
        completed = grouped[grouped.index < today]
        if completed.empty:
            return {}
        rows = [
            {
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
            }
            for _, r in completed.iterrows()
        ]
        return weekly_cpr_from_daily_ohlc(rows)
    except Exception:
        return {}


def _premium_cpr_for_symbol(symbol: str) -> Dict[str, Any]:
    """CE/PE CPR from the most recent prior session with premium snapshots."""
    history_fn = _state.get("premium_history")
    if not callable(history_fn):
        return {"available": False, "reason": "Premium history provider unavailable"}
    today = datetime.now().date()
    for days_back in range(1, 8):
        date_value = (today - timedelta(days=days_back)).strftime("%Y-%m-%d")
        try:
            rows = history_fn(symbol, date_value, 20000)
        except Exception:
            continue
        if len(rows or []) < 10:
            continue
        ce = cpr_from_rows(rows, "ce")
        pe = cpr_from_rows(rows, "pe")
        if ce.get("available") and pe.get("available"):
            return {"available": True, "source_date": date_value, "ce": ce, "pe": pe}
    return {"available": False, "reason": "No prior-session premium history"}


def _overlay_live_option_prices(oc_data: Dict[str, Any]) -> None:
    """Overlay fresh WS LTPs so the decision does not use a 30s REST cache."""
    ltp_cache = _state.get("ltp_cache", lambda: {})()
    tick_ts = _state.get("tick_ts", lambda: {})()
    now_mono = time.monotonic()
    for row in (oc_data or {}).values():
        for key in ("ce", "CE", "pe", "PE"):
            leg = (row or {}).get(key)
            if not isinstance(leg, dict):
                continue
            sec_id = str(leg.get("security_id") or leg.get("securityId") or "")
            ts = tick_ts.get(sec_id)
            live = ltp_cache.get(sec_id)
            if live is not None and ts is not None and now_mono - float(ts) <= 8.0:
                leg["last_price"] = float(live)
                leg["ltp"] = float(live)
                leg["_live_tick_age"] = round(max(0.0, now_mono - float(ts)), 2)


def _contract_tick_age(contract: Dict[str, Any]) -> Optional[float]:
    sec_id = str((contract or {}).get("security_id") or "")
    tick_ts = _state.get("tick_ts", lambda: {})()
    ts = tick_ts.get(sec_id)
    if ts is None:
        return None
    return round(max(0.0, time.monotonic() - float(ts)), 2)


def _cached_ml_vote(symbol: str, candles: list, oc_data: dict) -> Dict[str, Any]:
    """ML is expensive; refresh its soft vote at most once per minute."""
    cached = _ML_VOTE_CACHE.get(symbol)
    if cached and time.monotonic() - float(cached.get("_ts") or 0) < 60:
        return {key: value for key, value in cached.items() if key != "_ts"}
    vote_fn = _state.get("ml_vote")
    if not callable(vote_fn):
        return {"available": False, "reason": "ML provider unavailable"}
    vote = dict(vote_fn(symbol, candles, oc_data) or {})
    _ML_VOTE_CACHE[symbol] = {**vote, "_ts": time.monotonic()}
    return vote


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
    get_option_tick_ts: Callable[[], Dict[str, float]],
    get_index_quote_fn: Callable[[str], tuple],
    get_oc_sec_id_meta: Callable[[], Dict[str, dict]],
    get_premium_snapshot_fn: Callable[[str], Optional[Dict[str, Any]]],
    get_premium_history_fn: Callable[..., list],
    get_open_position_fn: Callable[[str], Optional[Dict[str, Any]]],
    get_ml_vote_fn: Callable[[str, list, Optional[dict]], Dict[str, Any]],
    get_risk_guard_fn: Callable[[], Dict[str, Any]],
    fetch_candles_fn: Callable,
    fetch_first_session_close_fn: Callable,
    dhan_client_ref,
    oc_underlying: Dict,
    get_nearest_expiry_fn: Callable,
    get_today_str_fn: Callable[[], str],
    get_order_book_fn: Optional[Callable[[], Any]] = None,
    get_futures_context_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    auto_cockpit_buy_fn: Optional[Callable[..., Dict[str, Any]]] = None,
):
    """Called from app.py startup to wire up shared state."""
    _state["seeds"] = get_gann_seeds
    _state["breakeven"] = get_gann_breakeven
    _state["ltp_cache"] = get_option_ltp_cache
    _state["tick_ts"] = get_option_tick_ts
    _state["index_quote"] = get_index_quote_fn
    _state["sec_meta"] = get_oc_sec_id_meta
    _state["premium_snapshot"] = get_premium_snapshot_fn
    _state["premium_history"] = get_premium_history_fn
    _state["open_position"] = get_open_position_fn
    _state["ml_vote"] = get_ml_vote_fn
    _state["risk_guard"] = get_risk_guard_fn
    _state["fetch_candles"] = fetch_candles_fn
    _state["first_session_close"] = fetch_first_session_close_fn
    _state["dhan_client"] = dhan_client_ref
    _state["oc_underlying"] = oc_underlying
    _state["expiry_fn"] = get_nearest_expiry_fn
    _state["today_str"] = get_today_str_fn
    _state["order_book"] = get_order_book_fn
    _state["futures_context"] = get_futures_context_fn
    _state["auto_cockpit_buy"] = auto_cockpit_buy_fn
    try:
        from gann import a_zone as _a_zone

        if callable(fetch_candles_fn):
            _a_zone.set_h1_fetcher(fetch_candles_fn)
    except Exception:
        pass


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
    mode: Optional[str] = Query(None),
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
            _overlay_live_option_prices(oc_data)
            _state.setdefault("last_oc_data", {})[sym] = oc_data
            _install_square_scalp_1m_fetcher()
    except Exception:
        pass

    # Index WS is the freshest spot source.  REST option-chain spot can lag and
    # was a primary reason an old PE thesis survived a visible index reversal.
    index_ltp = index_age = None
    try:
        quote_fn = _state.get("index_quote")
        if callable(quote_fn):
            index_ltp, index_age = quote_fn(sym)
        if index_ltp is not None and index_age is not None and float(index_age) <= 8.0:
            current_spot = float(index_ltp)
    except Exception:
        index_ltp = index_age = None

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
    # NIFTY F&O steps are 50; Sensex/BankNifty 100. Never force 100 on NIFTY —
    # that pulled ATM±5 down to 22100 while spot was ~22600.
    _strike_defaults = {"NIFTY": 50.0, "SENSEX": 100.0, "BANKNIFTY": 100.0}
    strike_round = float(_strike_defaults.get(sym, 50.0))
    try:
        cfg_round = ((_state.get("oc_underlying") or {}).get(sym) or {}).get("strike_round")
        if cfg_round is not None:
            strike_round = float(cfg_round)
    except Exception:
        pass
    if strike_round <= 0:
        strike_round = float(_strike_defaults.get(sym, 50.0))

    prefer_itm = bool(weights.get("prefer_itm"))
    # Same strike may be re-selected whenever it still sits in the Gann range
    # with upside — prior suggestions never blacklist a strike for the day.
    ce_contract = scalp_journal.resolve_scalp_contract(
        spot=current_spot,
        side="CE",
        oc_data=oc_data,
        strike_round=strike_round,
        prefer_itm=prefer_itm,
        fallback_ltp=float((be_data or {}).get("ce_ltp") or 0),
        symbol=sym,
    )
    pe_contract = scalp_journal.resolve_scalp_contract(
        spot=current_spot,
        side="PE",
        oc_data=oc_data,
        strike_round=strike_round,
        prefer_itm=prefer_itm,
        fallback_ltp=float((be_data or {}).get("pe_ltp") or 0),
        symbol=sym,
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

    premium_history = []
    try:
        history_fn = _state.get("premium_history")
        if callable(history_fn):
            premium_history = history_fn(sym, _today_str(), 1200)
    except Exception:
        premium_history = []
    tape_ctx = premium_tape(premium_history)
    index_cpr = _index_cpr_from_candles(df)
    premium_cpr = _premium_cpr_for_symbol(sym)

    # Realistic market regime inputs (day trend vs PREV CLOSE + OI + premium momentum)
    market_ctx = {
        "day_change_pct": None,
        "session_change_pct": None,
        "total_ce_oi": 0.0,
        "total_pe_oi": 0.0,
        "pcr": None,
        "expiry": expiry or "",
        "is_expiry_day": False,
    }
    try:
        from datetime import datetime, timedelta, timezone
        today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
        market_ctx["is_expiry_day"] = bool(expiry and str(expiry)[:10] == today)
    except Exception:
        market_ctx["is_expiry_day"] = False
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
        # Server-owned 3-second tape is independent of the browser timeframe and
        # strike selection.  Browser values remain a backward-compatible fallback.
        if tape_ctx.get("ce_fast_pct") is not None:
            market_ctx["ce_short_chg_pct"] = float(tape_ctx["ce_fast_pct"])
        elif ce_short_chg_pct is not None:
            market_ctx["ce_short_chg_pct"] = float(ce_short_chg_pct)
        if tape_ctx.get("pe_fast_pct") is not None:
            market_ctx["pe_short_chg_pct"] = float(tape_ctx["pe_fast_pct"])
        elif pe_short_chg_pct is not None:
            market_ctx["pe_short_chg_pct"] = float(pe_short_chg_pct)
        market_ctx["premium_tape"] = tape_ctx
        market_ctx["index_cpr"] = index_cpr
    except Exception:
        pass

    regime_ctx: Dict[str, Any] = {}
    try:
        if len(df) >= 30:
            from intelligence.regime_detector import RegimeDetector

            regime_ctx = RegimeDetector().classify(df.copy())
            market_ctx["regime"] = regime_ctx.get("regime")
            market_ctx["adx"] = regime_ctx.get("adx")
    except Exception:
        regime_ctx = {}

    mss_5m: Dict[str, Any] = {}
    mss_15m: Dict[str, Any] = {}
    try:
        import pandas as pd
        from intelligence.market_structure import analyze_market_structure

        mss_5m = analyze_market_structure(df)
        # Skip fresh 15m network fetch here — Dhan timeouts were blocking the
        # live strip. 5m MSS is enough for decision support on this route.
        mss_15m = {}
        market_ctx["mss"] = {
            "5m": mss_5m.get("summary") or {},
            "15m": {},
        }
    except Exception:
        market_ctx["mss"] = {"5m": {}, "15m": {}}

    # Feed CPR/VWAP/opening-range into the existing level selection without
    # replacing any Gann/BE/OB logic.  order_block applies its normal scalp
    # distance window, so only genuinely nearby levels can become triggers.
    for key, label in (
        ("bc", "CPR BC"), ("pivot", "CPR Pivot"), ("tc", "CPR TC"),
        ("s1", "CPR S1"), ("r1", "CPR R1"), ("s2", "CPR S2"), ("r2", "CPR R2"),
        ("vwap", "VWAP"),
    ):
        price = float(index_cpr.get(key) or 0)
        if price > 0:
            gann_level_rows.append({"price": price, "source": label, "distance": abs(current_spot - price)})
    opening_range = index_cpr.get("opening_range") or {}
    for key, label in (("low", "Opening Range Low"), ("high", "Opening Range High")):
        price = float(opening_range.get(key) or 0)
        if price > 0:
            gann_level_rows.append({"price": price, "source": label, "distance": abs(current_spot - price)})

    try:
        from gann.signal_router import route_trade_decision

        decision = route_trade_decision(
            df=df,
            spot=current_spot,
            blocks=serialized,
            gann_levels=gann_level_rows,
            breakeven=be_enriched,
            contract={
                "contracts": {"CE": ce_contract, "PE": pe_contract},
                "expiry": expiry or "",
                "market": market_ctx,
            },
            adaptive=weights,
            symbol=sym,
            market=market_ctx,
            index_cpr=index_cpr,
            premium_cpr=premium_cpr,
            tape=tape_ctx,
            regime=regime_ctx,
        )
    except Exception as route_err:
        import logging
        logging.getLogger(__name__).warning(f"Day engine fallback to Gann-only: {route_err}")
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

    try:
        open_position_fn = _state.get("open_position")
        if callable(open_position_fn):
            try:
                open_position = open_position_fn(sym, mode)
            except TypeError:
                open_position = open_position_fn(sym)
        else:
            open_position = None
    except Exception:
        open_position = None
    try:
        ml_vote = _cached_ml_vote(sym, candles, oc_data)
    except Exception:
        ml_vote = {"available": False, "reason": "ML soft vote failed"}
    freshness = {
        "index_age_seconds": index_age,
        "index_source": "websocket" if index_age is not None and float(index_age) <= 8.0 else "rest/candle",
        "ce_age_seconds": _contract_tick_age(ce_contract),
        "pe_age_seconds": _contract_tick_age(pe_contract),
        "oi_source": "dhan_option_chain",
    }
    decision = evaluate_trade_intelligence(
        symbol=sym,
        decision=decision,
        spot=current_spot,
        market=market_ctx,
        breakeven=be_enriched,
        blocks=serialized,
        tape=tape_ctx,
        freshness=freshness,
        index_cpr=index_cpr,
        premium_cpr=premium_cpr,
        adaptive=weights,
        contracts={"CE": ce_contract, "PE": pe_contract},
        open_position=open_position,
        ml_vote=ml_vote,
        risk_guard=(
            _state["risk_guard"]()
            if callable(_state.get("risk_guard"))
            else {}
        ),
    )

    # Always surface the live decision. Do not journal HOLD/EXIT overlays as
    # fresh BUY/PREPARE offers — that was stamping "HOLD PE" on CE prepares.
    try:
        lifecycle = str((decision or {}).get("lifecycle") or "")
        action = str((decision or {}).get("action") or "").upper()
        if lifecycle not in ("HOLD", "EXIT", "DATA_STALE") and action in (
            "BUY_CE", "BUY_PE", "PREPARE_CE", "PREPARE_PE",
        ):
            scalp_journal.journal_scalp_offer(sym, decision, expiry=expiry)
        scalp_journal.journal_intelligence_event(
            sym,
            decision,
            position_id=(open_position or {}).get("id"),
        )
    except Exception:
        pass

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
                "policy": "same_strike_ok_when_setup_repeats",
            }
    except Exception:
        pass

    chart_overlays = {}
    try:
        from gann.setup_intelligence import build_chart_overlays
        from gann.signal_router import compute_emas

        emas = compute_emas(df)
        be_enriched_for_overlay = be_enriched or be_data or {}
        chart_overlays = build_chart_overlays(
            emas=emas,
            index_cpr=index_cpr or {},
            gann_levels=gann_level_rows,
            breakeven=be_enriched_for_overlay,
            blocks=serialized,
            spot=current_spot,
        )
        if mss_5m.get("available"):
            chart_overlays["structure_markers"] = mss_5m.get("markers") or []
            chart_overlays["mss"] = market_ctx.get("mss") or {}
    except Exception:
        chart_overlays = {}

    order_flow: Dict[str, Any] = {"available": False}
    try:
        from gann.order_flow import build_order_flow

        extractor = _state.get("order_book")
        if callable(extractor):
            extractor = extractor()
        futures_ctx: Dict[str, Any] = {}
        try:
            fut_fn = _state.get("futures_context")
            if callable(fut_fn):
                futures_ctx = fut_fn(sym) or {}
        except Exception:
            futures_ctx = {}
        order_flow = build_order_flow(
            extractor=extractor,
            oc_data=oc_data,
            spot=current_spot,
            symbol=sym,
            futures_ctx=futures_ctx,
            ce_contract=ce_contract,
            pe_contract=pe_contract,
            blocks=serialized,
            strike_round=strike_round,
        )
        if chart_overlays is None:
            chart_overlays = {}
        chart_overlays["index_liquidity"] = order_flow.get("index_liquidity") or []
        chart_overlays["ce_liquidity"] = order_flow.get("ce_liquidity") or []
        chart_overlays["pe_liquidity"] = order_flow.get("pe_liquidity") or []
        chart_overlays["ce_large"] = order_flow.get("ce_large") or []
        chart_overlays["pe_large"] = order_flow.get("pe_large") or []
        chart_overlays["order_flow"] = {
            "signal": order_flow.get("signal"),
            "side_hint": order_flow.get("side_hint"),
            "label": order_flow.get("label"),
            "move": order_flow.get("move"),
            "has_futures_book": order_flow.get("has_futures_book"),
            "meaning": order_flow.get("meaning"),
        }
    except Exception:
        order_flow = {"available": False}

    cpr_rules: Dict[str, Any] = {"available": False}
    mtf_packet: Dict[str, Any] = {"available": False}
    micro_packet: Dict[str, Any] = {"available": False}
    try:
        from gann.cpr_rule_engine import evaluate_cpr_rules
        from gann import micro_trend, mtf_bias
        import pandas as pd

        weekly_cpr = _weekly_cpr_from_df(df)
        today_candles = _candles_for_today(candles)
        # Prefer today's bars for break detection; fall back to recent history
        rule_candles = today_candles if len(today_candles) >= 3 else list(candles or [])[-40:]
        cpr_rules = evaluate_cpr_rules(
            spot=current_spot,
            daily_cpr=index_cpr,
            weekly_cpr=weekly_cpr,
            candles=rule_candles,
            tape=tape_ctx,
            market=market_ctx,
            order_flow=order_flow,
            oi_liquidity=(order_flow or {}).get("oi_liquidity") or [],
        )

        # Daily OHLC rows from 5m frame for week/day CPR pairs
        daily_rows: list = []
        try:
            if df is not None and not df.empty:
                day_series = pd.Series(df.index.date, index=df.index)
                grouped = df.groupby(day_series).agg(
                    {"high": "max", "low": "min", "close": "last", "open": "first"}
                )
                today = datetime.now().date()
                completed = grouped[grouped.index < today]
                daily_rows = [
                    {
                        "high": float(r["high"]),
                        "low": float(r["low"]),
                        "close": float(r["close"]),
                    }
                    for _, r in completed.iterrows()
                ]
        except Exception:
            daily_rows = []

        micro_packet = micro_trend.evaluate_micro_trend(
            candles=list(candles or []),
            tape=tape_ctx,
        )
        mss_15 = ((market_ctx.get("mss") or {}).get("15m") or {})
        mss_5 = ((market_ctx.get("mss") or {}).get("5m") or {})
        session_open_px = 0.0
        if today_candles:
            try:
                session_open_px = float(
                    (today_candles[0] or {}).get("open")
                    or (today_candles[0] or {}).get("close")
                    or 0
                )
            except (TypeError, ValueError):
                session_open_px = 0.0
        if session_open_px <= 0:
            session_open_px = float((be_data or {}).get("seed_price") or 0)
        if isinstance(be_data, dict) and be_data:
            cpr_rules["upper_breakeven"] = be_data.get("upper_breakeven")
            cpr_rules["lower_breakeven"] = be_data.get("lower_breakeven")
            cpr_rules["breakeven"] = be_data
        mtf_packet = mtf_bias.build_mtf_packet(
            spot=current_spot,
            daily_rows=daily_rows,
            daily_cpr=index_cpr,
            candles_5m=list(candles or []),
            oi_liquidity=(order_flow or {}).get("oi_liquidity") or [],
            cpr_rules=cpr_rules,
            micro=micro_packet,
            mss_15m_summary=mss_15 if isinstance(mss_15, dict) else {},
            mss_5m_summary=mss_5 if isinstance(mss_5, dict) else {},
            regime=regime_ctx if isinstance(regime_ctx, dict) else {},
            session_open=session_open_px,
            symbol=sym,
            breakeven=be_data if isinstance(be_data, dict) else None,
        )
        cpr_rules["mtf"] = mtf_packet
        cpr_rules["micro"] = micro_packet
        # CPR desk feeds: daily ATR bars, VWAP, OI/max pain, session range
        cpr_rules["daily_bars"] = list(daily_rows or [])
        try:
            from datetime import datetime as _dt
            from zoneinfo import ZoneInfo
            _ist = ZoneInfo("Asia/Kolkata")
            _now = _dt.now(_ist)
            _open = _now.replace(hour=9, minute=15, second=0, microsecond=0)
            cpr_rules["minutes_since_open"] = max(0.0, (_now - _open).total_seconds() / 60.0)
        except Exception:
            cpr_rules["minutes_since_open"] = 90.0
        try:
            _sh = max(float(c.get("high") or 0) for c in (candles or []) if float(c.get("high") or 0) > 0)
            _sl = min(float(c.get("low") or 0) for c in (candles or []) if float(c.get("low") or 0) > 0)
            if _sh > 0 and _sl > 0:
                cpr_rules["session_high"] = _sh
                cpr_rules["session_low"] = _sl
        except Exception:
            pass
        # Session VWAP from today's candles (typical price × volume)
        try:
            _cum_tpv = 0.0
            _cum_v = 0.0
            for c in (candles or []):
                h, l, cl = float(c.get("high") or 0), float(c.get("low") or 0), float(c.get("close") or 0)
                v = float(c.get("volume") or 0)
                if h <= 0 or l <= 0 or cl <= 0:
                    continue
                tp = (h + l + cl) / 3.0
                if v <= 0:
                    v = 1.0
                _cum_tpv += tp * v
                _cum_v += v
            if _cum_v > 0:
                cpr_rules["vwap"] = round(_cum_tpv / _cum_v, 2)
        except Exception:
            pass
        # Option chain features for OI action + max pain (retry once on failure)
        _ocf = {}
        _dhan = _state.get("dhan_client")
        if _dhan is not None:
            from integrations.option_chain_features import OptionChainFeatures
            _oc_ext = OptionChainFeatures(_dhan)
            for _attempt in range(2):
                try:
                    _ocf = _oc_ext.fetch_features(symbol=sym, spot_price=current_spot) or {}
                    if isinstance(_ocf, dict) and _ocf:
                        break
                except Exception:
                    _ocf = {}
                    if _attempt == 0:
                        time.sleep(0.35)
        if isinstance(_ocf, dict) and _ocf:
            cpr_rules["oc_features"] = _ocf
            cpr_rules["bias"] = {
                "vwap": cpr_rules.get("vwap"),
                "max_pain": _ocf.get("max_pain"),
                "ce_oi_change": _ocf.get("oi_buildup_ce"),
                "pe_oi_change": _ocf.get("oi_buildup_pe"),
                "session_high": cpr_rules.get("session_high"),
                "session_low": cpr_rules.get("session_low"),
                "price_change": float(current_spot or 0) - float(
                    session_open_px or current_spot or 0
                ),
            }
        else:
            # Keep prior bias on packet if OC blip — avoid wiping conviction mid-session
            cpr_rules.setdefault("bias", {"vwap": cpr_rules.get("vwap")})
            cpr_rules["oc_feed_ok"] = False


        if chart_overlays is None:
            chart_overlays = {}
        chart_overlays["cpr_rules"] = {
            "day_type": cpr_rules.get("day_type"),
            "stage": cpr_rules.get("stage"),
            "bias": cpr_rules.get("bias"),
            "event_level": cpr_rules.get("event_level"),
            "entry_zone": cpr_rules.get("entry_zone"),
            "sl": cpr_rules.get("sl"),
            "t1": cpr_rules.get("t1"),
            "t2": cpr_rules.get("t2"),
            "structure": cpr_rules.get("structure"),
            "mtf_regime": (mtf_packet.get("permission") or {}).get("regime"),
            "micro": micro_packet.get("label"),
        }
    except Exception:
        cpr_rules = {"available": False}

    live_signal: Dict[str, Any] = {"available": False}
    try:
        from gann import signal_orchestrator

        bar_time = None
        try:
            if candles:
                bar_time = int((candles[-1] or {}).get("time") or 0) or None
        except (TypeError, ValueError, IndexError):
            bar_time = None
        candles_1m: list = []
        try:
            # Need ≥12×15m ≈ 180 1m bars for EMA12; keep ~1.5 sessions
            candles_1m, _ = _state["fetch_candles"](sym, 1, 2)
            candles_1m = list(candles_1m or [])[-400:]
        except Exception:
            candles_1m = []
        live_signal = signal_orchestrator.evaluate(
            symbol=sym,
            spot=current_spot,
            oc_data=oc_data,
            cpr_rules=cpr_rules,
            decision=decision,
            candles=candles,
            candles_1m=candles_1m,
            strike_round=float(strike_round or 50),
            bar_time=bar_time,
            bar_closed=True,
            has_open_position=bool(open_position),
            open_position=open_position if isinstance(open_position, dict) else None,
            mtf=mtf_packet,
            micro=micro_packet,
            market_regime=regime_ctx if isinstance(regime_ctx, dict) else {},
            order_blocks=blocks_raw if isinstance(blocks_raw, list) else None,
            order_flow=order_flow if isinstance(order_flow, dict) else None,
        )
        if isinstance(live_signal, dict):
            live_signal["feed"] = "LIVE"
            live_signal["mtf"] = mtf_packet
            live_signal["micro"] = micro_packet
            if isinstance(regime_ctx, dict) and regime_ctx:
                from gann.live_confidence import sanitize_market_regime

                live_signal["market_regime"] = sanitize_market_regime(regime_ctx)
            if isinstance(live_signal.get("cockpit"), dict):
                live_signal["cockpit"]["feed"] = "LIVE"
            # A-Zone 1H ladder overlays on index chart
            az = live_signal.get("a_zone") if isinstance(live_signal.get("a_zone"), dict) else {}
            if az:
                if chart_overlays is None:
                    chart_overlays = {}
                try:
                    from gann.a_zone import ladder_chart_overlays as _az_lines

                    _az_overlay_lines = _az_lines(
                        {
                            "zones": (az.get("ladder") or {}).get("zones") or az.get("zones"),
                            "stack": (az.get("ladder") or {}).get("stack") or az.get("stack"),
                            "active_zone": az.get("active_zone"),
                        }
                    )
                except Exception:
                    _az_overlay_lines = az.get("chart_lines") or []
                chart_overlays["a_zone"] = {
                    "stack": (az.get("ladder") or {}).get("stack") or az.get("stack"),
                    "zones": (az.get("ladder") or {}).get("zones") or az.get("zones"),
                    "active_zone": az.get("active_zone"),
                    "support_zone": az.get("support_zone"),
                    "resistance_zone": az.get("resistance_zone"),
                    "h1_trend": az.get("h1_trend"),
                    "phase": az.get("phase"),
                    "lines": _az_overlay_lines,
                }
            _attach_position_advice(
                live_signal,
                decision if isinstance(decision, dict) else None,
                open_position if isinstance(open_position, dict) else None,
            )
            # Cockpit BUY → optional auto 1-lot live entry (env AUTO_LIVE_1LOT=1)
            auto_fn = _state.get("auto_cockpit_buy")
            if callable(auto_fn) and isinstance(live_signal, dict):
                try:
                    live_signal["auto_entry"] = auto_fn(
                        symbol=sym,
                        live_signal=live_signal,
                        oc_data=oc_data,
                        has_open_position=bool(open_position),
                    )
                except Exception as auto_err:
                    import logging
                    logging.getLogger(__name__).warning(f"auto_cockpit_buy failed: {auto_err}")
                    live_signal["auto_entry"] = {"attempted": False, "reason": "error", "error": str(auto_err)}
    except Exception:
        try:
            from gann import signal_orchestrator as _orch

            prev = _orch.get_last_packet(sym)
            if prev:
                live_signal = dict(prev)
                live_signal["feed"] = "STALE"
                live_signal["reason"] = "orchestrator_fallback"
                if isinstance(live_signal.get("cockpit"), dict):
                    live_signal["cockpit"]["feed"] = "STALE"
            else:
                live_signal = {
                    "available": False,
                    "timing": "WAIT",
                    "reason": "orchestrator_error",
                    "feed": "STALE",
                }
        except Exception:
            live_signal = {
                "available": False,
                "timing": "WAIT",
                "reason": "orchestrator_error",
                "feed": "STALE",
            }

    return {
        "symbol": sym,
        "spot": current_spot,
        "bias": (decision or {}).get("bias") or order_block.ob_bias(blocks_raw),
        "market": market_ctx,
        "index_cpr": index_cpr,
        "premium_cpr": premium_cpr,
        "freshness": freshness,
        "decision": decision,
        "blocks": serialized,
        "chart_overlays": chart_overlays,
        "order_flow": order_flow,
        "cpr_rules": cpr_rules,
        "live_signal": live_signal,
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


def _attach_position_advice(
    live_signal: Optional[Dict[str, Any]],
    decision: Optional[Dict[str, Any]],
    open_position: Optional[Dict[str, Any]],
) -> None:
    """Surface HOLD/EXIT from trade_intelligence onto cockpit IN TRADE strip."""
    if not isinstance(live_signal, dict) or not isinstance(open_position, dict):
        return
    ck = live_signal.get("cockpit")
    if not isinstance(ck, dict) or str(ck.get("state") or "").upper() != "IN_TRADE":
        return
    decision = decision if isinstance(decision, dict) else {}
    lifecycle = str(decision.get("lifecycle") or "").upper()
    action = str(decision.get("action") or "").upper()
    if lifecycle not in ("HOLD", "EXIT"):
        if action.startswith("HOLD_"):
            lifecycle = "HOLD"
        elif action.startswith("EXIT_"):
            lifecycle = "EXIT"
        else:
            return
    side = str(
        open_position.get("option_type")
        or open_position.get("side")
        or (action.split("_")[-1] if "_" in action else "")
        or ""
    ).upper()
    if side not in ("CE", "PE"):
        side = ""
    advice = {
        "action": lifecycle,
        "side": side,
        "label": str(decision.get("action_label") or f"{lifecycle} {side}".strip()),
        "headline": str(decision.get("headline") or ""),
    }
    live_signal["position_advice"] = advice
    # Re-project cockpit so advice line is normalized
    try:
        from gann import cockpit_view

        packet = dict(live_signal)
        packet["position_advice"] = advice
        ck2 = cockpit_view.project(
            packet,
            open_position=open_position,
            signal_event=live_signal.get("signal_event"),
            spot=float(live_signal.get("spot") or ck.get("spot") or 0),
            bar_tf=str(ck.get("bar_tf") or "1M"),
            clock=ck.get("clock"),
            position_advice=advice,
        )
        if isinstance(ck2, dict):
            live_signal["cockpit"] = ck2
            if live_signal.get("feed"):
                live_signal["cockpit"]["feed"] = live_signal["feed"]
    except Exception:
        ck["position_advice"] = advice


@router.get("/setup-engine")
def get_setup_engine():
    """Current pluggable setup engine (gann_square | pricing_native)."""
    from gann import engines as setup_engines

    return setup_engines.engine_status()


@router.post("/setup-engine")
def post_setup_engine(engine: str = Query(..., description="gann_square | pricing_native")):
    """Set runtime engine override from UI (does not rewrite .env)."""
    from gann import engines as setup_engines
    from gann import signal_orchestrator

    try:
        active = setup_engines.set_active_engine(engine)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Drop sticky BUY from the previous engine so Gann E→T cannot linger
    try:
        signal_orchestrator.clear_sticky_signals_all()
    except Exception:
        pass
    out = setup_engines.engine_status()
    out["active"] = active
    out["ok"] = True
    out["cleared_sticky"] = True
    return out


@router.get("/live-signal")
def gann_live_signal(symbol: str = Query("NIFTY")):
    """Fast read of last orchestrator packet (strip keepalive)."""
    from gann import signal_orchestrator

    sym = symbol.upper()
    pkt = signal_orchestrator.get_last_packet(sym)
    if not pkt:
        return {"available": False, "symbol": sym, "timing": "WAIT", "feed": "STALE", "reason": "no_packet"}
    out = dict(pkt)
    out["feed"] = out.get("feed") or "STALE"
    out["symbol"] = sym
    return out


@router.get("/intelligence-calibration")
def gann_intelligence_calibration(symbol: Optional[str] = Query(None)):
    """Read-only journal calibration; live thresholds are never auto-modified."""
    from gann import scalp_journal

    return scalp_journal.intelligence_calibration(symbol)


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
            # Prior session + today so premium panes can match index zoom
            days=5,
        )
    except Exception as e:
        _raise_route_error(e, "Option candle fetch failed")

    if df is None or (hasattr(df, "empty") and df.empty):
        return {"symbol": sym, "strike": strike, "otype": otype, "candles": []}

    # Keep multi-day history (do not strip to today — charts need yesterday)

    df = df.copy()
    df.reset_index(inplace=True)
    if "timestamp" not in df.columns:
        df["timestamp"] = pd.to_datetime(df.get("index", pd.Series()), errors="coerce")
    df["time"] = df["timestamp"].apply(lambda x: int(x.timestamp()))

    candles = []
    for r in df.to_dict(orient="records"):
        row = {
            "time": int(r["time"]),
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
        }
        vol = r.get("volume")
        if vol is None:
            vol = r.get("Volume")
        try:
            row["volume"] = float(vol or 0)
        except (TypeError, ValueError):
            row["volume"] = 0.0
        candles.append(row)
    return {"symbol": sym, "strike": strike, "otype": otype, "interval": interval, "candles": candles}
