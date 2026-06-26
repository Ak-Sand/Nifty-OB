# Gann Square of 9 Module — Agent Instructions

> **For AI agents:** Read this file before modifying any Gann module code.

---

## 1. Module Identity

| Property | Value |
|----------|-------|
| **Purpose** | Gann Square of 9 levels, OI confluence signals, ATM breakeven |
| **Location** | `gann/` package + `webapp/routers/gann.py` |
| **API prefix** | `/api/gann/` (mounted in `webapp/app.py`) |
| **Frontend page** | `page-gann` in `index.html`, JS in `app.js` (gannInit/gannRefresh) |
| **Strike rounding** | **100 for ALL indices** (NIFTY, SENSEX, BANKNIFTY) — NOT `_OC_UNDERLYING["NIFTY"]["strike_round"]` which is 50 |

---

## 2. Module Files

| File | Purpose |
|------|---------|
| `gann/__init__.py` | Package marker |
| `gann/calculator.py` | Pure Sq9 math — `get_levels(seed_price)`, `GannLevel` dataclass |
| `gann/order_block.py` | Bullish/bearish OB detection from OHLCV DataFrame |
| `gann/oi_confluence.py` | OI scoring per Gann level from option chain data |
| `gann/breakeven.py` | ATM straddle breakeven from 9:20 CE+PE premiums |
| `gann/signal_engine.py` | Confluence scorer → `GannSignal` list |
| `webapp/routers/gann.py` | FastAPI APIRouter — all `/api/gann/` endpoints |

---

## 3. Architecture: State Injection (No Circular Imports)

The router in `webapp/routers/gann.py` does NOT import from `webapp/app.py` directly.
Instead, `app.py` calls `register_state()` at startup to pass lambda closures:

```python
# In app.py startup_event:
_gann_register_state(
    get_gann_seeds=lambda: _GANN_SEEDS,
    get_gann_breakeven=lambda: _GANN_BREAKEVEN,
    get_option_ltp_cache=lambda: OPTION_LTP_CACHE,
    get_oc_sec_id_meta=lambda: _oc_sec_id_meta,
    fetch_candles_fn=_fetch_candles,
    dhan_client_ref=dhan_client,
    oc_underlying=_OC_UNDERLYING,
    get_nearest_expiry_fn=_get_nearest_expiry,
)
```

All route handlers in `gann.py` access app state via `_state["seeds"]()` etc.

---

## 4. Global State (in app.py)

| Variable | Type | Purpose |
|----------|------|---------|
| `_GANN_SEEDS` | `Dict[str, Dict]` | `{"NIFTY": {"price": 23843.0, "date": "2026-04-26"}}` |
| `_GANN_BREAKEVEN` | `Dict[str, Dict]` | ATM straddle breakeven data per symbol |
| `_GANN_PREMIUM_SEC_IDS` | `Dict[str, Set[str]]` | ATM CE/PE security IDs kept subscribed for persisted premium history |

Both are populated by `_gann_seed_worker()` at 9:20 IST each trading day.

---

## 5. Background Worker: `_gann_seed_worker`

- Waits until 9:20 IST, then fetches first 5-min candle close for each index
- Uses `candles[0]["close"]` as the index seed from the intraday 5-minute series; never use the latest 5-minute close
- Captures ATM CE+PE first 5-minute option candle closes for breakeven calculation
- Seeds ATM CE/PE WS subscriptions so live premium ticks continue after page reloads
- Loops every hour (re-checks if not yet captured for the day)
- ATM rounding: `round(seed_price / 100) * 100` — override for all symbols

Additional worker: `_gann_premium_snapshot_worker`
- Runs every 3 seconds
- Reads ATM CE/PE LTPs from `OPTION_LTP_CACHE`
- Persists intraday premium samples to `gann_premium_history` in SQLite

---

## 6. API Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/gann/levels?symbol=NIFTY` | Sq9 levels from today's seed |
| GET | `/api/gann/signals?symbol=NIFTY` | Confluence signals (OB+OI+Gann) |
| GET | `/api/gann/breakeven?symbol=NIFTY` | ATM straddle breakeven data |
| GET | `/api/gann/premium-chart?symbol=NIFTY` | Live ATM CE+PE LTPs plus persisted intraday history |
| GET | `/api/gann/seed?symbol=NIFTY` | Current seed price + date |

---

## 7. Scoring Model (`signal_engine.py`)

Total score = Angle weight (0-40) + OI score (0-40) + OB proximity (0-20) = max 100

