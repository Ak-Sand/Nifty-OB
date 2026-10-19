"""CPR + VWAP + OI rule engine (display / decision-support).

Implements the approved rule card:
  day type from CPR width → level event → WATCH_BREAK →
  SWEEP_REVERSAL | CONTINUE_TREND | NO_TRADE → entry / SL / targets.

No EMA. Does not place orders. Pure functions for replay/tests.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

# Match gann.cpr.classify_price thresholds
NARROW_WIDTH_PCT = 0.08
WIDE_WIDTH_PCT = 0.35

# Proximity / room
NEAR_LEVEL_PCT = 0.0008  # 0.08% of spot
NEAR_LEVEL_MIN = 8.0
MIN_ROOM_PTS = 15.0
SWEEP_LOOKBACK = 6
CONFIRM_BARS = 3


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except (TypeError, ValueError):
        return default


def _near(spot: float, level: float, buffer: Optional[float] = None) -> bool:
    if spot <= 0 or level <= 0:
        return False
    tol = buffer if buffer is not None else max(NEAR_LEVEL_MIN, spot * NEAR_LEVEL_PCT)
    return abs(spot - level) <= tol


def day_type_from_cpr(daily_cpr: Optional[Dict[str, Any]]) -> str:
    width_pct = _num((daily_cpr or {}).get("width_pct"))
    if width_pct <= 0:
        # derive if only bc/tc present
        bc = _num((daily_cpr or {}).get("bc"))
        tc = _num((daily_cpr or {}).get("tc"))
        close = _num((daily_cpr or {}).get("source_close")) or _num((daily_cpr or {}).get("pivot"))
        if bc > 0 and tc > bc and close > 0:
            width_pct = (tc - bc) / close * 100.0
    if width_pct <= 0:
        return "NORMAL"
    if width_pct <= NARROW_WIDTH_PCT:
        return "NARROW"
    if width_pct >= WIDE_WIDTH_PCT:
        return "WIDE"
    return "NORMAL"


def _premium_lead(tape: Optional[Dict[str, Any]], market: Optional[Dict[str, Any]]) -> str:
    tape = tape or {}
    market = market or {}
    ce_fast = _num(tape.get("ce_fast_pct"))
    pe_fast = _num(tape.get("pe_fast_pct"))
    ce_seed = _num(market.get("ce_premium_chg_pct"))
    pe_seed = _num(market.get("pe_premium_chg_pct"))

    if pe_fast >= 1.0 and ce_fast <= 0.5:
        return "PE"
    if ce_fast >= 1.0 and pe_fast <= 0.5:
        return "CE"
    if pe_seed >= 2.0 and ce_seed <= 1.0:
        return "PE"
    if ce_seed >= 2.0 and pe_seed <= 1.0:
        return "CE"
    if pe_fast > ce_fast + 0.8 or pe_seed > ce_seed + 1.5:
        return "PE"
    if ce_fast > pe_fast + 0.8 or ce_seed > pe_seed + 1.5:
        return "CE"
    return "MIXED"


def _flow_hint(order_flow: Optional[Dict[str, Any]]) -> str:
    """Map order-flow cheat sheet to CE / PE / MIXED / NONE."""
    of = order_flow or {}
    side = str(of.get("side_hint") or "").upper()
    signal = str(of.get("signal") or "").upper()
    if side in ("CE", "PE"):
        return side
    if "BUY CE" in str(of.get("move") or "").upper() or "WATCH CE" in str(of.get("move") or "").upper():
        return "CE"
    if "BUY PE" in str(of.get("move") or "").upper() or "WATCH PE" in str(of.get("move") or "").upper():
        return "PE"
    if "STACKED_BUY" in signal or "SELLING_ABSORPTION" in signal or "FUT_BID" in signal:
        return "CE"
    if "STACKED_SELL" in signal or "BUYING_ABSORPTION" in signal or "FUT_ASK" in signal:
        return "PE"
    return "NONE"


def _oi_walls(
    oi_liquidity: Optional[List[Dict[str, Any]]],
    spot: float,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    support = resist = None
    support_d = resist_d = 1e18
    for row in oi_liquidity or []:
        px = _num(row.get("price"))
        if px <= 0 or spot <= 0:
            continue
        wall = str(row.get("wall") or "")
        dist = abs(px - spot)
        if wall == "pe_wall" or (wall != "ce_wall" and px < spot):
            if dist < support_d:
                support, support_d = dict(row), dist
        elif wall == "ce_wall" or px >= spot:
            if dist < resist_d:
                resist, resist_d = dict(row), dist
    return support, resist


def build_levels(
    *,
    spot: float,
    daily_cpr: Optional[Dict[str, Any]] = None,
    weekly_cpr: Optional[Dict[str, Any]] = None,
    oi_liquidity: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """All watch levels with kind support|resist|pivot|vwap."""
    daily_cpr = daily_cpr or {}
    weekly_cpr = weekly_cpr or {}
    levels: List[Dict[str, Any]] = []

    def add(name: str, price: Any, kind: str, group: str, priority: int) -> None:
        px = _num(price)
        if px <= 0:
            return
        levels.append({
            "name": name,
            "price": round(px, 2),
            "kind": kind,
            "group": group,
            "priority": priority,
        })

    # Daily CPR + pivots
    add("BC", daily_cpr.get("bc"), "support", "daily_cpr", 10)
    add("TC", daily_cpr.get("tc"), "resist", "daily_cpr", 10)
    add("P", daily_cpr.get("pivot"), "pivot", "daily_cpr", 20)
    add("S1", daily_cpr.get("s1"), "support", "daily_sr", 12)
    add("S2", daily_cpr.get("s2"), "support", "daily_sr", 14)
    add("S3", daily_cpr.get("s3"), "support", "daily_sr", 16)
    add("S4", daily_cpr.get("s4"), "support", "daily_sr", 18)
    add("R1", daily_cpr.get("r1"), "resist", "daily_sr", 12)
    add("R2", daily_cpr.get("r2"), "resist", "daily_sr", 14)
    add("R3", daily_cpr.get("r3"), "resist", "daily_sr", 16)
    add("R4", daily_cpr.get("r4"), "resist", "daily_sr", 18)

    # Prior day (source H/L from CPR calc)
    add("PDL", daily_cpr.get("source_low") or daily_cpr.get("pdl"), "support", "prior_day", 8)
    add("PDH", daily_cpr.get("source_high") or daily_cpr.get("pdh"), "resist", "prior_day", 8)

    # VWAP
    add("VWAP", daily_cpr.get("vwap"), "vwap", "intraday", 9)

    # Weekly
    add("wBC", weekly_cpr.get("bc"), "support", "weekly_cpr", 18)
    add("wTC", weekly_cpr.get("tc"), "resist", "weekly_cpr", 18)
    add("wP", weekly_cpr.get("pivot"), "pivot", "weekly_cpr", 22)
    add("wS1", weekly_cpr.get("s1"), "support", "weekly_sr", 19)
    add("wS2", weekly_cpr.get("s2"), "support", "weekly_sr", 20)
    add("wS3", weekly_cpr.get("s3"), "support", "weekly_sr", 21)
    add("wR1", weekly_cpr.get("r1"), "resist", "weekly_sr", 19)
    add("wR2", weekly_cpr.get("r2"), "resist", "weekly_sr", 20)
    add("wR3", weekly_cpr.get("r3"), "resist", "weekly_sr", 21)
    add("WL", weekly_cpr.get("source_low") or weekly_cpr.get("wl"), "support", "weekly", 17)
    add("WH", weekly_cpr.get("source_high") or weekly_cpr.get("wh"), "resist", "weekly", 17)

    oi_sup, oi_res = _oi_walls(oi_liquidity, spot)
    if oi_sup:
        add("OI_Support", oi_sup.get("price"), "support", "oi", 7)
    if oi_res:
        add("OI_Resist", oi_res.get("price"), "resist", "oi", 7)

    # De-dupe by name keeping first; also merge near-identical prices later in scanners
    by_name = {}
    for row in levels:
        by_name.setdefault(row["name"], row)
    out = list(by_name.values())
    out.sort(key=lambda r: (r["price"], r["priority"]))
    return out


def structure_snapshot(
    spot: float,
    levels: List[Dict[str, Any]],
    *,
    oi_support: Optional[Dict[str, Any]] = None,
    oi_resist: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Human/decision structure: key levels, broken supports, nearest walls."""
    spot = _num(spot)
    by_name = {str(lv.get("name")): lv for lv in levels or []}

    def _px(name: str) -> Optional[float]:
        row = by_name.get(name)
        if not row:
            return None
        px = _num(row.get("price"))
        return round(px, 2) if px > 0 else None

    key_names = (
        "PDL", "PDH", "WL", "WH", "BC", "TC", "P",
        "S1", "S2", "S3", "S4", "R1", "R2", "R3", "R4",
        "wS1", "wS2", "wS3", "wR1", "wR2", "wR3", "wBC", "wTC", "wP",
        "VWAP", "OI_Support", "OI_Resist",
    )
    key_levels = {name: _px(name) for name in key_names if _px(name) is not None}

    broken: List[Dict[str, Any]] = []
    holding: List[Dict[str, Any]] = []
    for lv in levels or []:
        if str(lv.get("kind") or "") != "support":
            continue
        px = _num(lv.get("price"))
        if px <= 0 or spot <= 0:
            continue
        dist = round(spot - px, 2)
        row = {"name": lv.get("name"), "price": round(px, 2), "dist": dist}
        if spot < px - 1e-6:
            broken.append(row)
        elif _near(spot, px):
            holding.append(row)

    # Prefer named priority order for display
    _prio = {"OI_Support": 0, "PDL": 1, "WL": 2, "S2": 3, "S1": 4, "BC": 5, "VWAP": 6}
    broken.sort(key=lambda r: (_prio.get(str(r["name"]), 50), -abs(_num(r.get("dist")))))
    holding.sort(key=lambda r: abs(_num(r.get("dist"))))

    nearest_sup = None
    nearest_res = None
    if spot > 0:
        below = [lv for lv in levels if _num(lv.get("price")) < spot - 1e-6]
        above = [lv for lv in levels if _num(lv.get("price")) > spot + 1e-6]
        if below:
            b = max(below, key=lambda r: _num(r.get("price")))
            nearest_sup = {"name": b.get("name"), "price": round(_num(b.get("price")), 2), "dist": round(spot - _num(b.get("price")), 2)}
        if above:
            a = min(above, key=lambda r: _num(r.get("price")))
            nearest_res = {"name": a.get("name"), "price": round(_num(a.get("price")), 2), "dist": round(_num(a.get("price")) - spot, 2)}

    oi_sup_px = _num((oi_support or {}).get("price")) or key_levels.get("OI_Support")
    oi_res_px = _num((oi_resist or {}).get("price")) or key_levels.get("OI_Resist")

    return {
        "key_levels": key_levels,
        "supports_broken": broken[:6],
        "holding_supports": holding[:3],
        "nearest_support": nearest_sup,
        "nearest_resist": nearest_res,
        "oi_support": {
            "strike": round(oi_sup_px, 2) if oi_sup_px else None,
            "qty": (oi_support or {}).get("qty"),
            "dist": round(spot - oi_sup_px, 2) if oi_sup_px and spot else None,
            "at": bool(oi_sup_px and spot and _near(spot, oi_sup_px)),
        } if oi_sup_px else None,
        "oi_resist": {
            "strike": round(oi_res_px, 2) if oi_res_px else None,
            "qty": (oi_resist or {}).get("qty"),
            "dist": round(oi_res_px - spot, 2) if oi_res_px and spot else None,
            "at": bool(oi_res_px and spot and _near(spot, oi_res_px)),
        } if oi_res_px else None,
        "pdl": key_levels.get("PDL"),
        "wl": key_levels.get("WL"),
        "pdl_dist": round(spot - key_levels["PDL"], 2) if key_levels.get("PDL") and spot else None,
        "wl_dist": round(spot - key_levels["WL"], 2) if key_levels.get("WL") and spot else None,
    }


