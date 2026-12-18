"""
Gann Order Block Detector
==========================
Detects bullish/bearish order blocks from an OHLCV DataFrame.

DEFINITIONS:
    Bearish OB = Last green (bullish) candle immediately before a bearish impulse
                 where impulse body > ATR_MULTIPLIER × ATR(14) at formation
                 Zone: candle.high → candle.close

    Bullish OB = Last red (bearish) candle immediately before a bullish impulse
                 where impulse body > ATR_MULTIPLIER × ATR(14) at formation
                 Zone: candle.low → candle.close

FRESHNESS:
    OB is "fresh" if price has NOT traded back into the OB zone since the
    impulse candle. Otherwise it is mitigated.

INPUT:
    df — pandas DataFrame with columns: open, high, low, close, volume
         Index must be DatetimeIndex or have a 'timestamp' column.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional

import pandas as pd

ATR_PERIOD = 14
ATR_MULTIPLIER = 1.5          # strategy: impulse must be > 1.5× ATR at formation
CHART_ATR_MULTIPLIER = 1.0    # chart: show meaningful OBs (rolling ATR)
MAX_OBS = 10                  # keep only the last N active OBs for strategy
HUGE_STRENGTH = 2.0           # label flag for very strong impulses
AT_LEVEL_MAX = 3.0            # within this many index pts = "at" the level
BUY_BUFFER = 5.0              # need at least this many pts away for act-now BUY
CHOP_RANGE_MAX = 12.0         # support-to-resistance width = chop box
MAX_CHART_OBS = 14
NEAR_SPOT_PCT = 1.25          # prefer OBs within this % of spot on chart
STRIKE_ROUND = 100


@dataclass
class OrderBlock:
    ob_type: str        # "bullish" | "bearish"
    zone_high: float    # top of OB zone
    zone_low: float     # bottom of OB zone
    formed_at: str      # ISO timestamp of formation candle
    fresh: bool         # True if price hasn't returned to zone
    strength: float     # impulse_body / ATR — higher = stronger OB


def _true_ranges(df) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr


def _atr(df, period: int) -> float:
    """Simple ATR from last N candles (legacy helper / fallback)."""
    if len(df) < 2:
        return float(df["high"].max() - df["low"].min()) if len(df) else 0.0
    tr = _true_ranges(df).dropna()
    if tr.empty:
        return float(df["high"].max() - df["low"].min())
    recent = tr.iloc[-period:] if len(tr) >= period else tr
    return float(recent.mean())


def _atr_at(atr_series: pd.Series, idx: int, fallback: float) -> float:
    if idx < 0 or idx >= len(atr_series):
        return fallback
    val = atr_series.iloc[idx]
    if pd.isna(val) or float(val) <= 0:
        return fallback
    return float(val)


def _zone_touched(high: float, low: float, zone_high: float, zone_low: float) -> bool:
    return low <= zone_high and high >= zone_low


def _is_fresh_after(df, impulse_idx: int, zone_high: float, zone_low: float) -> bool:
    """Fresh if no candle after the impulse has traded into the zone."""
    if impulse_idx + 1 >= len(df):
        return True
    after = df.iloc[impulse_idx + 1 :]
    if after.empty:
        return True
    for _, row in after.iterrows():
        if _zone_touched(float(row["high"]), float(row["low"]), zone_high, zone_low):
            return False
    return True


def _detect_raw(df, spot: float, atr_mult: float = ATR_MULTIPLIER) -> List[OrderBlock]:
    """
    Detect all OB candidates using ATR measured at the impulse candle
    (not a single terminal ATR — that was wiping out early-session / quieter days).
    """
    tr = _true_ranges(df)
    atr_series = tr.rolling(ATR_PERIOD, min_periods=max(3, ATR_PERIOD // 2)).mean()
    fallback_atr = _atr(df, ATR_PERIOD)
    obs: List[OrderBlock] = []

    for i in range(1, len(df) - 1):
        candle = df.iloc[i]
        next_c = df.iloc[i + 1]
        n_body = abs(float(next_c["close"]) - float(next_c["open"]))
        atr = _atr_at(atr_series, i + 1, fallback_atr)  # ATR at impulse bar
        if atr <= 0 or n_body <= atr_mult * atr:
            continue

        ts = str(candle.name) if hasattr(candle.name, "isoformat") else str(df.index[i])
        strength = round(n_body / atr, 2)

        # Bearish OB: green candle then strong red impulse
        if candle["close"] > candle["open"] and next_c["close"] < next_c["open"]:
            zone_high = float(candle["high"])
            zone_low = float(candle["close"])
            fresh = _is_fresh_after(df, i + 1, zone_high, zone_low)
            obs.append(OrderBlock(
                ob_type="bearish",
                zone_high=zone_high,
                zone_low=zone_low,
                formed_at=ts,
                fresh=fresh,
                strength=strength,
            ))

        # Bullish OB: red candle then strong green impulse
        elif candle["close"] < candle["open"] and next_c["close"] > next_c["open"]:
            zone_high = float(candle["close"])
            zone_low = float(candle["low"])
            fresh = _is_fresh_after(df, i + 1, zone_high, zone_low)
            obs.append(OrderBlock(
                ob_type="bullish",
                zone_high=zone_high,
                zone_low=zone_low,
                formed_at=ts,
                fresh=fresh,
                strength=strength,
            ))

    return obs


def detect(df, spot: float = None) -> List[OrderBlock]:
    """
    Detect active (fresh) order blocks for strategy confluence.

    Returns:
        Fresh OrderBlocks sorted by strength (strongest first), max MAX_OBS.
    """
    if df is None or len(df) < ATR_PERIOD + 2:
        return []

    current_spot = spot if spot is not None else float(df["close"].iloc[-1])
    obs = [o for o in _detect_raw(df, current_spot, ATR_MULTIPLIER) if o.fresh]
    obs.sort(key=lambda o: o.strength, reverse=True)
    return obs[:MAX_OBS]


def detect_for_chart(
    df,
    spot: float = None,
    max_obs: int = MAX_CHART_OBS,
    atr_mult: float = CHART_ATR_MULTIPLIER,
    near_pct: float = NEAR_SPOT_PCT,
) -> List[OrderBlock]:
    """
    Chart view: fresh OBs + nearby / strong mitigated OBs.

    Uses a slightly lower ATR multiple than the strategy path so the chart
    actually shows zones traders care about around current price.
    """
    if df is None or len(df) < ATR_PERIOD + 2:
        return []

    current_spot = spot if spot is not None else float(df["close"].iloc[-1])
    raw = _detect_raw(df, current_spot, atr_mult)
    if not raw:
        return []

    def _dist(o: OrderBlock) -> float:
        if o.zone_low <= current_spot <= o.zone_high:
            return 0.0
        return min(abs(current_spot - o.zone_high), abs(current_spot - o.zone_low))

    near_limit = current_spot * (near_pct / 100.0) if current_spot > 0 else 0.0
    # Fresh zones far from spot clutter the chart — keep a wider band than mitigated
    fresh_limit = near_limit * 2.0 if near_limit > 0 else 0.0

    in_zone = [o for o in raw if o.zone_low <= current_spot <= o.zone_high]
    fresh_near = [o for o in raw if o.fresh and _dist(o) <= fresh_limit]
    mitigated_near = [o for o in raw if (not o.fresh) and _dist(o) <= near_limit]
    huge = [o for o in raw if (not o.fresh) and o.strength >= HUGE_STRENGTH and _dist(o) <= fresh_limit]

    selected: List[OrderBlock] = []
    seen = set()

    def _add(items: List[OrderBlock], limit: Optional[int] = None):
        # Prefer closer first, then stronger
        items = sorted(items, key=lambda o: (_dist(o), -o.strength))
        added = 0
        for o in items:
            key = (o.ob_type, round(o.zone_high, 2), round(o.zone_low, 2), o.formed_at)
            if key in seen:
                continue
            seen.add(key)
            selected.append(o)
            added += 1
            if limit is not None and added >= limit:
                break
            if len(selected) >= max_obs:
                break

    # Priority: in zone → fresh near spot → mitigated near → huge near
    _add(in_zone)
    if len(selected) < max_obs:
        _add(fresh_near)
    if len(selected) < max_obs:
        _add(mitigated_near)
    if len(selected) < max_obs:
        _add(huge)

    # Quiet tape fallback: nearest remaining by distance
    if len(selected) < min(6, max_obs):
        rest = sorted(raw, key=lambda o: (_dist(o), -o.strength))
        _add(rest, limit=max_obs - len(selected))

    selected.sort(
        key=lambda o: (
            o.zone_low <= current_spot <= o.zone_high,
            o.fresh,
            -_dist(o),
            o.strength,
        ),
        reverse=True,
    )
    return selected[:max_obs]


def nearest_ob(spot: float, obs: List[OrderBlock]) -> OrderBlock | None:
    """Return the OB whose zone is nearest to the current spot price."""
    if not obs:
        return None
    return min(obs, key=lambda o: min(abs(spot - o.zone_high), abs(spot - o.zone_low)))


def ob_bias(obs: List[OrderBlock]) -> str:
    """Overall OB bias from list of OBs."""
    if not obs:
        return "neutral"
    bearish_count = sum(1 for o in obs if o.ob_type == "bearish")
    bullish_count = sum(1 for o in obs if o.ob_type == "bullish")
    if bearish_count > bullish_count:
        return "bearish"
    if bullish_count > bearish_count:
        return "bullish"
    return "neutral"


def _float(value: Any) -> float:
    try:
        return float(value)
    except Exception:
        return 0.0


def zone_oi_status(oc_data: Dict[str, Any], zone_mid: float, strike_round: float = STRIKE_ROUND) -> Dict[str, Any]:
    """
    OI / writer status around an OB midpoint (3-strike weighted cluster).
    Used to show whether fresh positions are opening again at the zone.
    """
    empty = {
        "available": False,
        "anchor_strike": 0.0,
        "ce_oi": 0.0,
        "pe_oi": 0.0,
        "ce_change": 0.0,
        "pe_change": 0.0,
        "ratio": 0.0,
        "dominant": "neutral",
        "label": "NO_OI",
        "bias": "WATCH",
        "detail": "Option chain unavailable",
    }
    if not oc_data or zone_mid <= 0:
        return empty

    parsed: Dict[float, Dict[str, Any]] = {}
    for key, row in (oc_data or {}).items():
        try:
            parsed[float(key)] = row or {}
        except Exception:
            continue
    if not parsed:
        return empty

    anchor = round(zone_mid / strike_round) * strike_round
    weights = {anchor - strike_round: 1.0, anchor: 1.5, anchor + strike_round: 1.0}
    ce_oi = pe_oi = ce_chg = pe_chg = 0.0
    hits = 0
    for strike, weight in weights.items():
        row = parsed.get(float(strike))
        if not row:
            continue
        ce = row.get("ce") or row.get("CE") or {}
        pe = row.get("pe") or row.get("PE") or {}
        hits += 1
        ce_oi += _float(ce.get("oi")) * weight
        pe_oi += _float(pe.get("oi")) * weight
        ce_chg += (_float(ce.get("oi")) - _float(ce.get("previous_oi"))) * weight
        pe_chg += (_float(pe.get("oi")) - _float(pe.get("previous_oi"))) * weight

    if hits < 1:
        return empty

    ratio = round(max(ce_oi, pe_oi) / max(min(ce_oi, pe_oi), 1.0), 2)
    if pe_oi > ce_oi * 1.2:
        dominant = "PE"
    elif ce_oi > pe_oi * 1.2:
        dominant = "CE"
    else:
        dominant = "neutral"

    pe_building = pe_chg > 0 and pe_chg >= abs(ce_chg) * 0.6
    ce_building = ce_chg > 0 and ce_chg >= abs(pe_chg) * 0.6
    fighting = pe_chg > 0 and ce_chg > 0 and min(pe_chg, ce_chg) > max(pe_chg, ce_chg) * 0.45

    if fighting:
        label, bias, detail = "FIGHT", "WATCH", "Both sides adding OI"
    elif dominant == "PE" and pe_building:
        label, bias, detail = "PE_BUILDUP", "DEFEND_UP", "Put writers adding near zone"
    elif dominant == "CE" and ce_building:
        label, bias, detail = "CE_BUILDUP", "DEFEND_DOWN", "Call writers adding near zone"
    elif dominant == "PE":
        label, bias, detail = "PE_HEAVY", "LEAN_UP", "PE OI heavy, weak fresh buildup"
    elif dominant == "CE":
        label, bias, detail = "CE_HEAVY", "LEAN_DOWN", "CE OI heavy, weak fresh buildup"
    else:
        label, bias, detail = "BALANCED", "PIN", "CE/PE inventory roughly balanced"

    return {
        "available": True,
        "anchor_strike": float(anchor),
        "ce_oi": round(ce_oi, 2),
        "pe_oi": round(pe_oi, 2),
        "ce_change": round(ce_chg, 2),
        "pe_change": round(pe_chg, 2),
        "ratio": ratio,
        "dominant": dominant,
        "label": label,
        "bias": bias,
        "detail": detail,
    }


def expected_move(ob: OrderBlock, oi: Dict[str, Any]) -> Dict[str, str]:
    """Combine OB type + OI status into a short trade hint."""
    oi_bias = str(oi.get("bias") or "WATCH")
    if ob.ob_type == "bullish":
        if oi_bias in ("DEFEND_UP", "LEAN_UP"):
            return {"code": "BOUNCE", "text": "Demand OB + PE inventory — watch bounce / CE"}
        if oi_bias in ("DEFEND_DOWN", "LEAN_DOWN"):
            return {"code": "BREAK_DOWN", "text": "Demand OB but CE writers heavy — break risk"}
        if oi_bias == "PIN":
            return {"code": "CHOP", "text": "Demand OB but balanced OI — chop / wait reaction"}
        return {"code": "WATCH", "text": "Demand OB — wait for OI tilt + reaction"}
    # bearish
    if oi_bias in ("DEFEND_DOWN", "LEAN_DOWN"):
        return {"code": "REJECT", "text": "Supply OB + CE inventory — watch rejection / PE"}
    if oi_bias in ("DEFEND_UP", "LEAN_UP"):
        return {"code": "BREAK_UP", "text": "Supply OB but PE writers heavy — breakout risk"}
    if oi_bias == "PIN":
        return {"code": "CHOP", "text": "Supply OB but balanced OI — chop / wait reaction"}
    return {"code": "WATCH", "text": "Supply OB — wait for OI tilt + reaction"}


def serialize_ob(ob: OrderBlock, spot: float, oi: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    mid = (ob.zone_high + ob.zone_low) / 2.0
    oi_status = oi or {"available": False, "label": "NO_OI", "bias": "WATCH", "detail": "No OI"}
    move = expected_move(ob, oi_status)
    dist = min(abs(spot - ob.zone_high), abs(spot - ob.zone_low))
    dist_pct = (dist / spot * 100.0) if spot > 0 else 0.0
    in_zone = ob.zone_low <= spot <= ob.zone_high
    return {
        **asdict(ob),
        "midpoint": round(mid, 2),
        "huge": ob.strength >= HUGE_STRENGTH,
        "distance": round(dist, 2),
        "distance_pct": round(dist_pct, 3),
        "in_zone": in_zone,
        "oi": oi_status,
        "expected_move": move,
    }


def _row_dist(row: Dict[str, Any]) -> float:
    try:
        return float(row.get("distance") or 0.0)
    except Exception:
        return 0.0


def _row_mid(row: Dict[str, Any]) -> float:
    try:
        return float(row.get("midpoint") or 0.0)
    except Exception:
        return 0.0


def _oi_bias(row: Dict[str, Any]) -> str:
    return str((row.get("oi") or {}).get("bias") or "WATCH")


def _move_code(row: Dict[str, Any]) -> str:
    return str((row.get("expected_move") or {}).get("code") or "WATCH")


def _resolve_scalp_bias(
    *,
    blocks: List[Dict[str, Any]],
    scalp_index_max: float,
    market: Dict[str, Any],
    ce_ltp: float,
    pe_ltp: float,
    be: Dict[str, Any],
) -> tuple:
    """
    Score market regime for scalp side selection.
    Positive => UP (CE), negative => DOWN (PE).
    """
    score = 0
    reasons: List[str] = []
    m = market or {}

    day_chg = m.get("day_change_pct")
    try:
        day_chg = float(day_chg) if day_chg is not None else None
    except Exception:
        day_chg = None
    # Prefer official day% (prev close). Session move from Gann seed is backup only.
    session_chg = m.get("session_change_pct")
    try:
        session_chg = float(session_chg) if session_chg is not None else None
    except Exception:
        session_chg = None
    if day_chg is not None:
        if day_chg <= -0.25:
            score -= 3
            reasons.append(f"index day {day_chg:.2f}% (bearish)")
        elif day_chg >= 0.25:
            score += 3
            reasons.append(f"index day {day_chg:.2f}% (bullish)")
        elif day_chg <= -0.10:
            score -= 1
            reasons.append(f"index soft red {day_chg:.2f}%")
        elif day_chg >= 0.10:
            score += 1
            reasons.append(f"index soft green {day_chg:.2f}%")
    elif session_chg is not None:
        if session_chg <= -0.20:
            score -= 2
            reasons.append(f"session from seed {session_chg:.2f}% (bearish)")
        elif session_chg >= 0.20:
            score += 2
            reasons.append(f"session from seed {session_chg:.2f}% (bullish)")

    total_ce = _float(m.get("total_ce_oi"))
    total_pe = _float(m.get("total_pe_oi"))
    pcr = m.get("pcr")
    try:
        pcr = float(pcr) if pcr is not None else None
    except Exception:
        pcr = None
    # OI is a weak vote only — Nifty often has structurally more CE OI.
    # A -3 here used to lock BUY_PE even while calls were paying.
    if total_ce > 0 and total_pe > 0:
        if total_ce > total_pe * 1.05:
            score -= 1
            reasons.append("CE OI > PE OI (weak call-writer lean)")
        elif total_pe > total_ce * 1.05:
            score += 1
            reasons.append("PE OI > CE OI (weak put-writer lean)")
    elif pcr is not None:
        if pcr < 0.95:
            score -= 1
            reasons.append(f"PCR {pcr:.2f} CE-heavy")
        elif pcr > 1.10:
            score += 1
            reasons.append(f"PCR {pcr:.2f} PE-heavy")

    # Premium momentum vs session seed (BE capture)
    seed_ce = _float(be.get("seed_ce_ltp") or be.get("ce_seed") or 0)
    seed_pe = _float(be.get("seed_pe_ltp") or be.get("pe_seed") or 0)
    # live already in ce_ltp/pe_ltp
    ce_mom = pe_mom = None
    if seed_ce > 0 and ce_ltp > 0:
        ce_mom = (ce_ltp - seed_ce) / seed_ce * 100.0
    if seed_pe > 0 and pe_ltp > 0:
        pe_mom = (pe_ltp - seed_pe) / seed_pe * 100.0
    # Or explicit from market bag
    if m.get("ce_premium_chg_pct") is not None:
        try:
            ce_mom = float(m.get("ce_premium_chg_pct"))
        except Exception:
            pass
    if m.get("pe_premium_chg_pct") is not None:
        try:
            pe_mom = float(m.get("pe_premium_chg_pct"))
        except Exception:
            pass
    # Short-term expansion from UI / option candles (last N bars)
    pe_short = ce_short = None
    if m.get("pe_short_chg_pct") is not None:
        try:
            pe_short = float(m.get("pe_short_chg_pct"))
        except Exception:
            pass
    if m.get("ce_short_chg_pct") is not None:
        try:
            ce_short = float(m.get("ce_short_chg_pct"))
        except Exception:
            pass
    if pe_short is not None and ce_short is not None:
        if pe_short >= 5 and ce_short <= 0:
            score -= 3
            reasons.append(f"PE expanding now ({pe_short:+.1f}%) vs CE ({ce_short:+.1f}%)")
        elif ce_short >= 5 and pe_short <= 0:
            score += 3
            reasons.append(f"CE expanding now ({ce_short:+.1f}%) vs PE ({pe_short:+.1f}%)")
        elif pe_short > ce_short + 6:
            score -= 2
            reasons.append("PE short-term outperforming CE")
        elif ce_short > pe_short + 6:
            score += 2
            reasons.append("CE short-term outperforming PE")
    elif pe_short is not None and pe_short >= 8:
        score -= 2
        reasons.append(f"PE premium expanding ({pe_short:+.1f}% recent)")
    elif ce_short is not None and ce_short >= 8:
        score += 2
        reasons.append(f"CE premium expanding ({ce_short:+.1f}% recent)")

    if ce_mom is not None and pe_mom is not None:
        if pe_mom >= 5 and ce_mom <= -5:
            score -= 3
            reasons.append("PE premium rising while CE premium falling")
        elif ce_mom >= 5 and pe_mom <= -5:
            score += 3
            reasons.append("CE premium rising while PE premium falling")
        elif pe_mom > ce_mom + 8:
            score -= 2
            reasons.append("PE premium outperforming CE vs seed")
        elif ce_mom > pe_mom + 8:
            score += 2
            reasons.append("CE premium outperforming PE vs seed")

    # Live ATM premium cross: PE > CE on a red day is an active PE tape
    if ce_ltp > 0 and pe_ltp > 0 and day_chg is not None:
        if day_chg <= -0.20 and pe_ltp >= ce_ltp * 0.95:
            score -= 2
            reasons.append("PE premium competitive vs CE on red day")
        elif day_chg >= 0.20 and ce_ltp >= pe_ltp * 0.95:
            score += 2
            reasons.append("CE premium competitive vs PE on green day")

    # Nearby OB OI only (weak vote) — never dominates regime
    nearby = [b for b in blocks if _row_dist(b) <= scalp_index_max]
    pe_votes = sum(1 for b in nearby if _oi_bias(b) in ("DEFEND_UP", "LEAN_UP"))
    ce_votes = sum(1 for b in nearby if _oi_bias(b) in ("DEFEND_DOWN", "LEAN_DOWN"))
    if pe_votes > ce_votes:
        score += 1
        reasons.append("nearby OB OI leans UP")
    elif ce_votes > pe_votes:
        score -= 1
        reasons.append("nearby OB OI leans DOWN")

    # Live tape dominates stale OI. Dying PE vs expanding CE is not a PE day.
    if pe_short is not None and ce_short is not None:
        if ce_short >= 4 and pe_short <= -3:
            score += 4
            reasons.append(f"CE tape {ce_short:+.1f}% vs PE {pe_short:+.1f}% — override OI")
        elif pe_short >= 4 and ce_short <= -3:
            score -= 4
            reasons.append(f"PE tape {pe_short:+.1f}% vs CE {ce_short:+.1f}% — override OI")
    if ce_mom is not None and pe_mom is not None:
        if ce_mom >= 3 and pe_mom <= -10:
            score += 3
            reasons.append("PE session crush vs CE bid")
        elif pe_mom >= 3 and ce_mom <= -10:
            score -= 3
            reasons.append("CE session crush vs PE bid")

    if m.get("is_expiry_day"):
        if pe_short is not None and pe_short <= -8 and (ce_short or 0) >= 0:
            score = max(score, 2)
            reasons.append("expiry: PE crushing — do not buy PE")
        elif ce_short is not None and ce_short <= -8 and (pe_short or 0) >= 0:
            score = min(score, -2)
            reasons.append("expiry: CE crushing — do not buy CE")

    if score <= -2:
        return "DOWN", "; ".join(reasons) or "bearish regime"
    if score >= 2:
        return "UP", "; ".join(reasons) or "bullish regime"
    return "MIXED", "; ".join(reasons) or "mixed regime"


def _primary_bias_reason(bias_why: str) -> str:
    text = str(bias_why or "").strip()
    if not text:
        return "Mixed regime"
    for sep in ("; ", ". ", ";"):
        if sep in text:
            return text.split(sep, 1)[0].strip()
    return text


def _level_distance(level: Optional[Dict[str, Any]]) -> float:
    if not level:
        return 999.0
    return float(level.get("distance") or 999)


def _tight_chop_range(
    support: Optional[Dict[str, Any]],
    resistance: Optional[Dict[str, Any]],
) -> bool:
    if not support or not resistance:
        return False
    width = abs(float(resistance.get("price") or 0) - float(support.get("price") or 0))
    return 0 < width <= CHOP_RANGE_MAX


def _premium_chop_from_market(market: Dict[str, Any]) -> bool:
    m = market or {}
    try:
        ce = abs(float(m.get("ce_short_chg_pct"))) if m.get("ce_short_chg_pct") is not None else 0.0
        pe = abs(float(m.get("pe_short_chg_pct"))) if m.get("pe_short_chg_pct") is not None else 0.0
    except (TypeError, ValueError):
        return False
    return ce >= 2.0 and pe >= 2.0


def _short_premium_moves(market: Dict[str, Any]) -> tuple:
    m = market or {}
    ce_short = pe_short = None
    try:
        if m.get("pe_short_chg_pct") is not None:
            pe_short = float(m.get("pe_short_chg_pct"))
    except (TypeError, ValueError):
        pe_short = None
    try:
        if m.get("ce_short_chg_pct") is not None:
            ce_short = float(m.get("ce_short_chg_pct"))
    except (TypeError, ValueError):
        ce_short = None
    return ce_short, pe_short


def build_trade_decision(
    blocks: List[Dict[str, Any]],
    spot: float,
    gann_levels: Optional[List[Dict[str, Any]]] = None,
    breakeven: Optional[Dict[str, Any]] = None,
    contract: Optional[Dict[str, Any]] = None,
    adaptive: Optional[Dict[str, Any]] = None,
    symbol: str = "NIFTY",
) -> Dict[str, Any]:
    """
    Day-trader scalp decision for the monitored index.

    Premium targets are index-aware (NIFTY ~+20/+50, SENSEX lower, etc.).
    Distant order blocks are context only — never "wait 200+ pts".
    Adaptive weights (from closed-offer P&L) tune windows and targets over time.
    """
    weights = adaptive or {}
    try:
        from gann.scalp_journal import scalp_profile_for
        profile = scalp_profile_for(symbol)
    except Exception:
        profile = {
            "premium_t1": 20.0,
            "premium_t2": 50.0,
            "now_index_max": 25.0,
            "scalp_index_max": 55.0,
            "label": "20-50",
            "symbol": "NIFTY",
        }
    PREMIUM_T1 = float(weights.get("premium_t1") or profile.get("premium_t1") or 20.0)
    PREMIUM_T2 = float(weights.get("premium_t2") or profile.get("premium_t2") or 50.0)
    SCALP_INDEX_MAX = float(weights.get("scalp_index_max") or profile.get("scalp_index_max") or 55.0)
    NOW_INDEX_MAX = float(weights.get("now_index_max") or profile.get("now_index_max") or 25.0)
    SCALP_LABEL = str(weights.get("scalp_label") or profile.get("label") or f"{int(PREMIUM_T1)}-{int(PREMIUM_T2)}")
    SYM = str(weights.get("symbol") or profile.get("symbol") or symbol or "NIFTY").upper()

    empty = {
        "action": "WAIT",
        "action_label": "WAIT",
        "bias": "NEUTRAL",
        "confidence": "LOW",
        "headline": f"No clear {SCALP_LABEL}pt premium scalp yet",
        "why": f"Need nearby Gann/BE level + OI lean for a {SYM} CE/PE scalp.",
        "next": f"Wait for spot to tag a nearby level (within ~{int(SCALP_INDEX_MAX)} index pts).",
        "avoid": "Do not chase mid-range without a level.",
        "focus_prices": [],
        "support": None,
        "resistance": None,
        "premium_plan": None,
        "mode": "scalp",
        "symbol": SYM,
        "scalp_label": SCALP_LABEL,
        "target_premium_pts": {"t1": PREMIUM_T1, "t2": PREMIUM_T2},
    }
    if spot <= 0:
        return empty

    be = breakeven or {}
    ce_ltp = _float(be.get("ce_ltp"))
    pe_ltp = _float(be.get("pe_ltp"))
    be_up = _float(be.get("upper_breakeven"))
    be_dn = _float(be.get("lower_breakeven"))
    contract = contract or {}
    contract_strike = _float(contract.get("strike"))
    contract_side = str(contract.get("side") or "").upper()
    contract_ltp = _float(contract.get("ltp"))
    contract_expiry = str(contract.get("expiry") or "")
    contract_atm = _float(contract.get("atm") or be.get("atm_strike") or 0)
    if contract_side == "CE" and contract_ltp > 0:
        ce_ltp = contract_ltp
    if contract_side == "PE" and contract_ltp > 0:
        pe_ltp = contract_ltp
    # Optional dual-contract bag from API (preferred)
    contracts = contract.get("contracts") if isinstance(contract.get("contracts"), dict) else {}
    if contracts.get("CE", {}).get("ltp"):
        ce_ltp = _float(contracts["CE"]["ltp"]) or ce_ltp
    if contracts.get("PE", {}).get("ltp"):
        pe_ltp = _float(contracts["PE"]["ltp"]) or pe_ltp
    if not contract_atm:
        contract_atm = _float((contracts.get("CE") or contracts.get("PE") or {}).get("atm") or 0)

    # Market regime bias (realistic): day trend + total CE/PE OI + premium momentum.
    # Distant OB-zone PE votes must NOT flip a clearly bearish day into BUY CE.
    market = (contract or {}).get("market") if isinstance((contract or {}).get("market"), dict) else {}
    if not market and isinstance(adaptive, dict):
        market = adaptive.get("market") or {}
    # Also allow explicit kw via breakeven bag
    if not market:
        market = (be.get("market") if isinstance(be.get("market"), dict) else {}) or {}

    inventory_bias, bias_why = _resolve_scalp_bias(
        blocks=blocks or [],
        scalp_index_max=SCALP_INDEX_MAX,
        market=market,
        ce_ltp=ce_ltp,
        pe_ltp=pe_ltp,
        be=be,
    )

    # Build nearby support / resistance from Gann + BE + nearby OBs only
    supports: List[Dict[str, Any]] = []
    resists: List[Dict[str, Any]] = []

    for lvl in (gann_levels or []):
        px = _float(lvl.get("price"))
        if px <= 0:
            continue
        dist = abs(spot - px)
        if dist > SCALP_INDEX_MAX:
            continue
        row = {
            "price": round(px, 0),
            "distance": round(dist, 0),
            "source": str(lvl.get("source") or f"Gann {lvl.get('angle', '')}"),
        }
        if px <= spot:
            supports.append(row)
        if px >= spot:
            resists.append(row)

    if be_dn > 0 and abs(spot - be_dn) <= SCALP_INDEX_MAX:
        supports.append({"price": round(be_dn, 0), "distance": round(abs(spot - be_dn), 0), "source": "BE-"})
    if be_up > 0 and abs(spot - be_up) <= SCALP_INDEX_MAX:
        resists.append({"price": round(be_up, 0), "distance": round(abs(spot - be_up), 0), "source": "BE+"})

    for b in (blocks or []):
        mid = _row_mid(b)
        dist = _row_dist(b)
        if mid <= 0 or dist > SCALP_INDEX_MAX:
            continue
        row = {
            "price": round(mid, 0),
            "distance": round(dist, 0),
            "source": "OB demand" if b.get("ob_type") == "bullish" else "OB supply",
        }
        if b.get("ob_type") == "bullish" and mid <= spot:
            supports.append(row)
        if b.get("ob_type") == "bearish" and mid >= spot:
            resists.append(row)

    supports.sort(key=lambda r: r["distance"])
    resists.sort(key=lambda r: r["distance"])
    support = supports[0] if supports else None
    resistance = resists[0] if resists else None

    # Reversal / confluence score from S/R + OB + OI + tape
    try:
        from gann.intelligent_suggestion import score_reversal
        rev_ce = score_reversal(
            side="CE", blocks=blocks, support=support, resistance=resistance,
            market=market, now_index_max=NOW_INDEX_MAX,
        )
        rev_pe = score_reversal(
            side="PE", blocks=blocks, support=support, resistance=resistance,
            market=market, now_index_max=NOW_INDEX_MAX,
        )
    except Exception:
        rev_ce = {"confirmed": True, "strong": False, "score": 0, "summary": "", "reasons": []}
        rev_pe = {"confirmed": True, "strong": False, "score": 0, "summary": "", "reasons": []}

    def plan_ce() -> Dict[str, Any]:
        c = dict(contracts.get("CE") or {})
        return _make_plan_for_side(
            "CE", ce_ltp, PREMIUM_T1, PREMIUM_T2,
            spot=spot,
            contract=c or contract,
            contract_side="CE",
            contract_strike=_float(c.get("strike") or (contract_strike if contract_side == "CE" else 0)),
            contract_ltp=_float(c.get("ltp") or (contract_ltp if contract_side == "CE" else 0) or ce_ltp),
            contract_expiry=str(c.get("expiry") or contract_expiry or ""),
            contract_atm=_float(c.get("atm") or contract_atm),
        )

    def plan_pe() -> Dict[str, Any]:
        c = dict(contracts.get("PE") or {})
        return _make_plan_for_side(
            "PE", pe_ltp, PREMIUM_T1, PREMIUM_T2,
            spot=spot,
            contract=c or contract,
            contract_side="PE",
            contract_strike=_float(c.get("strike") or (contract_strike if contract_side == "PE" else 0)),
            contract_ltp=_float(c.get("ltp") or (contract_ltp if contract_side == "PE" else 0) or pe_ltp),
            contract_expiry=str(c.get("expiry") or contract_expiry or ""),
            contract_atm=_float(c.get("atm") or contract_atm),
        )

    def side_label(plan: Dict[str, Any], fallback: str) -> str:
        return str(plan.get("label") or fallback)

    def emit(**kwargs):
        kwargs["symbol"] = SYM
        kwargs["scalp_label"] = SCALP_LABEL
        action = str(kwargs.get("action") or "").upper()
        # Gate BUY_* on reversal confluence; downgrade to PREPARE when weak
        if action == "BUY_CE":
            kwargs["reversal"] = rev_ce
            if not rev_ce.get("confirmed"):
                kwargs["action"] = "PREPARE_CE"
                kwargs["label"] = f"BUY {side_label(kwargs.get('plan') or {}, 'CE')} ON CONFIRM"
                kwargs["confidence"] = "LOW"
                kwargs["headline"] = f"CE idea armed — need S/R+OB+OI confirm ({rev_ce.get('summary') or 'none'})"
                kwargs["why"] = f"{kwargs.get('why', '')} Reversal score {rev_ce.get('score', 0)}/5.".strip()
            elif rev_ce.get("strong") and kwargs.get("confidence") == "MED":
                kwargs["confidence"] = "HIGH"
        elif action == "BUY_PE":
            kwargs["reversal"] = rev_pe
            if not rev_pe.get("confirmed"):
                kwargs["action"] = "PREPARE_PE"
                kwargs["label"] = f"BUY {side_label(kwargs.get('plan') or {}, 'PE')} ON CONFIRM"
                kwargs["confidence"] = "LOW"
                kwargs["headline"] = f"PE idea armed — need S/R+OB+OI confirm ({rev_pe.get('summary') or 'none'})"
                kwargs["why"] = f"{kwargs.get('why', '')} Reversal score {rev_pe.get('score', 0)}/5.".strip()
            elif rev_pe.get("strong") and kwargs.get("confidence") == "MED":
                kwargs["confidence"] = "HIGH"
        elif "CE" in action:
            kwargs["reversal"] = rev_ce
        elif "PE" in action:
            kwargs["reversal"] = rev_pe
        return _scalp_payload(**kwargs)

    # In-zone OB still wins when aligned (immediate scalp)
    in_zone = [b for b in (blocks or []) if b.get("in_zone")]
    if in_zone:
        z = sorted(in_zone, key=lambda r: (-float(r.get("strength") or 0), _row_dist(r)))[0]
        move = _move_code(z)
        zone_px = round(_row_mid(z), 0)
        if z.get("ob_type") == "bullish" and move == "BOUNCE" and ce_ltp > 0 and inventory_bias == "UP":
            plan = plan_ce()
            return emit(
                action="BUY_CE",
                label=f"BUY {side_label(plan, 'CE')}",
                bias="UP",
                confidence="HIGH",
                headline=f"At demand {zone_px:.0f} - scalp {side_label(plan, 'CE')} +{PREMIUM_T1:.0f}/+{PREMIUM_T2:.0f}",
                why=f"Bullish regime + demand OB. {bias_why}",
                next=_format_premium_next(plan),
                avoid=f"Exit if spot loses {float(z.get('zone_low') or zone_px):.0f}.",
                support=support,
                resistance=resistance,
                plan=plan,
                t1=PREMIUM_T1,
                t2=PREMIUM_T2,
            )
        if z.get("ob_type") == "bearish" and move == "REJECT" and pe_ltp > 0 and inventory_bias == "DOWN":
            plan = plan_pe()
            return emit(
                action="BUY_PE",
                label=f"BUY {side_label(plan, 'PE')}",
                bias="DOWN",
                confidence="HIGH",
                headline=f"At supply {zone_px:.0f} - scalp {side_label(plan, 'PE')} +{PREMIUM_T1:.0f}/+{PREMIUM_T2:.0f}",
                why=f"Bearish regime + supply OB. {bias_why}",
                next=_format_premium_next(plan),
                avoid=f"Exit if spot breaks above {float(z.get('zone_high') or zone_px):.0f}.",
                support=support,
                resistance=resistance,
                plan=plan,
                t1=PREMIUM_T1,
                t2=PREMIUM_T2,
            )

    def _near(level: Optional[Dict[str, Any]], limit: float) -> bool:
        return bool(level and float(level.get("distance") or 999) <= limit)

    ce_short_m, pe_short_m = _short_premium_moves(market)
    premium_chop = _premium_chop_from_market(market)
    chop_box = _tight_chop_range(support, resistance) and premium_chop

    def _prepare_pe_at_level(plan, lvl: float, src: str, reason: str):
        return emit(
            action="PREPARE_PE",
            label=f"BUY {side_label(plan, 'PE')} ON CONFIRM",
            bias="DOWN",
            confidence="LOW",
            headline=f"Do not enter yet — {reason} at {lvl:.0f} ({src})",
            why=f"{_primary_bias_reason(bias_why)}. {reason}.",
            next=f"Wait for rejection below {lvl:.0f}, then {_format_premium_next(plan)}",
            avoid="Do not chase CE into call-writer heaviness.",
            support=support,
            resistance=resistance,
            plan=plan,
            t1=PREMIUM_T1,
            t2=PREMIUM_T2,
        )

    def _prepare_ce_at_level(plan, lvl: float, src: str, reason: str):
        return emit(
            action="PREPARE_CE",
            label=f"BUY {side_label(plan, 'CE')} ON CONFIRM",
            bias="UP",
            confidence="LOW",
            headline=f"Do not enter yet — {reason} at {lvl:.0f} ({src})",
            why=f"{_primary_bias_reason(bias_why)}. {reason}.",
            next=f"Wait for hold above {lvl:.0f}, then {_format_premium_next(plan)}",
            avoid="Do not buy PE into put-writer heaviness.",
            support=support,
            resistance=resistance,
            plan=plan,
            t1=PREMIUM_T1,
            t2=PREMIUM_T2,
        )

    # Act now: bias + nearby level (requires location buffer, not just tagging VWAP)
    if inventory_bias == "UP" and ce_ltp > 0 and (_near(support, NOW_INDEX_MAX) or (be_dn > 0 and spot >= be_dn and spot - be_dn <= NOW_INDEX_MAX)):
        lvl = support["price"] if support else round(be_dn, 0)
        src = support["source"] if support else "BE-"
        plan = plan_ce()
        if chop_box:
            return _prepare_ce_at_level(plan, lvl, src, "inside tight chop range")
        dist = _level_distance(support)
        if dist <= AT_LEVEL_MAX:
            return _prepare_ce_at_level(plan, lvl, src, "at support — wait for hold")
        if dist < BUY_BUFFER:
            return _prepare_ce_at_level(plan, lvl, src, "too close to support")
        return emit(
            action="BUY_CE",
            label=f"BUY {side_label(plan, 'CE')}",
            bias="UP",
            confidence="MED",
            headline=f"Scalp {side_label(plan, 'CE')} now - hold above {lvl:.0f} ({src})",
            why=f"OI/trend lean UP. {_primary_bias_reason(bias_why)}",
            next=_format_premium_next(plan),
            avoid="Do not buy PE into put-writer heaviness.",
            support=support,
            resistance=resistance,
            plan=plan,
            t1=PREMIUM_T1,
            t2=PREMIUM_T2,
        )

    if inventory_bias == "DOWN" and pe_ltp > 0 and (_near(resistance, NOW_INDEX_MAX) or (be_up > 0 and be_up - spot <= NOW_INDEX_MAX and spot <= be_up)):
        lvl = resistance["price"] if resistance else round(be_up, 0)
        src = resistance["source"] if resistance else "BE+"
        plan = plan_pe()
        if chop_box:
            return _prepare_pe_at_level(plan, lvl, src, "inside tight chop range")
        dist = _level_distance(resistance)
        if dist <= AT_LEVEL_MAX:
            return _prepare_pe_at_level(plan, lvl, src, "at resistance — wait for rejection")
        if dist < BUY_BUFFER:
            return _prepare_pe_at_level(plan, lvl, src, "too close to resistance")
        return emit(
            action="BUY_PE",
            label=f"BUY {side_label(plan, 'PE')}",
            bias="DOWN",
            confidence="MED",
            headline=f"Scalp {side_label(plan, 'PE')} now - reject below {lvl:.0f} ({src})",
            why=f"OI/trend lean DOWN. {_primary_bias_reason(bias_why)}",
            next=_format_premium_next(plan),
            avoid="Do not chase CE into call-writer heaviness.",
            support=support,
            resistance=resistance,
            plan=plan,
            t1=PREMIUM_T1,
            t2=PREMIUM_T2,
        )

    # Bearish continuation / PE expansion — active PE idea, never invent CE bounce
    day_chg_m = None
    try:
        day_chg_m = float(market.get("day_change_pct")) if market.get("day_change_pct") is not None else None
    except Exception:
        day_chg_m = None
    pe_expanding = bool(
        (pe_short_m is not None and pe_short_m >= 5 and (ce_short_m is None or ce_short_m <= 2))
        or (pe_ltp > 0 and ce_ltp > 0 and day_chg_m is not None and day_chg_m <= -0.25 and pe_ltp >= ce_ltp * 0.92)
    )
    break_below = bool(
        (support and spot <= float(support.get("price") or 0))
        or (be_dn > 0 and spot <= be_dn)
    )
    if inventory_bias == "DOWN" and pe_ltp > 0 and (pe_expanding or break_below):
        plan = plan_pe()
        # Active buy when PE is expanding now or spot already pressed lower BE / broken support
        active_now = pe_expanding or (be_dn > 0 and spot <= be_dn + NOW_INDEX_MAX) or (
            support and float(support.get("distance") or 99) <= NOW_INDEX_MAX
        )
        if active_now:
            return emit(
                action="BUY_PE",
                label=f"BUY {side_label(plan, 'PE')}",
                bias="DOWN",
                confidence="MED" if pe_expanding else "MED",
                headline=f"Scalp {side_label(plan, 'PE')} now - PE expanding / bearish day +{PREMIUM_T1:.0f}/+{PREMIUM_T2:.0f}",
                why=f"{bias_why}. Live tape favors PE; do not wait for a perfect tag.",
                next=_format_premium_next(plan),
                avoid="Do not buy CE while PE premium is expanding on a red day.",
                support=support,
                resistance=resistance,
                plan=plan,
                t1=PREMIUM_T1,
                t2=PREMIUM_T2,
            )
        if _near(resistance, SCALP_INDEX_MAX):
            return emit(
                action="PREPARE_PE",
                label=f"BUY {side_label(plan, 'PE')} ON RISE",
                bias="DOWN",
                confidence="MED",
                headline=f"Bearish day - {side_label(plan, 'PE')} on bounce to {resistance['price']:.0f}",
                why=f"{bias_why}. Do not buy CE into this tape.",
                next=f"When spot tags {resistance['price']:.0f}, {_format_premium_next(plan)}",
                avoid="CE bounce calls are invalid while CE OI dominates and PE premium is rising.",
                support=support,
                resistance=resistance,
                plan=plan,
                t1=PREMIUM_T1,
                t2=PREMIUM_T2,
            )
        return emit(
            action="BUY_PE",
            label=f"BUY {side_label(plan, 'PE')}",
            bias="DOWN",
            confidence="MED",
            headline=f"Bearish regime - scalp {side_label(plan, 'PE')} +{PREMIUM_T1:.0f}/+{PREMIUM_T2:.0f}",
            why=f"{bias_why}. Trend + OI + premium momentum all lean PE.",
            next=_format_premium_next(plan),
            avoid="Do not buy CE against a red day with CE-heavy OI.",
            support=support,
            resistance=resistance,
            plan=plan,
            t1=PREMIUM_T1,
            t2=PREMIUM_T2,
        )

    # Bullish continuation / CE expansion — mirror of PE path
    ce_expanding = bool(
        (ce_short_m is not None and ce_short_m >= 5 and (pe_short_m is None or pe_short_m <= 2))
        or (pe_ltp > 0 and ce_ltp > 0 and day_chg_m is not None and day_chg_m >= 0.25 and ce_ltp >= pe_ltp * 0.92)
    )
    break_above = bool(
        (resistance and spot >= float(resistance.get("price") or 0))
        or (be_up > 0 and spot >= be_up)
    )
    if inventory_bias == "UP" and ce_ltp > 0 and (ce_expanding or break_above):
        plan = plan_ce()
        active_now = ce_expanding or (be_up > 0 and spot >= be_up - NOW_INDEX_MAX) or (
            resistance and float(resistance.get("distance") or 99) <= NOW_INDEX_MAX
        )
        if active_now:
            return emit(
                action="BUY_CE",
                label=f"BUY {side_label(plan, 'CE')}",
                bias="UP",
                confidence="MED",
                headline=f"Scalp {side_label(plan, 'CE')} now - CE expanding / bullish day +{PREMIUM_T1:.0f}/+{PREMIUM_T2:.0f}",
                why=f"{bias_why}. Live tape favors CE; do not wait for a perfect tag.",
                next=_format_premium_next(plan),
                avoid="Do not buy PE while CE premium is expanding on a green day.",
                support=support,
                resistance=resistance,
                plan=plan,
                t1=PREMIUM_T1,
                t2=PREMIUM_T2,
            )

    # Prepare: bias clear, level inside scalp window (not 200 pts away)
    if inventory_bias == "UP" and ce_ltp > 0 and _near(support, SCALP_INDEX_MAX):
        plan = plan_ce()
        d = support["distance"]
        return emit(
            action="PREPARE_CE",
            label=f"BUY {side_label(plan, 'CE')} ON DIP",
            bias="UP",
            confidence="MED",
            headline=f"{side_label(plan, 'CE')} scalp armed - dip to {support['price']:.0f} ({d:.0f} pts)",
            why=f"PE-heavy inventory leans UP. Use the nearby {support['source']} as entry trigger for a +{PREMIUM_T1:.0f}/+{PREMIUM_T2:.0f} CE premium scalp.",
            next=f"When spot tags {support['price']:.0f}, {_format_premium_next(plan)}",
            avoid="Don't wait for far order blocks hundreds of points away - that's not a day scalp.",
            support=support,
            resistance=resistance,
            plan=plan,
            t1=PREMIUM_T1,
            t2=PREMIUM_T2,
        )

    if inventory_bias == "DOWN" and pe_ltp > 0 and _near(resistance, SCALP_INDEX_MAX):
        plan = plan_pe()
        d = resistance["distance"]
        return emit(
            action="PREPARE_PE",
            label=f"BUY {side_label(plan, 'PE')} ON RISE",
            bias="DOWN",
            confidence="MED",
            headline=f"{side_label(plan, 'PE')} scalp armed - rise to {resistance['price']:.0f} ({d:.0f} pts)",
            why=f"CE-heavy inventory leans DOWN. Use nearby {resistance['source']} for a +{PREMIUM_T1:.0f}/+{PREMIUM_T2:.0f} PE premium scalp.",
            next=f"When spot tags {resistance['price']:.0f}, {_format_premium_next(plan)}",
            avoid="Ignore distant demand/supply OBs outside the scalp window.",
            support=support,
            resistance=resistance,
            plan=plan,
            t1=PREMIUM_T1,
            t2=PREMIUM_T2,
        )

    # Bias only - still give a premium plan on the lean side with nearest scalp level if any
    if inventory_bias == "UP" and ce_ltp > 0:
        plan = plan_ce()
        trigger = (
            f"Next index support in range: {support['price']:.0f} ({support['distance']:.0f} pts, {support['source']})."
            if support
            else "No support inside scalp window - wait for a nearby Gann/BE touch."
        )
        return emit(
            action="WAIT",
            label=f"WAIT · {side_label(plan, 'CE')} BIAS",
            bias="UP",
            confidence="LOW",
            headline=f"{side_label(plan, 'CE')} bias live - need nearby trigger for +{PREMIUM_T1:.0f}/+{PREMIUM_T2:.0f}",
            why="Put writers dominate (upside lean), but spot is mid-air vs nearby levels.",
            next=f"{trigger} Plan: {_format_premium_next(plan)}",
            avoid="Do not buy PE. Do not wait for 150-300 pt OB pullbacks for a scalp.",
            support=support,
            resistance=resistance,
            plan=plan,
            t1=PREMIUM_T1,
            t2=PREMIUM_T2,
        )

    if inventory_bias == "DOWN" and pe_ltp > 0:
        plan = plan_pe()
        trigger = (
            f"Next index resistance in range: {resistance['price']:.0f} ({resistance['distance']:.0f} pts, {resistance['source']})."
            if resistance
            else "No resistance inside scalp window - wait for a nearby Gann/BE touch."
        )
        return emit(
            action="WAIT",
            label=f"WAIT · {side_label(plan, 'PE')} BIAS",
            bias="DOWN",
            confidence="LOW",
            headline=f"{side_label(plan, 'PE')} bias live - need nearby trigger for +{PREMIUM_T1:.0f}/+{PREMIUM_T2:.0f}",
            why="Call writers dominate (downside lean), but spot needs a nearby resistance tag.",
            next=f"{trigger} Plan: {_format_premium_next(plan)}",
            avoid="Do not chase CE. Ignore far OBs outside the scalp window.",
            support=support,
            resistance=resistance,
            plan=plan,
            t1=PREMIUM_T1,
            t2=PREMIUM_T2,
        )

    return {
        **empty,
        "bias": inventory_bias,
        "support": support,
        "resistance": resistance,
        "why": "OI is mixed and there is no clean nearby Gann/BE/OB trigger inside the scalp window.",
        "next": "Stand aside until spot reaches a level within the scalp window with a one-sided OI lean.",
        "avoid": "Coin-flip mid-range entries.",
        "focus_prices": _focus_from_sr(support, resistance),
    }


def _scalp_premium_plan(
    side: str,
    ltp: float,
    t1_pts: float,
    t2_pts: float,
    *,
    strike: float = 0.0,
    expiry: str = "",
    spot: float = 0.0,
    atm: float = 0.0,
    gann_center: float = 0.0,
    gann_high: float = 0.0,
    gann_stop: float = 0.0,
    upside_pts: float = 0.0,
) -> Dict[str, Any]:
    """Map entry premium to scalp targets; prefer Gann high as stretch T2 when available."""
    import math

    entry = round(max(ltp, 0.05), 2)
    expiry_session = False
    try:
        if expiry:
            from datetime import datetime, timedelta, timezone
            today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
            expiry_session = str(expiry)[:10] == today
    except Exception:
        expiry_session = False

    # Weekly premiums do not reliably double. Cap T1/T2 to what the option can pay.
    if expiry_session:
        t1_pts = min(float(t1_pts), max(6.0, entry * 0.22))
        t2_pts = min(float(t2_pts), max(12.0, entry * 0.40))
    else:
        t1_pts = min(float(t1_pts), max(8.0, entry * 0.40))
        t2_pts = min(float(t2_pts), max(16.0, entry * 0.70))

    t1 = round(entry + t1_pts, 2)
    t2 = round(entry + t2_pts, 2)

    root = math.sqrt(entry)
    gann_targets = [round((root + step) ** 2, 2) for step in range(1, 8)]
    for t in gann_targets:
        if abs(t - t1) <= 6:
            t1 = t
        if abs(t - t2) <= 10:
            t2 = t

    # Upside-to-high Gann: snap T2 toward the highest value in the Gann range
    high = float(gann_high or 0)
    if high > entry + max(4.0, t1_pts * 0.5):
        # Prefer Gann high when it is a realistic stretch beyond T1
        if high >= t1 + 2:
            t2 = round(high, 2)
        elif high > t2:
            t2 = round(high, 2)

    if t2 <= t1:
        t2 = round(entry + t2_pts, 2)

    sl_gap = max(8.0, entry * (0.22 if expiry_session else 0.18))
    sl = round(entry - sl_gap, 2)
    try:
        from gann.trade_strategy import premium_center, premium_stop
        center = float(gann_center or 0) or (premium_center(entry) or entry)
        gann_sl = float(gann_stop or 0) or premium_stop(center)
        min_sl = entry - sl_gap
        if min_sl <= gann_sl < entry:
            sl = round(gann_sl, 2)
    except Exception:
        center = float(gann_center or entry)

    # Never tighter than ₹8 on premiums above ₹12 — 5-pt stops were noise-stopped.
    if entry > 12:
        sl = min(sl, round(entry - 8.0, 2))
    sl = max(0.05, min(sl, entry * 0.92))
    strike = float(strike or atm or 0)
    return {
        "side": side.upper(),
        "strike": strike,
        "atm": float(atm or strike or 0),
        "expiry": expiry or "",
        "spot": round(float(spot or 0), 2),
        "entry": entry,
        "t1": t1,
        "t2": t2,
        "sl": sl,
        "t1_pts": round(t1 - entry, 1),
        "t2_pts": round(t2 - entry, 1),
        "center": round(float(center), 2),
        "gann_high": round(float(high or t2), 2),
        "upside_pts": round(float(upside_pts or max(0.0, (high or t2) - entry)), 2),
        "in_gann_range": bool(gann_center or gann_high),
        "label": f"{int(strike)} {side.upper()}" if strike > 0 else side.upper(),
    }


def _make_plan_for_side(
    side: str,
    fallback_ltp: float,
    t1: float,
    t2: float,
    *,
    spot: float,
    contract: Dict[str, Any],
    contract_side: str,
    contract_strike: float,
    contract_ltp: float,
    contract_expiry: str,
    contract_atm: float,
) -> Dict[str, Any]:
    side = side.upper()
    ltp = fallback_ltp
    strike = contract_atm if contract_atm > 0 else round(spot / 100.0) * 100.0
    expiry = contract_expiry
    c = contract or {}
    if contract_side == side and contract_strike > 0:
        strike = contract_strike
        if contract_ltp > 0:
            ltp = contract_ltp
    # Contract may already be the resolved CE/PE bag from intelligent strike pick
    if _float(c.get("strike")) > 0 and not (contract_side and contract_side != side):
        if _float(c.get("ltp")) > 0:
            ltp = _float(c.get("ltp"))
        if _float(c.get("strike")) > 0:
            strike = _float(c.get("strike"))
    return _scalp_premium_plan(
        side,
        ltp,
        t1,
        t2,
        strike=strike,
        expiry=expiry,
        spot=spot,
        atm=contract_atm or strike,
        gann_center=_float(c.get("gann_center")),
        gann_high=_float(c.get("gann_high")),
        gann_stop=_float(c.get("gann_stop")),
        upside_pts=_float(c.get("upside_pts")),
    )


def _format_premium_next(plan: Optional[Dict[str, Any]]) -> str:
    if not plan:
        return "Define CE/PE entry once premium LTP is available."
    strike_lbl = plan.get("label") or plan.get("side")
    return (
        f"Buy {strike_lbl} @ Rs {plan['entry']:.2f} -> "
        f"T1 Rs {plan['t1']:.2f} (+{plan['t1_pts']:.0f}) / "
        f"T2 Rs {plan['t2']:.2f} (+{plan['t2_pts']:.0f}) · "
        f"SL Rs {plan['sl']:.2f}"
    )


def _focus_from_sr(support: Optional[Dict[str, Any]], resistance: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if support:
        out.append({"role": "SUPPORT", "price": support["price"], "hint": support.get("source") or "Support"})
    if resistance:
        out.append({"role": "RESISTANCE", "price": resistance["price"], "hint": resistance.get("source") or "Resistance"})
    return out


def _scalp_payload(
    *,
    action: str,
    label: str,
    bias: str,
    confidence: str,
    headline: str,
    why: str,
    next: str,
    avoid: str,
    support: Optional[Dict[str, Any]],
    resistance: Optional[Dict[str, Any]],
    plan: Optional[Dict[str, Any]],
    t1: float,
    t2: float,
    symbol: str = "NIFTY",
    scalp_label: str = "",
    reversal: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    label_txt = scalp_label or f"{int(t1)}-{int(t2)}"
    payload = {
        "action": action,
        "action_label": label,
        "bias": bias,
        "confidence": confidence,
        "headline": headline,
        "why": why,
        "next": next,
        "avoid": avoid,
        "focus_prices": _focus_from_sr(support, resistance),
        "support": support,
        "resistance": resistance,
        "premium_plan": plan,
        "mode": "scalp",
        "symbol": str(symbol or "NIFTY").upper(),
        "scalp_label": label_txt,
        "target_premium_pts": {"t1": t1, "t2": t2},
    }
    if reversal:
        payload["reversal"] = {
            "score": reversal.get("score"),
            "confirmed": reversal.get("confirmed"),
            "strong": reversal.get("strong"),
            "summary": reversal.get("summary"),
            "reasons": reversal.get("reasons") or [],
        }
    return payload