| Component | Max | Notes |
|-----------|-----|-------|
| Gann angle | 40 | Cardinal (90°/180°/270°/360°) = 40, Diagonal (45° etc) = 20 |
| OI confluence | 40 | From `oi_confluence.OIScore.score` |
| Order block | 20 | Fresh OB within 0.3% = 20, 0.5% = 10 |

**Threshold**: score ≥ 60 → HIGH, ≥ 40 → MED, < 40 → suppressed.

**Direction rules**:
- BUY: level is support + OI dominant = PE (put writers defending) + OB bullish
- SELL: level is resistance + OI dominant = CE (call sellers capping) + OB bearish
- Contradicting OI+direction → signal skipped

---

## 8. Sq9 Formula

```
root = sqrt(seed_price)
ring = floor(root)

resistance at angle A:  price = (ring + A/360)²   (above seed)
support    at angle A:  price = (ring - A/360)²   (below seed)
```

Cardinal angles: 90, 180, 270, 360 (strongest S/R)
Diagonal angles: 45, 135, 225, 315 (secondary)

---

## 9. Frontend (`app.js`)

| Function | Purpose |
|----------|---------|
| `gannInit()` | Called once on first Gann tab activation |
| `gannRefresh()` | Re-fetch all Gann data + redraw dial |
| `_gannFetchLevels()` | `/api/gann/levels` → render table |
| `_gannFetchSignals()` | `/api/gann/signals` → render signal cards |
| `_gannFetchBreakeven()` | `/api/gann/breakeven` → update seed strip |
| `_gannFetchPremiumChart()` | `/api/gann/premium-chart` → update CE/PE chart |
| `gannDrawLevel(price, dir, angle)` | Draw dashed price line on main chart |
| `_gannDrawDial()` | Render SVG dial with spokes + level dots |
| `gannEnter(sym, optType, entry, sl, target)` | Redirect to trade page with parameters |

**Global state**:
- `_gannSym` — active symbol ("NIFTY" | "SENSEX" | "BANKNIFTY")
- `_gannLevels` — last fetched level array
- `_gannPremiumHistory` — dict of symbol → time-series of CE+PE LTPs
- `_gannInitialized` — lazy init guard
- `_gannPremiumInterval` — 3s polling interval handle

---

## 10. Order Block (`order_block.py`)

- Detects OBs where impulse candle body > `ATR_MULTIPLIER × ATR(14)` (default 1.5×)
- Bullish OB = last red candle before strong green impulse → zone = (candle.low, candle.close)
- Bearish OB = last green candle before strong red impulse → zone = (candle.close, candle.high)
- Fresh = price has not returned into the zone since formation
- Returns max `MAX_OBS=10` strongest fresh OBs

---

## 11. Breakeven (`breakeven.py`)

```python
straddle_cost    = ATM_CE_close + ATM_PE_close
avg_premium      = straddle_cost / 2          # user-defined baseline
upper_breakeven  = seed_price + avg_premium
lower_breakeven  = seed_price - avg_premium
```

Captured at 9:20 IST from the first 5-minute index close and the first 5-minute ATM CE/PE option closes.

---

## 12. Working Rules for This Module

1. **Strike round = 100 everywhere** — never use 50 for NIFTY inside gann/
2. **`calculator.py` has zero imports** — keep it pure math only
3. **`order_block.py` expects pandas DataFrame** with open/high/low/close/volume columns and DatetimeIndex
4. **OI confluence is best-effort** — `oi_confluence.score_levels()` returns empty dict if OC fetch fails; signal_engine handles this gracefully
5. **`_gann_seed_worker` re-checks hourly** — seed captured once per calendar date per symbol
6. **No DB persistence** for Gann seeds (in-memory only) — resets on server restart; seeds re-captured at next 9:20 IST
7. **Syntax check after any Python edit**: `.venv\Scripts\python.exe -c "import ast; ast.parse(open('gann/calculator.py', encoding='utf-8').read())"`
8. **Bump index.html cache versions** when modifying `app.js` or `styles.css`
9. **`_gann_seed_worker` must offload Dhan REST calls** with `asyncio.to_thread(...)` — synchronous calls delay FastAPI startup and `/api/health`
10. **`gann_option_candles()` must mirror app.py OC lookup rules** — resolve strikes with multi-format keys, read raw option sides from `ce`/`pe`, and use `NSE_FNO`/`BSE_FNO` for option historical candles