def _vwap_side(spot: float, vwap: float) -> str:
    if spot <= 0 or vwap <= 0:
        return "UNKNOWN"
    if _near(spot, vwap):
        return "AT"
    return "ABOVE" if spot > vwap else "BELOW"


def _cpr_location(spot: float, daily_cpr: Dict[str, Any]) -> str:
    bc, tc = _num(daily_cpr.get("bc")), _num(daily_cpr.get("tc"))
    if spot <= 0 or bc <= 0 or tc <= 0:
        return "UNKNOWN"
    if spot > tc:
        return "ABOVE_TC"
    if spot < bc:
        return "BELOW_BC"
    return "INSIDE_CPR"


def _next_levels(
    levels: List[Dict[str, Any]],
    spot: float,
    direction: str,
    limit: int = 3,
) -> List[Dict[str, Any]]:
    """Next unique prices in trade direction."""
    seen = set()
    out: List[Dict[str, Any]] = []
    rows = sorted(levels, key=lambda r: r["price"])
    if direction == "down":
        candidates = [r for r in reversed(rows) if r["price"] < spot - 1e-6]
    else:
        candidates = [r for r in rows if r["price"] > spot + 1e-6]
    for row in candidates:
        key = round(row["price"], 1)
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": row["name"], "price": row["price"]})
        if len(out) >= limit:
            break
    return out


