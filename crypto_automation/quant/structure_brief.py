"""Assemble StructureBrief and trade_permission from market data."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional

import pandas as pd
from loguru import logger

from config.settings import Settings
from quant.session_schedule import in_blackout_window
from quant.strike_engineer import compute_25d_skew, compute_max_pain, oi_walls, pick_fortnightly_expiry
from quant.structure import (
    adx,
    atr,
    candles_to_df,
    dealing_range,
    detect_mss_events,
    ema,
    location_vs_eq,
    realized_vol_close,
    rsi,
)
from schemas.contracts import StructureBrief, TradePermission


def build_structure_brief(
    candles_1h: List[dict],
    tickers: List[dict],
    settings: Settings,
    spot_override: Optional[float] = None,
    atm_iv: Optional[float] = None,
    funding: Optional[float] = None,
    symbol: str = "BTC",
) -> StructureBrief:
    df = candles_to_df(candles_1h)
    if df.empty or len(df) < 60:
        logger.warning("Insufficient candles for structure brief ({})", len(df))
        return StructureBrief(
            as_of=datetime.now(timezone.utc),
            spot=float(spot_override or 0),
            symbol=symbol,
            htf_bias="conflict",
            location="value",
            dealing_high=0,
            dealing_low=0,
            equilibrium=0,
            atr_14=0,
            ema_20=0,
            ema_50=0,
            rsi_14=50,
            adx_14=0,
            trade_permission=TradePermission.STAND_ASIDE,
            gate_failures=["insufficient_candles"],
        )

    # Daily proxy: resample 1h -> 1D
    df_idx = df.copy()
    df_idx["dt"] = pd.to_datetime(df_idx["time"], unit="s", utc=True)
    df_idx = df_idx.set_index("dt")
    daily = df_idx.resample("1D").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "time": "last"}
    ).dropna()
    daily = daily.reset_index(drop=True)

    daily_bias, _ = detect_mss_events(daily, lookback=2) if len(daily) >= 10 else ("conflict", [])
    # Weekly proxy from daily
    if len(daily) >= 20:
        weekly = daily.copy()
        weekly["w"] = (weekly.index // 7)
        weekly = weekly.groupby("w").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "time": "last"}
        ).reset_index(drop=True)
        weekly_bias, _ = detect_mss_events(weekly, lookback=1)
    else:
        weekly_bias = daily_bias

    h4 = df.iloc[::4].reset_index(drop=True) if len(df) >= 48 else df
    h4_bias, h4_events = detect_mss_events(h4, lookback=2)

    if weekly_bias == daily_bias and weekly_bias in ("bull", "bear"):
        htf = weekly_bias
        if h4_events:
            last = h4_events[-1]["type"]
            if htf == "bull" and last == "CHOCH_DOWN":
                htf = "conflict"
            if htf == "bear" and last == "CHOCH_UP":
                htf = "conflict"
    else:
        htf = "conflict"

    hi, lo, eq = dealing_range(df, bars=48)
    spot = float(spot_override or df["close"].iloc[-1])
    loc = location_vs_eq(spot, eq, hi, lo)

    close = df["close"]
    e20 = float(ema(close, 20).iloc[-1])
    e50 = float(ema(close, 50).iloc[-1])
    rsi_v = float(rsi(close, 14).iloc[-1])
    atr_v = float(atr(df, 14).iloc[-1])
    adx_v = float(adx(df, 14).iloc[-1] or 0)
    rvol = realized_vol_close(df, 14)

    picked = pick_fortnightly_expiry(tickers, settings, symbol=symbol) or pick_fortnightly_expiry(tickers, settings)
    call_wall = put_wall = skew_25d = max_pain = None
    if picked:
        call_wall, put_wall = oi_walls(tickers, picked[0])
        skew_25d = compute_25d_skew(tickers, picked[0])
        max_pain = compute_max_pain(tickers, picked[0])

    # ATM IV: nearest strike mid IV from quotes
    if atm_iv is None:
        atm_iv = _nearest_atm_iv(tickers, spot, picked[0] if picked else None)

    expected_move = None
    expected_move_1sd = None
    iv_minus_rv = None
    iv_percentile = None
    if atm_iv is not None:
        iv_pct = atm_iv if atm_iv > 3 else atm_iv * 100.0
        if rvol is not None:
            iv_minus_rv = round(iv_pct - rvol, 2)
        if len(df) >= 24:
            roll_vols = (df["close"].pct_change().rolling(14).std() * ((24.0 * 365.0) ** 0.5) * 100.0).dropna()
            if not roll_vols.empty:
                below = float((roll_vols <= iv_pct).sum())
                iv_percentile = round(100.0 * below / len(roll_vols), 1)
    if atm_iv and picked:
        # atm_iv assumed decimal or percent — normalize
        iv = atm_iv / 100.0 if atm_iv > 3 else atm_iv
        expected_move = round(spot * iv * ((picked[1] / 365.0) ** 0.5), 2)
        expected_move_1sd = expected_move

    gates: List[str] = []
    permission = TradePermission.STAND_ASIDE

    blocked, block_reason = in_blackout_window(
        datetime.now(timezone.utc),
        us_cash_open_block_utc=settings.us_cash_open_block_utc,
        funding_block_minutes=settings.funding_block_minutes,
    )
    if blocked:
        gates.append(f"blackout_window:{block_reason}")

    vol_ok = False
    if rvol is not None and rvol >= 35:
        vol_ok = True
    if atm_iv is not None:
        iv_pct = atm_iv if atm_iv > 3 else atm_iv * 100
        if iv_pct >= 40:
            vol_ok = True
    if not vol_ok:
        gates.append("vol_not_rich")

    if htf == "conflict":
        gates.append("htf_conflict")

    if htf == "bull" and loc in ("discount", "value") and vol_ok:
        permission = TradePermission.SELL_PUT_SPREAD
    elif htf == "bear" and loc in ("premium", "value") and vol_ok:
        permission = TradePermission.SELL_CALL_SPREAD
    elif htf != "conflict" and loc == "value" and vol_ok and adx_v < 20:
        permission = TradePermission.IRON_CONDOR
    else:
        if permission == TradePermission.STAND_ASIDE and "htf_conflict" not in gates and vol_ok:
            # Soft fallback: use EMA stack for side when structure conflicted but clear trend on EMAs
            if e20 > e50 and loc in ("discount", "value"):
                permission = TradePermission.SELL_PUT_SPREAD
                gates.append("ema_fallback_bull")
            elif e20 < e50 and loc in ("premium", "value"):
                permission = TradePermission.SELL_CALL_SPREAD
                gates.append("ema_fallback_bear")
            else:
                gates.append("location_mismatch")
        elif not vol_ok:
            permission = TradePermission.STAND_ASIDE

    # Paper-only bootstrap: never auto-force a side when live or in blackout.
    if permission == TradePermission.STAND_ASIDE and settings.dry_run and not blocked:
        if e20 > e50:
            permission = TradePermission.SELL_PUT_SPREAD
            gates.append("dry_run_force_bull_put")
        elif e20 < e50:
            permission = TradePermission.SELL_CALL_SPREAD
            gates.append("dry_run_force_bear_call")

    if blocked:
        permission = TradePermission.STAND_ASIDE

    notes = [
        f"weekly={weekly_bias}",
        f"daily={daily_bias}",
        f"h4={h4_bias}",
        f"rvol14={rvol}",
        f"atm_iv={atm_iv}",
        f"em={expected_move}",
    ]

    return StructureBrief(
        as_of=datetime.now(timezone.utc),
        spot=spot,
        symbol=symbol,
        htf_bias=htf,  # type: ignore[arg-type]
        location=loc,
        dealing_high=hi,
        dealing_low=lo,
        equilibrium=eq,
        atr_14=atr_v,
        ema_20=e20,
        ema_50=e50,
        rsi_14=rsi_v,
        adx_14=adx_v,
        realized_vol_14=rvol,
        atm_iv=atm_iv,
        expected_move=expected_move,
        expected_move_1sd_usd=expected_move_1sd,
        iv_percentile=iv_percentile,
        iv_minus_rv=iv_minus_rv,
        skew_25d_rr=skew_25d,
        max_pain=max_pain,
        call_wall=call_wall,
        put_wall=put_wall,
        call_oi_wall=call_wall,
        put_oi_wall=put_wall,
        funding=funding,
        trade_permission=permission,
        gate_failures=gates,
        notes=notes,
    )


def _nearest_atm_iv(tickers: List[dict], spot: float, expiry: Optional[str]) -> Optional[float]:
    best = None
    best_dist = 1e18
    for t in tickers:
        if expiry:
            from quant.strike_engineer import _parse_expiry_from_symbol

            if _parse_expiry_from_symbol(t.get("symbol") or "") != expiry:
                continue
        try:
            k = float(t.get("strike_price"))
        except (TypeError, ValueError):
            continue
        dist = abs(k - spot)
        if dist >= best_dist:
            continue
        q = t.get("quotes") or {}
        iv = q.get("mark_iv") or q.get("ask_iv") or q.get("bid_iv") or t.get("mark_vol")
        if iv is None:
            continue
        try:
            best = float(iv)
            best_dist = dist
        except (TypeError, ValueError):
            continue
    return best