def _room_ok(spot: float, targets: List[Dict[str, Any]], oi_block: Optional[float], direction: str) -> Tuple[bool, float]:
    if not targets:
        return False, 0.0
    t1 = _num(targets[0].get("price"))
    room = abs(t1 - spot)
    if oi_block and oi_block > 0:
        if direction == "up" and oi_block > spot and oi_block < t1:
            room = oi_block - spot
        if direction == "down" and oi_block < spot and oi_block > t1:
            room = spot - oi_block
    return room >= MIN_ROOM_PTS, round(room, 2)


def detect_break_event(
    candles: List[Dict[str, Any]],
    levels: List[Dict[str, Any]],
    spot: float,
) -> Optional[Dict[str, Any]]:
    """Find best close-beyond break of a support/resist/vwap level.

    Prefers an earlier break that price is still beyond (continuation parent)
    over a nested brand-new break of the next level on the latest candle.
    """
    rows = [c for c in (candles or []) if _num(c.get("close")) > 0]
    if len(rows) < 2 or not levels:
        return None

    watch = [lv for lv in levels if lv["kind"] in ("support", "resist", "vwap")]
    watch.sort(key=lambda r: (r["priority"], abs(r["price"] - spot)))

    look = rows[-(SWEEP_LOOKBACK + 1):]
    found: List[Dict[str, Any]] = []

    for i in range(1, len(look)):
        prev_close = _num(look[i - 1].get("close"))
        cur = look[i]
        cur_close = _num(cur.get("close"))
        cur_high = _num(cur.get("high")) or cur_close
        cur_low = _num(cur.get("low")) or cur_close
        if prev_close <= 0 or cur_close <= 0:
            continue
        bars_ago = len(look) - 1 - i
        for lv in watch:
            px = lv["price"]
            downside = prev_close >= px and cur_close < px
            upside = prev_close <= px and cur_close > px
            if not downside and not upside:
                continue
            found.append({
                "event_level": lv["name"],
                "event_price": px,
                "event_kind": lv["kind"],
                "event_side": "DOWNSIDE_BREAK" if downside else "UPSIDE_BREAK",
                "break_close": round(cur_close, 2),
                "break_high": round(cur_high, 2),
                "break_low": round(cur_low, 2),
                "bars_ago": bars_ago,
                "priority": lv["priority"],
            })

    if not found:
        return None

    # Still-valid breakdowns / breakouts (price remains beyond the level)
    held_down = [e for e in found if e["event_side"] == "DOWNSIDE_BREAK" and spot < e["event_price"]]
    held_up = [e for e in found if e["event_side"] == "UPSIDE_BREAK" and spot > e["event_price"]]

    def _pick(rows_in: List[Dict[str, Any]]) -> Dict[str, Any]:
        # Earliest break that still holds, then higher priority (lower number)
        return sorted(rows_in, key=lambda e: (-e["bars_ago"], e["priority"]))[0]

    if held_down and not held_up:
        return _pick(held_down)
    if held_up and not held_down:
        return _pick(held_up)
    if held_down and held_up:
        # Conflicting — pick most recent overall
        return sorted(found, key=lambda e: (e["bars_ago"], e["priority"]))[0]

    # Reclaimed cases: keep most recent break for sweep pairing
    return sorted(found, key=lambda e: (e["bars_ago"], e["priority"]))[0]

def _resolve_break_with_sweep_pair(
    candles: List[Dict[str, Any]],
    levels: List[Dict[str, Any]],
    spot: float,
    event: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """If upside reclaim follows a downside break of same level (or inverse), keep original break.

    Prevents a liquidity sweep reclaim from being re-labeled as a fresh opposite breakout.
    """
    if not event:
        return None
    rows = [c for c in (candles or []) if _num(c.get("close")) > 0]
    if len(rows) < 3:
        return event

    watch = [lv for lv in levels if lv["kind"] in ("support", "resist", "vwap")]
    look = rows[-(SWEEP_LOOKBACK + 1):]
    events: List[Dict[str, Any]] = []
    for i in range(1, len(look)):
        prev_close = _num(look[i - 1].get("close"))
        cur_close = _num(look[i].get("close"))
        cur = look[i]
        if prev_close <= 0 or cur_close <= 0:
            continue
        bars_ago = len(look) - 1 - i
        for lv in watch:
            px = lv["price"]
            downside = prev_close >= px and cur_close < px
            upside = prev_close <= px and cur_close > px
            if not downside and not upside:
                continue
            events.append({
                "event_level": lv["name"],
                "event_price": px,
                "event_kind": lv["kind"],
                "event_side": "DOWNSIDE_BREAK" if downside else "UPSIDE_BREAK",
                "break_close": round(cur_close, 2),
                "break_high": round(_num(cur.get("high")) or cur_close, 2),
                "break_low": round(_num(cur.get("low")) or cur_close, 2),
                "bars_ago": bars_ago,
                "priority": lv["priority"],
            })

    if not events:
        return event

    # Same level: older downside + newer upside → keep downside (sweep candidate)
    by_level: Dict[str, List[Dict[str, Any]]] = {}
    for ev in events:
        by_level.setdefault(f"{ev['event_level']}:{ev['event_price']}", []).append(ev)

    for group in by_level.values():
        downs = [e for e in group if e["event_side"] == "DOWNSIDE_BREAK"]
        ups = [e for e in group if e["event_side"] == "UPSIDE_BREAK"]
        if downs and ups:
            older_down = max(downs, key=lambda e: e["bars_ago"])
            newer_up = min(ups, key=lambda e: e["bars_ago"])
            if older_down["bars_ago"] > newer_up["bars_ago"]:
                return older_down
            older_up = max(ups, key=lambda e: e["bars_ago"])
            newer_down = min(downs, key=lambda e: e["bars_ago"])
            if older_up["bars_ago"] > newer_down["bars_ago"]:
                return older_up
    return event


def _post_break_path(
    candles: List[Dict[str, Any]],
    event: Dict[str, Any],
) -> Dict[str, Any]:
    """After break: reclaim hold vs stay beyond vs reject retest."""
    rows = [c for c in (candles or []) if _num(c.get("close")) > 0]
    level = _num(event.get("event_price"))
    side = event.get("event_side")
    bars_ago = int(event.get("bars_ago") or 0)
    if not rows or level <= 0:
        return {"path": "UNKNOWN", "reclaimed": False, "held_beyond": False, "retest_fail": False}

    # candles after break (and including last)
    start = max(0, len(rows) - bars_ago)
    after = rows[start:]
    if not after:
        after = rows[-1:]

    closes = [_num(c.get("close")) for c in after]
    lows = [_num(c.get("low")) or _num(c.get("close")) for c in after]
    highs = [_num(c.get("high")) or _num(c.get("close")) for c in after]
    last = closes[-1]

    if side == "DOWNSIDE_BREAK":
        reclaimed = last > level and sum(1 for c in closes if c > level) >= max(1, min(CONFIRM_BARS, len(closes)))
        held_beyond = last < level and all(c <= level for c in closes[-min(2, len(closes)):])
        # retest fail: traded back up to level then closed back below
        touched = any(h >= level for h in highs)
        retest_fail = held_beyond and touched and last < level
        sweep_low = min(lows) if lows else last
        return {
            "path": "RECLAIM" if reclaimed else ("REJECT" if retest_fail else ("HELD" if held_beyond else "UNKNOWN")),
            "reclaimed": reclaimed,
            "held_beyond": held_beyond,
            "retest_fail": retest_fail,
            "sweep_extreme": round(sweep_low, 2),
        }

    # UPSIDE_BREAK
    reclaimed = last < level and sum(1 for c in closes if c < level) >= max(1, min(CONFIRM_BARS, len(closes)))
    held_beyond = last > level and all(c >= level for c in closes[-min(2, len(closes)):])
    touched = any(lo <= level for lo in lows)
    retest_fail = held_beyond and touched and last > level  # hold = successful retest for continuation
    # For upside, "retest_fail" naming in bearish sense is confusing; expose successful_hold
    sweep_high = max(highs) if highs else last
    return {
        "path": "RECLAIM" if reclaimed else ("HOLD" if (held_beyond and touched) else ("HELD" if held_beyond else "UNKNOWN")),
        "reclaimed": reclaimed,
        "held_beyond": held_beyond,
        "retest_fail": bool(held_beyond and touched and last > level),  # continue CE: retest held
        "successful_hold": bool(held_beyond and touched and last > level),
        "sweep_extreme": round(sweep_high, 2),
    }


def classify_break(
    *,
    event: Dict[str, Any],
    path: Dict[str, Any],
    day_type: str,
    vwap_side: str,
    premium_lead: str,
    flow_hint: str,
) -> Dict[str, Any]:
    """SWEEP_REVERSAL | CONTINUE_TREND | UNKNOWN."""
    side = event.get("event_side")
    evidence: List[str] = []
    score_sweep = 0
    score_cont = 0

    if side == "DOWNSIDE_BREAK":
        if path.get("reclaimed"):
            score_sweep += 2
            evidence.append("reclaimed broken support")
        if path.get("retest_fail") or (path.get("held_beyond") and path.get("path") == "REJECT"):
            score_cont += 2
            evidence.append("failed retest / held below")
        elif path.get("held_beyond"):
            score_cont += 1
            evidence.append("holding below break")

        if vwap_side == "ABOVE":
            score_sweep += 1
            evidence.append("above VWAP")
        elif vwap_side == "BELOW":
            score_cont += 1
            evidence.append("below VWAP")

        if premium_lead == "CE":
            score_sweep += 1
            evidence.append("CE premium leads")
        elif premium_lead == "PE":
            score_cont += 1
            evidence.append("PE premium leads")

        if flow_hint == "CE":
            score_sweep += 1
            evidence.append("flow hints CE")
        elif flow_hint == "PE":
            score_cont += 1
            evidence.append("flow hints PE")

        # Day-type lean
        if day_type == "WIDE":
            score_sweep += 1
        elif day_type == "NARROW":
            score_cont += 1

        if score_sweep >= 3 and score_sweep > score_cont:
            return {"stage": "SWEEP_REVERSAL", "bias": "CE", "scores": {"sweep": score_sweep, "continue": score_cont}, "evidence": evidence}
        if score_cont >= 3 and score_cont > score_sweep:
            return {"stage": "CONTINUE_TREND", "bias": "PE", "scores": {"sweep": score_sweep, "continue": score_cont}, "evidence": evidence}
        return {"stage": "NO_TRADE", "bias": "NO_TRADE", "scores": {"sweep": score_sweep, "continue": score_cont}, "evidence": evidence or ["mixed confirmation"]}

    # UPSIDE_BREAK
    if path.get("reclaimed"):
        score_sweep += 2
        evidence.append("failed upside / back below level")
    if path.get("successful_hold") or (path.get("held_beyond") and path.get("path") in ("HOLD", "HELD")):
        score_cont += 2
        evidence.append("held above break / retest hold")
    elif path.get("held_beyond"):
        score_cont += 1
        evidence.append("holding above break")

    if vwap_side == "BELOW":
        score_sweep += 1
        evidence.append("below VWAP")
    elif vwap_side == "ABOVE":
        score_cont += 1
        evidence.append("above VWAP")

    if premium_lead == "PE":
        score_sweep += 1
        evidence.append("PE premium leads")
    elif premium_lead == "CE":
        score_cont += 1
        evidence.append("CE premium leads")

    if flow_hint == "PE":
        score_sweep += 1
        evidence.append("flow hints PE")
    elif flow_hint == "CE":
        score_cont += 1
        evidence.append("flow hints CE")

    if day_type == "WIDE":
        score_sweep += 1
    elif day_type == "NARROW":
        score_cont += 1

    if score_sweep >= 3 and score_sweep > score_cont:
        return {"stage": "SWEEP_REVERSAL", "bias": "PE", "scores": {"sweep": score_sweep, "continue": score_cont}, "evidence": evidence}
    if score_cont >= 3 and score_cont > score_sweep:
        return {"stage": "CONTINUE_TREND", "bias": "CE", "scores": {"sweep": score_sweep, "continue": score_cont}, "evidence": evidence}
    return {"stage": "NO_TRADE", "bias": "NO_TRADE", "scores": {"sweep": score_sweep, "continue": score_cont}, "evidence": evidence or ["mixed confirmation"]}


def _plan_from_classification(
    *,
    spot: float,
    event: Dict[str, Any],
    path: Dict[str, Any],
    classified: Dict[str, Any],
    levels: List[Dict[str, Any]],
    daily_cpr: Dict[str, Any],
    oi_support: Optional[Dict[str, Any]],
    oi_resist: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    bias = classified.get("bias")
    stage = classified.get("stage")
    if bias not in ("CE", "PE") or stage == "NO_TRADE":
        return {
            "entry_zone": None,
            "sl": None,
            "t1": None,
            "t2": None,
            "t3": None,
            "room_to_t1": 0.0,
            "room_ok": False,
        }

    level_px = _num(event.get("event_price"))
    extreme = _num(path.get("sweep_extreme"))
    bc, tc, pivot = _num(daily_cpr.get("bc")), _num(daily_cpr.get("tc")), _num(daily_cpr.get("pivot"))
    vwap = _num(daily_cpr.get("vwap"))

    if bias == "CE":
        direction = "up"
        # Entry: max of reclaim references near market
        candidates = [x for x in (level_px, bc, vwap) if x > 0]
        entry = min(candidates, key=lambda x: abs(x - spot)) if candidates else spot
        if stage == "SWEEP_REVERSAL" and extreme > 0:
            sl = extreme - max(5.0, spot * 0.0003)
        else:
            sl = min([x for x in (level_px, entry) if x > 0]) - max(5.0, spot * 0.0003)
        targets = _next_levels(levels, spot, "up", 3)
        # Prefer P / TC early on sweep
        if stage == "SWEEP_REVERSAL":
            prefer = []
            for name, px in (("P", pivot), ("TC", tc), ("VWAP", vwap)):
                if px > spot:
                    prefer.append({"name": name, "price": round(px, 2)})
            merged = prefer + [t for t in targets if t["price"] not in {p["price"] for p in prefer}]
            targets = merged[:3]
        oi_block = _num((oi_resist or {}).get("price")) or None
        room_ok, room = _room_ok(spot, targets, oi_block, direction)
    else:
        direction = "down"
        candidates = [x for x in (level_px, tc, vwap) if x > 0]
        entry = min(candidates, key=lambda x: abs(x - spot)) if candidates else spot
        if stage == "SWEEP_REVERSAL" and extreme > 0:
            sl = extreme + max(5.0, spot * 0.0003)
        else:
            sl = max([x for x in (level_px, entry) if x > 0]) + max(5.0, spot * 0.0003)
        targets = _next_levels(levels, spot, "down", 3)
        if stage == "SWEEP_REVERSAL":
            prefer = []
            for name, px in (("P", pivot), ("BC", bc), ("VWAP", vwap)):
                if 0 < px < spot:
                    prefer.append({"name": name, "price": round(px, 2)})
            merged = prefer + [t for t in targets if t["price"] not in {p["price"] for p in prefer}]
            targets = merged[:3]
        oi_block = _num((oi_support or {}).get("price")) or None
        room_ok, room = _room_ok(spot, targets, oi_block, direction)

    if not room_ok:
        return {
            "entry_zone": round(entry, 2),
            "sl": round(sl, 2),
            "t1": targets[0] if targets else None,
            "t2": targets[1] if len(targets) > 1 else None,
            "t3": targets[2] if len(targets) > 2 else None,
            "room_to_t1": room,
            "room_ok": False,
            "blocked_reason": "insufficient room to T1 / OI wall",
        }

    return {
        "entry_zone": round(entry, 2),
        "sl": round(sl, 2),
        "t1": targets[0] if targets else None,
        "t2": targets[1] if len(targets) > 1 else None,
        "t3": targets[2] if len(targets) > 2 else None,
        "room_to_t1": room,
        "room_ok": True,
    }


def _range_edge_setup(
    *,
    spot: float,
    day_type: str,
    location: str,
    levels: List[Dict[str, Any]],
    daily_cpr: Dict[str, Any],
    vwap_side: str,
    premium_lead: str,
    flow_hint: str,
    oi_support: Optional[Dict[str, Any]],
    oi_resist: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Wide/normal day mean-revert at BC/TC when no active break event."""
    if day_type == "NARROW":
        return None
    bc, tc, pivot = _num(daily_cpr.get("bc")), _num(daily_cpr.get("tc")), _num(daily_cpr.get("pivot"))
    if bc <= 0 or tc <= 0:
        return None

    # Near BC → CE fade
    if location == "INSIDE_CPR" and _near(spot, bc):
        if vwap_side == "BELOW" and premium_lead == "PE" and flow_hint == "PE":
            return None  # too much sell pressure for long fade
        targets = _next_levels(levels, spot, "up", 3)
        prefer = []
        for name, px in (("P", pivot), ("TC", tc)):
            if px > spot:
                prefer.append({"name": name, "price": round(px, 2)})
        targets = (prefer + targets)[:3]
        room_ok, room = _room_ok(spot, targets, _num((oi_resist or {}).get("price")) or None, "up")
        if not room_ok:
            return None
        return {
            "stage": "RANGE_EDGE",
            "bias": "CE",
            "event_level": "BC",
            "event_side": "RANGE_SUPPORT",
            "entry_zone": round(bc, 2),
            "sl": round(bc - max(5.0, spot * 0.0003), 2),
            "t1": targets[0] if targets else None,
            "t2": targets[1] if len(targets) > 1 else None,
            "t3": targets[2] if len(targets) > 2 else None,
            "room_to_t1": room,
            "evidence": ["wide/normal CPR bounce at BC"],
        }

    # Near TC → PE fade
    if location == "INSIDE_CPR" and _near(spot, tc):
        if vwap_side == "ABOVE" and premium_lead == "CE" and flow_hint == "CE":
            return None
        targets = _next_levels(levels, spot, "down", 3)
        prefer = []
        for name, px in (("P", pivot), ("BC", bc)):
            if 0 < px < spot:
                prefer.append({"name": name, "price": round(px, 2)})
        targets = (prefer + targets)[:3]
        room_ok, room = _room_ok(spot, targets, _num((oi_support or {}).get("price")) or None, "down")
        if not room_ok:
            return None
        return {
            "stage": "RANGE_EDGE",
            "bias": "PE",
            "event_level": "TC",
            "event_side": "RANGE_RESIST",
            "entry_zone": round(tc, 2),
            "sl": round(tc + max(5.0, spot * 0.0003), 2),
            "t1": targets[0] if targets else None,
            "t2": targets[1] if len(targets) > 1 else None,
            "t3": targets[2] if len(targets) > 2 else None,
            "room_to_t1": room,
            "evidence": ["wide/normal CPR reject at TC"],
        }

    # Outside CPR: lean fade back inside on WIDE
    if day_type == "WIDE" and location == "ABOVE_TC" and vwap_side != "ABOVE":
        targets = [{"name": "TC", "price": round(tc, 2)}]
        if pivot > 0:
            targets.append({"name": "P", "price": round(pivot, 2)})
        return {
            "stage": "RANGE_EDGE",
            "bias": "PE",
            "event_level": "TC",
            "event_side": "OUTSIDE_FADE",
            "entry_zone": round(spot, 2),
            "sl": round(max(spot, tc) + max(8.0, spot * 0.0004), 2),
            "t1": targets[0],
            "t2": targets[1] if len(targets) > 1 else None,
            "t3": None,
            "room_to_t1": round(abs(spot - tc), 2),
            "evidence": ["wide CPR fade from above TC"],
        }
    if day_type == "WIDE" and location == "BELOW_BC" and vwap_side != "BELOW":
        targets = [{"name": "BC", "price": round(bc, 2)}]
        if pivot > 0:
            targets.append({"name": "P", "price": round(pivot, 2)})
        return {
            "stage": "RANGE_EDGE",
            "bias": "CE",
            "event_level": "BC",
            "event_side": "OUTSIDE_FADE",
            "entry_zone": round(spot, 2),
            "sl": round(min(spot, bc) - max(8.0, spot * 0.0004), 2),
            "t1": targets[0],
            "t2": targets[1] if len(targets) > 1 else None,
            "t3": None,
            "room_to_t1": round(abs(spot - bc), 2),
            "evidence": ["wide CPR fade from below BC"],
        }
    return None


def evaluate_cpr_rules(
    *,
    spot: float,
    daily_cpr: Optional[Dict[str, Any]] = None,
    weekly_cpr: Optional[Dict[str, Any]] = None,
    candles: Optional[List[Dict[str, Any]]] = None,
    tape: Optional[Dict[str, Any]] = None,
    market: Optional[Dict[str, Any]] = None,
    order_flow: Optional[Dict[str, Any]] = None,
    oi_liquidity: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Main entry: emit CPR rule decision packet."""
    spot = _num(spot)
    daily_cpr = dict(daily_cpr or {})
    weekly_cpr = dict(weekly_cpr or {})
    candles = list(candles or [])
    try:
        from gann.cpr import ensure_r4_s4
        daily_cpr = ensure_r4_s4(daily_cpr)
    except Exception:
        pass

    empty = {
        "available": False,
        "day_type": "NORMAL",
        "stage": "NO_TRADE",
        "bias": "NO_TRADE",
        "reason": "insufficient inputs",
    }
    if spot <= 0 or not daily_cpr.get("bc") or not daily_cpr.get("tc"):
        return empty

    day_type = day_type_from_cpr(daily_cpr)
    levels = build_levels(
        spot=spot,
        daily_cpr=daily_cpr,
        weekly_cpr=weekly_cpr,
        oi_liquidity=oi_liquidity,
    )
    vwap = _num(daily_cpr.get("vwap"))
    vwap_side = _vwap_side(spot, vwap)
    location = _cpr_location(spot, daily_cpr)
    premium_lead = _premium_lead(tape, market)
    flow_hint = _flow_hint(order_flow)
    oi_sup, oi_res = _oi_walls(oi_liquidity, spot)
    structure = structure_snapshot(spot, levels, oi_support=oi_sup, oi_resist=oi_res)

    base = {
        "available": True,
        "day_type": day_type,
        "location": location,
        "vwap": vwap or None,
        "vwap_side": vwap_side,
        "premium_lead": premium_lead,
        "flow_hint": flow_hint,
        "oi_support": {"strike": oi_sup.get("price"), "qty": oi_sup.get("qty")} if oi_sup else None,
        "oi_resist": {"strike": oi_res.get("price"), "qty": oi_res.get("qty")} if oi_res else None,
        "levels_count": len(levels),
        "width_pct": _num(daily_cpr.get("width_pct")),
        "structure": structure,
        # Full CPR dicts so magnet collectors never drop R3/S3 when key_levels is stale
        "cpr": daily_cpr,
        "weekly_cpr": weekly_cpr,
        "daily": daily_cpr,
        "weekly": weekly_cpr,
    }

    event = detect_break_event(candles, levels, spot)
    event = _resolve_break_with_sweep_pair(candles, levels, spot, event)
    if event:
        path = _post_break_path(candles, event)
        classified = classify_break(
            event=event,
            path=path,
            day_type=day_type,
            vwap_side=vwap_side,
            premium_lead=premium_lead,
            flow_hint=flow_hint,
        )
        plan = _plan_from_classification(
            spot=spot,
            event=event,
            path=path,
            classified=classified,
            levels=levels,
            daily_cpr=daily_cpr,
            oi_support=oi_sup,
            oi_resist=oi_res,
        )
        stage = classified["stage"]
        bias = classified["bias"]

        # Never enter on the break candle alone — wait for follow-through.
        if int(event.get("bars_ago") or 0) == 0:
            return {
                **base,
                "stage": "WATCH_BREAK",
                "bias": "NO_TRADE",
                "event_level": event.get("event_level"),
                "event_price": event.get("event_price"),
                "event_side": event.get("event_side"),
                "bars_ago": event.get("bars_ago"),
                "path": path.get("path"),
                "confirm": {
                    "reclaim_or_reject": path.get("path"),
                    "vwap": vwap_side,
                    "premium_lead": premium_lead,
                    "order_flow": flow_hint,
                    "scores": classified.get("scores"),
                },
                "entry_zone": None,
                "sl": None,
                "t1": None,
                "t2": None,
                "t3": None,
                "room_to_t1": 0.0,
                "room_ok": False,
                "evidence": ["break candle only — waiting for confirmation"],
            }

        if plan.get("blocked_reason"):
            stage, bias = "NO_TRADE", "NO_TRADE"

        # Fresh break without path clarity yet → watch, do not enter
        if (
            bias == "NO_TRADE"
            and int(event.get("bars_ago") or 0) <= 1
            and path.get("path") == "UNKNOWN"
        ):
            stage = "WATCH_BREAK"

        return {
            **base,
            "stage": stage,
            "bias": bias,
            "event_level": event.get("event_level"),
            "event_price": event.get("event_price"),
            "event_side": event.get("event_side"),
            "bars_ago": event.get("bars_ago"),
            "path": path.get("path"),
            "confirm": {
                "reclaim_or_reject": path.get("path"),
                "vwap": vwap_side,
                "premium_lead": premium_lead,
                "order_flow": flow_hint,
                "scores": classified.get("scores"),
            },
            "entry_zone": plan.get("entry_zone"),
            "sl": plan.get("sl"),
            "t1": plan.get("t1"),
            "t2": plan.get("t2"),
            "t3": plan.get("t3"),
            "room_to_t1": plan.get("room_to_t1"),
            "room_ok": plan.get("room_ok"),
            "evidence": list(classified.get("evidence") or []) + (
                [plan["blocked_reason"]] if plan.get("blocked_reason") else []
            ),
        }

    # No break: range edge / scan
    edge = _range_edge_setup(
        spot=spot,
        day_type=day_type,
        location=location,
        levels=levels,
        daily_cpr=daily_cpr,
        vwap_side=vwap_side,
        premium_lead=premium_lead,
        flow_hint=flow_hint,
        oi_support=oi_sup,
        oi_resist=oi_res,
    )
    if edge:
        return {
            **base,
            "stage": edge["stage"],
            "bias": edge["bias"],
            "event_level": edge.get("event_level"),
            "event_price": _num(daily_cpr.get("bc" if edge["bias"] == "CE" else "tc")),
            "event_side": edge.get("event_side"),
            "bars_ago": None,
            "path": "RANGE",
            "confirm": {
                "reclaim_or_reject": "RANGE_EDGE",
                "vwap": vwap_side,
                "premium_lead": premium_lead,
                "order_flow": flow_hint,
            },
            "entry_zone": edge.get("entry_zone"),
            "sl": edge.get("sl"),
            "t1": edge.get("t1"),
            "t2": edge.get("t2"),
            "t3": edge.get("t3"),
            "room_to_t1": edge.get("room_to_t1"),
            "room_ok": True,
            "evidence": edge.get("evidence") or [],
        }

    # SCAN nearest level
    near_levels = [lv for lv in levels if _near(spot, lv["price"])]
    near_levels.sort(key=lambda r: (abs(r["price"] - spot), r["priority"]))
    scan_name = near_levels[0]["name"] if near_levels else None

    return {
        **base,
        "stage": "SCAN_LEVEL" if scan_name else "IDLE",
        "bias": "NO_TRADE",
        "event_level": scan_name,
        "event_price": near_levels[0]["price"] if near_levels else None,
        "event_side": None,
        "bars_ago": None,
        "path": None,
        "confirm": {
            "reclaim_or_reject": None,
            "vwap": vwap_side,
            "premium_lead": premium_lead,
            "order_flow": flow_hint,
        },
        "entry_zone": None,
        "sl": None,
        "t1": None,
        "t2": None,
        "t3": None,
        "room_to_t1": 0.0,
        "room_ok": False,
        "evidence": [f"watching {scan_name}"] if scan_name else ["no level event"],
    }


def weekly_cpr_from_daily_ohlc(days: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Build weekly CPR from prior completed week daily OHLC rows (dicts with high/low/close)."""
    from gann.cpr import calculate_cpr

    rows = [d for d in (days or []) if _num(d.get("high")) > 0 and _num(d.get("low")) > 0 and _num(d.get("close")) > 0]
    if len(rows) < 3:
        return {}
    # Use last 5 completed sessions as weekly proxy when calendar week unavailable
    window = rows[-5:]
    high = max(_num(r["high"]) for r in window)
    low = min(_num(r["low"]) for r in window)
    close = _num(window[-1]["close"])
    cpr = calculate_cpr(high, low, close)
    if not cpr:
        return {}
    cpr["source_high"] = round(high, 2)
    cpr["source_low"] = round(low, 2)
    cpr["source_close"] = round(close, 2)
    cpr["sessions"] = len(window)
    return cpr


def cpr_slope(current: Optional[Dict[str, Any]], prior: Optional[Dict[str, Any]]) -> str:
    """ASCENDING / DESCENDING / OVERLAP from two CPR dicts (pivot+TC or pivot+BC)."""
    cur = current or {}
    prv = prior or {}
    c_p, c_tc, c_bc = _num(cur.get("pivot")), _num(cur.get("tc")), _num(cur.get("bc"))
    p_p, p_tc, p_bc = _num(prv.get("pivot")), _num(prv.get("tc")), _num(prv.get("bc"))
    if min(c_p, c_tc, c_bc, p_p, p_tc, p_bc) <= 0:
        return "OVERLAP"
    if c_p > p_p and c_tc > p_tc:
        return "ASCENDING"
    if c_p < p_p and c_bc < p_bc:
        return "DESCENDING"
    return "OVERLAP"


def _ohlc_window_cpr(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    from gann.cpr import calculate_cpr

    if not rows:
        return {}
    high = max(_num(r["high"]) for r in rows)
    low = min(_num(r["low"]) for r in rows)
    close = _num(rows[-1]["close"])
    cpr = calculate_cpr(high, low, close)
    if not cpr:
        return {}
    cpr["source_high"] = round(high, 2)
    cpr["source_low"] = round(low, 2)
    cpr["source_close"] = round(close, 2)
    cpr["sessions"] = len(rows)
    return cpr


def weekly_cpr_pair_from_daily_ohlc(days: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Prior + current weekly CPR proxies (5-session blocks) + slope."""
    rows = [d for d in (days or []) if _num(d.get("high")) > 0 and _num(d.get("low")) > 0 and _num(d.get("close")) > 0]
    empty = {"available": False, "current": {}, "prior": {}, "slope": "OVERLAP"}
    if len(rows) < 6:
        cur = weekly_cpr_from_daily_ohlc(rows)
        return {
            "available": bool(cur),
            "current": cur,
            "prior": {},
            "slope": "OVERLAP",
        }
    current = _ohlc_window_cpr(rows[-5:])
    prior = _ohlc_window_cpr(rows[-10:-5])
    slope = cpr_slope(current, prior)
    return {"available": bool(current), "current": current, "prior": prior, "slope": slope}


def daily_cpr_pair_from_daily_ohlc(days: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Yesterday (=current trading CPR source) vs day-before CPR + slope + width class."""
    from gann.cpr import calculate_cpr

    rows = [d for d in (days or []) if _num(d.get("high")) > 0 and _num(d.get("low")) > 0 and _num(d.get("close")) > 0]
    empty = {
        "available": False,
        "current": {},
        "prior": {},
        "slope": "OVERLAP",
        "width": "NORMAL",
    }
    if len(rows) < 1:
        return empty
    # Current day CPR uses last completed session (standard CPR)
    cur_row = rows[-1]
    current = calculate_cpr(_num(cur_row["high"]), _num(cur_row["low"]), _num(cur_row["close"]))
    prior: Dict[str, Any] = {}
    if len(rows) >= 2:
        prv = rows[-2]
        prior = calculate_cpr(_num(prv["high"]), _num(prv["low"]), _num(prv["close"]))
    slope = cpr_slope(current, prior) if prior else "OVERLAP"
    width = day_type_from_cpr(current)
    return {
        "available": bool(current),
        "current": current or {},
        "prior": prior or {},
        "slope": slope,
        "width": width,
    }
