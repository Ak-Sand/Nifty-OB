# NIFTY 3-Layer Scalping Engine — Copilot Instructions

> **For AI agents:** Read this file completely before making any changes.
> These are living, verified facts about the codebase — not aspirational.

---

## 1. Project Identity

| Property | Value |
|----------|-------|
| **Name** | NIFTY 3-Layer Scalping Engine |
| **Purpose** | Live/paper options scalping on NIFTY, BANKNIFTY, SENSEX via Dhan API |
| **Runtime** | Python 3.13, FastAPI + uvicorn, port **8000** |
| **Frontend** | Vanilla JS SPA — zero framework (no React/Vue) |
| **Database** | SQLite at `data/trading_metrics.db` |
| **ML Model** | XGBoost direction predictor (trained on 5-min OHLCV) |
| **Chart Lib** | LightweightCharts 4.1.1 (TradingView CDN — standalone production build) |
| **Broker** | Dhan API (REST + WebSocket) |
| **Venv** | `.venv\Scripts\python.exe` (Windows) |

---

## 2. Workspace Structure

```
nifty_3layer_system/
├── deployment/
│   └── windows/           # Windows runtime launcher, stop script, scheduled-task registration
├── webapp/
│   ├── app.py              # FastAPI backend — ALL routes, WS handlers, workers (~3100 lines)
│   └── static/
│       ├── index.html      # SPA shell — 8 pages, sidebar nav, LightweightCharts CDN
│       ├── app.js          # ALL frontend logic (~3300 lines) — no modules yet
│       └── styles.css      # ALL styling (~1470 lines)
├── integrations/           # Dhan REST client, WS client, order client, option chain, order book
├── intelligence/           # Signal scoring, confluence, ML wrappers, news agent, patterns
├── layers/                 # execution_engine, level_engine, signal_engine
├── ml_models/              # XGBoost pipeline, feature engineering, live predictor, retraining
├── backtesting/            # Backtest engine (BacktestEngine class)
├── services/               # PatternService (pattern_analyzer.py); more planned
├── config/                 # instrument_config, settings, trading_config
├── data/                   # SQLite DB, historical_levels.json, levels CSV
└── models/                 # xgboost_direction_model.pkl/.json, feature_importance.csv
```

---

## 3. Commands

```powershell
# Start server (from project root)
.venv\Scripts\uvicorn webapp.app:app --reload --port 8000

# Windows background launcher
powershell -ExecutionPolicy Bypass -File deployment/windows/start-dashboard.ps1 -OpenBrowser

# Register Windows auto-start at logon
powershell -ExecutionPolicy Bypass -File deployment/windows/register-startup-task.ps1

# Syntax check (fast, before any restart)
.venv\Scripts\python.exe -c "import ast; ast.parse(open('webapp/app.py', encoding='utf-8').read()); print('Syntax OK')"

# Activate venv
.venv\Scripts\Activate.ps1
```

---

## 4. Established Patterns — Follow These Always

### Python (`webapp/app.py`)

```python
# ── Constants (module top, defined before first use) ──
IST = timezone(timedelta(hours=5, minutes=30))   # single IST object
DB_PATH = "data/trading_metrics.db"              # single DB path

# ── DB context manager ──
@contextmanager
def get_db(commit: bool = False):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        if commit:
            conn.commit()
    finally:
        conn.close()

# ── IST usage ──
ist = IST                                 # never rebuild timezone(timedelta(...)) inside functions
now_ist = datetime.now(ist).strftime('%Y-%m-%d %H:%M:%S')
```

**DO:**
- All imports at module top (`import sqlite3`, `import os`, etc.) — never inside functions
- Parameterized SQL always: `cursor.execute("... WHERE id = ?", (id,))`
- Use `IST` and `DB_PATH` constants everywhere
- After any auto-exit (SL/Target/Time), always `continue` to avoid double-processing
- Use `asyncio.create_task()` for fire-and-forget; track tasks for critical paths
- Kill switch state is persisted: call `_persist_kill_switch(True)` on activate, `_persist_kill_switch(False)` on reset
- `_load_kill_switch_state()` is called at startup to restore kill switch state from DB across server restarts
- Live hard stop is day-scoped and live-only: realized live loss `>= 1000` activates the kill switch, unrealized live loss `>= 1500` activates the kill switch and flattens live positions once, and same-day hard-stop activations cannot be manually reset
- After any auto-exit (SL / Target / Time), always `continue` in the loop — never fall through to the next condition
- Gann seed capture uses the first 5-minute index candle close (`candles[0]["close"]`) and breakeven is `seed_price ± ((ATM_CE_5m_close + ATM_PE_5m_close) / 2)`
- Telegram-only Gann trade alerts use premium-side math only: premium center is `(floor(sqrt(seed)) - 1)^2`, SL is `(sqrt(center) - 2)^2`, and T1/T2/T3 are the first three `(sqrt(center) + n)^2` 360° expansions; do not derive these from index levels
- There is exactly one stop per position: `_POSITION_RISK[pos_id]["sl"]`. Manual edits, the trailing ratchet, the chart line and the exit check all read and write that one value — never reintroduce a parallel `trailing_sl`
- The stop may legitimately sit **above** entry (locked profit). The only validation is `0 < sl < current premium`
- Trailing changes go through `compute_trailed_sl()` and must stay covered by `tests/test_trailing_sl.py` and `tests/test_stop_engine.py`; SL/trailing remains app-managed with no broker-native SL order
- Never trail or exit from a price without a fresh tick timestamp: seeded entry/fill prices populate `OPTION_LTP_CACHE` only, never `OPTION_TICK_TS`

**DON'T:**
- Don't rebuild `timezone(timedelta(hours=5, minutes=30))` inside functions — use `IST`
- Don't hardcode `"data/trading_metrics.db"` anywhere — use `DB_PATH`
- Don't use local imports (`import sqlite3 as _sq` inside a function body)
- Don't add docstrings, comments, or type annotations to code you didn't change
- Don't refactor beyond what was asked

### JavaScript (`webapp/static/app.js`)

- Global state variables declared at the top of the file (avoid TDZ issues)
- `activatePage(name)` drives all navigation — 8 pages: `trade`, `performance`, `backtest`, `oi`, `ml`, `news`, `patterns`, `history`
- Page state persisted in `localStorage('activePage')`
- Sidebar collapse state in `localStorage('navCollapsed')`
- Option chain data loaded at boot — NOT gated by tab click
- Chart code is gated on LightweightCharts CDN load: `window.LightweightCharts`
- If MMM opens before `window.LightweightCharts` is ready, `mmmInit()` must be retried once the CDN script has loaded; do not leave `_mmmChart` / `_mmmCeChart` / `_mmmPeChart` permanently uninitialized after the first early exit
- MMM Gann seed source controls the target chart directly: `Index 1st 5m Close` draws only on the index chart, `CE Premium 1st 5m Close` draws only on the CE chart, and `PE Premium 1st 5m Close` draws only on the PE chart; switching seed sources cannot clear the other charts' drawn lines
- MMM index Gann seed must come from `/api/gann/seed`; do not use the first element of `/api/candles?...days=1`, because Dhan intraday candle windows can include prior-session rows and drift away from the current day's 09:15 IST seed
- MMM CE/PE Gann seed sources must come from `/api/gann/breakeven` daily `ce_ltp` / `pe_ltp`; do not derive them from the currently selected option chart candles or the current ATM strike, because the CE/PE seed must stay frozen for the session and only roll over after the next day's 09:20 IST capture
- MMM spot-source selection is symbol-scoped; `NIFTY`, `SENSEX`, and `BANKNIFTY` must not inherit a previous symbol's `ce5min` / `pe5min` / `manual` mode, or the panel will look like the wrong market is loaded even when the APIs are correct
- MMM manual seed and CE/PE strike selection must also be symbol-scoped; if a saved strike is invalid for the current symbol's option chain, normalize it back to `ATM` before loading option charts, or SENSEX/BANKNIFTY will inherit stale NIFTY strikes and throw `/api/gann/option-candles` 404s
- MMM top symbol switches must also update `_mmmSym`; if the trade header says `SENSEX` or `BANKNIFTY`, the MMM panel cannot keep rendering the previous symbol's seed, ATM, or option charts
- MMM option charts must keep using the daily breakeven ATM captured for the symbol; do not let `/api/option-chain` poll responses overwrite `_mmmAtm` mid-session or CE/PE charts will drift to the wrong strike
- MMM CE/PE option charts and live-quote freshness must advance only from `/ws/option-stream` ticks after historical candles load; use `/api/option-chain` focus fetches only to resolve strikes and keep subscriptions warm, never to append CE/PE bars or refresh live quote meta
- `/api/option-chain` fallback rows must overlay live `OPTION_LTP_CACHE` for subscribed contracts; Dhan REST option-chain LTPs can lag enough to freeze MMM premium charts even while broker-position/live-tick paths keep moving
- MMM selected CE/PE strikes must be added to the option WS subscription basket via `/api/option-chain?focus_strikes=...`; near-ATM-only subscriptions leave off-ATM premium charts without live ticks and make MMM look frozen
- Backend option subscription rebuilds must only preserve MMM-focused security IDs that are already present in `_oc_subscribed_ids`; treating brand-new focus IDs as preserved skips the Dhan subscribe call and leaves the selected MMM strike without live WS ticks
- Dhan WS reconnects must replay tracked option subscriptions from `_oc_sec_id_meta`; keeping `_oc_subscribed_ids` in memory without re-subscribing on the new socket leaves MMM premium charts looking connected while they silently stop receiving live ticks
- Generic `/api/option-chain` refreshes must not clear MMM-focused strike subscriptions; preserve symbol-scoped focus until a new `focus_strikes` request replaces it, or off-ATM premium charts will drop back to near-ATM subscriptions after sidebar refreshes
- MMM position book below the premium charts must render from the shared `activePositions` cache and `_renderPositionsFromCache()` path; do not add a second MMM-only positions fetch/render flow or its live MTM will drift away from Scalpx
- MMM live chart-header BUY must post to a registered backend `/api/live/place-order` route, SELL must use `/api/live/exit-order`, and the frontend must pass the actual option `lot_size_per_lot`; missing the route decorator or hardcoding lot size on the backend breaks real MMM orders or mis-sizes multi-lot SENSEX/BANKNIFTY trades
- `/api/option-chain` must return option `ce_lot_size` / `pe_lot_size` through `_resolve_order_lot_size(...)`, not `_LOT_SIZE_MAP.get(..., 1)`; the security-master lot map loads asynchronously at startup, and falling back to `1` sends invalid SENSEX/BANKNIFTY quantities before the map is warm
- Dhan `get_order_by_id` responses can come back as a one-element list, not just a dict payload; live order polling must normalize both shapes and read `filledQty` / `averageTradedPrice`, or MMM BUY/SELL orders stay stuck in `UNKNOWN` after Dhan already traded them
- When trading mode is live, `/api/active-positions` must filter local open rows against broker positions with `netQty > 0`; if Dhan already closed the position, MMM must not keep showing a ghost OPEN row that blocks correct SELL state
- Live position tracking cannot rely only on frontend `/api/live/confirm-fill`; `/api/active-positions` must reconcile missing local live rows from current broker positions plus `live_trade_journal`, or a page refresh can drop newly filled live trades from MMM/Scalpx tracking
- Auto SL / Target / Time exits must not close live positions only in `option_positions`; live rows must route through the broker `/api/live/exit-order` path, or the app will fabricate realized P&L while Dhan still holds the position open
- Live hard-stop and today live P&L summaries must prefer broker positions `realizedProfit` / `unrealizedProfit` over local closed rows; local-only live closes can drift and falsely trigger the kill switch
- Performance and MMM position data are trade-mode scoped; `/api/stats`, `/api/equity-curve`, and `/api/active-positions` must receive the active `paper` / `live` mode, and the frontend must clear stale equity/history state when the selected mode has no rows
- Live broker order audit belongs in `live_trade_journal`; keep `option_positions.trade_mode` for paper/live P&L separation, and write real-order placement/status/exit events to the journal instead of mixing them into paper history widgets
- Header order notifications should be fed from the same order-related `showOutcomeToast(...)` events in `app.js`; do not create a second order-status polling loop or a separate notification event path just for the bell icon
- Time-based exits are opt-in and disabled by default; frontend controls must allow `0` minutes to turn them off instead of forcing a positive timeout
- MMM degraded-data fallback uses `/api/gann/seed` for index seed, `/api/gann/breakeven` for CE/PE first-5m seeds, `/api/gann/premium-chart` for ATM CE/PE premium history/LTPs, and an explicit index-chart notice instead of a silent blank panel when `/api/candles` is unavailable
- MMM breakeven fetch failures are symbol-scoped; if `/api/gann/breakeven?symbol=...` fails, clear the breakeven panel for that symbol instead of replaying a snapshot captured for another symbol
- Fast NIFTY/SENSEX/BANKNIFTY switches must use per-switch request guards in `app.js`: abort stale `/api/candles` loads, gate `connectStream()` / `_mmmConnectStream()` callbacks to the active symbol, and ignore stale MMM async responses so old symbol data cannot replay after a switch
- OI Heatmap must reload on every OI page activation and on `switchSymbol()` while the OI page is open; loading it only once leaves the previous symbol's rows visible after an index change
- MMM seed and premium fallback fetches must capture the requested symbol / interval / refresh sequence and re-check them after each await; do not let helpers read mutable `_mmmSym` or reapply a snapshot from a different seed source, or rapid symbol/seed changes will replay stale charts, seed badges, and option data
- MMM websocket reconnects must preserve `_mmmLastCandle` from the already loaded index history; clearing it after `mmmRefresh()` leaves the chart with candles but disables all subsequent live-candle updates after symbol switches, which is easiest to reproduce via BANKNIFTY handoffs
- MMM index websocket closes must schedule a fresh `_mmmConnectStream()` retry after the fixed 3s delay while the MMM tab stays active; clearing `_mmmWs` without reconnect leaves the index chart frozen until a manual refresh
- MMM symbol switches must hard-reset the MMM chart instances or show an explicit loading notice before new history lands; clearing series data alone can leave the previous symbol's price scale visible for a broken-looking handoff
- MMM setup monitor in the shared trade symbol bar must read `/api/gann/trade-debug` and refresh on the existing MMM 3-second poll loop; do not add a second timer just for setup-state UI
- `/api/gann/trade-debug` must resolve the current session anchors through `_resolve_seed()` and `_resolve_breakeven()`; reading the raw in-memory stores alone can show a false `SEED PENDING` state while MMM is already operating from fallback-resolved 9:20 anchors
- MMM Sq9 state must stay symbol-scoped; index-chart selections remain seed-source-scoped, but CE/PE chart lines drawn from `ce5min` / `pe5min` must persist across Gann seed-source switches until the matching CE/PE reset button clears them
- MMM index chart Sq9 lines must also persist across seed-source switches; do not hide or stale-prune index selections just because the active seed changed to `ce5min`, `pe5min`, or `manual`, and clear them only through the explicit `Reset Index Lines` action
- Dhan historical-candle auth failures can arrive as HTTP 400 `DH-906` `Invalid Token`; normalize those to the same token-expired handling as 401 so MMM candle and Gann routes return 401 instead of misleading 502s
- Runtime Dhan credential refresh paths must call `load_dotenv(override=True)` before reading env vars again; plain `os.getenv(...)` keeps stale process values after the user updates `.env`
- BANKNIFTY index `/ws/stream` subscriptions must use security id `25` on `IDX_I`; subscribing BANKNIFTY index ticks on `NSE_FNO` leaves the browser websocket open but silent, while NIFTY and SENSEX continue receiving live ticks
- IST offset constant in JS: `const IST_OFFSET = 19800` (seconds)
- Frontend token-expiry handling must enter a shared backoff mode that pauses `connectStream()`, `_mmmConnectStream()`, `connectOptionStream()`, and fast MMM polling before probing recovery again; do not let repeated 401s spin reconnect timers indefinitely
- When auth backoff expires while MMM is open, recovery must restart `_mmmConnectStream()` after `mmmRefresh()`; refreshing MMM data alone leaves the MMM index chart disconnected even though the main and option streams recovered
- WS reconnect uses fixed 3s delay (exponential backoff is a known TODO)

### HTML (`webapp/static/index.html`)

- Cache versions in `<link>` and `<script>` tags: `styles.css?v=N` and `app.js?v=N`
- **Bump version numbers whenever you modify CSS or JS** — prevents stale cache
- Current baseline: check the `<head>` for current `?v=N` values before editing

### CSS (`webapp/static/styles.css`)

CSS variables in `:root` — use these, never hardcode hex:

| Variable | Value | Use for |
|----------|-------|---------|
| `--bg` | `#0b0f1a` | Page background |
| `--sidebar` | `#0d1120` | Left nav background |
| `--card` | `#111827` | Card/panel backgrounds |
| `--muted` | `#9ca3af` | Secondary text |
| `--text` | `#e5e7eb` | Primary text |
| `--accent` | `#6366f1` | Indigo accent |
| `--green` | `#22c55e` | Profit / bullish |
| `--red` | `#ef4444` | Loss / bearish |
| `--yellow` | `#f59e0b` | Warning / neutral |

---

## 5. Key Global State (app.py)

| Variable | Type | Purpose |
|----------|------|---------|
| `IST` | `timezone` | IST constant — use everywhere |
| `DB_PATH` | `str` | SQLite path — use everywhere |
| `_KILL_SWITCH_ACTIVE` | `bool` | Blocks new entries; persisted to DB |
| `_LIVE_REALIZED_LOSS_LIMIT` | `float` | Live realized-loss hard stop threshold |
| `_LIVE_UNREALIZED_LOSS_LIMIT` | `float` | Live unrealized-loss hard stop threshold |
| `_KILL_SWITCH_REASON` | `str` | Current kill-switch trigger reason |
| `_KILL_SWITCH_TRIGGER_DATE` | `str` | IST trading date for the current kill-switch activation |
| `_KILL_SWITCH_CONTEXT` | `Dict[str, Any]` | Trigger metrics used by `/api/risk-status` and hard-stop messaging |
| `_TRADING_MODE` | `str` | `"paper"` or `"live"` |
| `OPTION_LTP_CACHE` | `Dict[str, float]` | Live option LTPs from Dhan WS |
| `OPTION_TICK_TS` | `Dict[str, float]` | Monotonic receipt time per contract; stops require ticks newer than `_TICK_STALE_SECONDS` |
| `_GANN_PREMIUM_SEC_IDS` | `Dict[str, Set[str]]` | Gann ATM CE/PE security IDs kept subscribed for persisted premium charts |
| `_GANN_TRADE_ALERTED_KEYS` | `Set[str]` | Same-day de-dupe keys for Telegram-only top-confidence Gann trade alerts |
| `_POSITION_RISK` | `Dict[int, dict]` | In-memory canonical `sl` (manual **and** trailed) + `target` + trail state per position; never add a second stop key |
| `_EXIT_CLAIMS` | `Set[int]` | Positions with an exit in flight; guards against duplicate SELL orders |
| `_dhan_ws` | `DhanWebSocket` | Global Dhan WS reference |
| `_OI_SNAPSHOTS` | `Dict[str, list]` | OI heatmap snapshots keyed by symbol (max 60 each) |
| `_LIVE_POSITIONS_CACHE` | `Dict` | Short-lived Dhan broker positions cache used to suppress stale local OPEN rows in live mode |
| `_EXPIRY_CACHE` | `Dict` | 4-hour cache of expiry dates per symbol |
| `_RETRAIN_STATUS` | `Dict` | ML model retrain state |

---

## 6. Database Tables

| Table | Key Columns | Notes |
|-------|-------------|-------|
| `option_positions` | `id, symbol, option_type, strike, security_id, entry_ltp, exit_ltp, pnl, status, entry_time, exit_time, lot_size, num_lots, trade_mode` | `status`: `OPEN` / `CLOSED`; `trade_mode`: `paper` / `live` |
| `level_signals` | `id, symbol, direction, entry_price, target_price, sl_price, confidence, quality_score, timestamp, outcome, pnl_points` | Signal history |
| `app_settings` | `key TEXT PRIMARY KEY, value TEXT` | Kill switch + other persistent flags |
| `gann_premium_history` | `id, symbol, trade_date, snapshot_epoch, atm_strike, ce_ltp, pe_ltp` | Persisted intraday ATM CE/PE premium samples for Gann chart reloads |
| `live_trade_journal` | `id, order_id, request_tag, symbol, option_type, strike, transaction_type, quantity, order_status, avg_traded_price, updated_at` | Persisted live broker order audit for placement, polling, and exit flows |

---

## 7. Background Workers (started in `startup_event`)

All started with `asyncio.create_task()` — do not block the event loop:

| Worker | Frequency | Purpose |
|--------|-----------|---------|
| `_start_dhan_stream` | Continuous | Dhan WebSocket feed, auto-reconnects |
| `_option_subscription_worker` | 0.5s poll | Picks up pending OC subscription requests |
| `_position_ltp_sync_worker` | Every 2s | Syncs `OPTION_LTP_CACHE` → DB |
| `_auto_subscribe_open_positions` | Once on startup | Subscribe WS for open positions |
| `_auto_sl_target_worker` | Every 1s | Calls `_evaluate_managed_positions()` — stop / target / time / trailing pass |
| `_broker_reconcile_worker` | Every 5s | Dhan position reconcile, kept off the 1s stop loop |
| `_model_retrain_scheduler` | Daily at 09:00 IST | Auto-retrain XGBoost model |
| `_oi_snapshot_collector` | Every 5min | OI heatmap data during market hours |
| `_news_refresh_worker` | Every 10min | News + Telegram digest |
| `_gann_premium_snapshot_worker` | Every 3s | Persists live ATM CE/PE premiums for Gann premium chart history |
| `_gann_trade_alert_worker` | Every 15s in market hours | Evaluates top-confidence premium-center Gann setups and sends de-duped Telegram alerts |

---

## 8. API Route Groups

| Prefix | Purpose |
|--------|---------|
| `/api/candles` | OHLCV data |
| `/api/market-info` | EMA, VWAP, CPR, session levels, expiry info |
| `/api/levels` | ML-generated entry levels |
| `/api/zones` | S/R zone detection (no ML, fast) |
| `/api/option-chain` | Full option chain (REST) |
| `/api/positions` | CRUD for option positions |
| `/api/stats` | P&L stats (today + overall + performance) |
| `/api/equity-curve` | Daily equity curve data |
| `/api/backtest/*` | Backtest run + last result |
| `/api/oi-heatmap` | OI heatmap + snapshots |
| `/api/model/*` | ML model status, trigger retrain, set schedule |
| `/api/news` | News + sentiment |
| `/api/patterns` | TA-Lib pattern analysis |
| `/api/history` | Signal history |
| `/api/risk-*` | Kill switch, daily limit, position risk |
| `/api/live/*` | Live order placement and exit (Dhan orders) |
| `/api/trading-mode` | Get/set paper vs live |
| `/ws/stream/{symbol}` | Live index tick stream |
| `/ws/option-stream` | Live option LTP stream |

---

## 9. Security Rules (Non-Negotiable)

- **Always** use parameterized SQL — never string-format queries
- **Never** log or print credentials, tokens, or secrets
- `CORS allow_origins=["*"]` is known tech debt — do not widen it further
- `/ws/option-stream` has no auth — known TODO, do not remove existing guards
- No rate limiting yet — known TODO

---

## 10. Known Tech Debt (Don't Re-raise as New Issues)

- `webapp/app.py` is a ~3100-line god object — split into `services/` is planned
- `webapp/static/app.js` is a ~3300-line flat file — module split is planned
- WS reconnect uses fixed 3s backoff (no exponential retry yet)
- `allow_origins=["*"]` — needs restriction to localhost/known domain
- `/ws/option-stream` — needs token auth
- No DB indices on `symbol`, `status`, `exit_time` columns yet
- Option chain table renders all 265 strikes — virtual scroll is a TODO

---

## 11. Working Rules for AI Agents

1. **Read before writing** — always read the relevant file section before editing
2. **Syntax check after every Python edit**: `.venv\Scripts\python.exe -c "import ast; ast.parse(open('webapp/app.py', encoding='utf-8').read()); print('OK')"`
3. **Bump cache version** after any CSS or JS edit — update `?v=N` in `index.html`
4. **Use `multi_replace_string_in_file`** for multiple independent edits in the same file — not sequential single-replaces
5. **No speculative reads** — don't search/read files unless you have a specific reason
6. **Don't add docstrings, comments, or type hints** to code you didn't change
7. **Don't refactor beyond the task** — scope creep wastes tokens and breaks things
8. **When replacing strings**, include 3-5 lines of unchanged context before and after
9. **IST** — never rebuild `timezone(timedelta(hours=5, minutes=30))` inline; use `IST`
10. **DB path** — never write `"data/trading_metrics.db"` inline; use `DB_PATH`
11. **No import-time or event-loop blocking network I/O** — move startup fetches out of module import, and wrap blocking Dhan REST calls inside async workers with `asyncio.to_thread(...)`
12. **Raw Dhan option-chain lookups** — use the same multi-format strike key lookup as `_get_strike_data(...)`, read option sides from raw `ce`/`pe` keys, use `NSE_FNO`/`BSE_FNO` for option historical candles, and keep BANKNIFTY expiry/option-chain lookups on underlying `25` with segment `IDX_I` (not `99926000` / `NSE_FO`)
13. **OI heatmap symbol routing** — `/api/oi-heatmap` and `_oi_snapshot_collector` must call `_get_nearest_expiry(symbol)` for the requested symbol and keep `_OI_SNAPSHOTS` symbol-scoped; defaulting to NIFTY expiry breaks SENSEX/BANKNIFTY OI data
14. **Gann session seed capture** — resolve index first-5m seed from the current trading session by filtering 2-day intraday candles to today's IST date before taking the first row; never trust the first row of a rolling 1-day candle window
15. **Saved backlog tracking** — if the user explicitly asks to save or track a backlog, use `BACKLOG.md` at repo root and keep entries to one short line per item; do not dump exploratory notes there
16. **Option-chain multi-tab churn** — repeated `/api/option-chain` fetches from multiple tabs must not flap Dhan WS option subscriptions; skip unsubscribe/resubscribe when the requested security-id basket already matches `_oc_subscribed_ids`

---

## 12. Update Protocol — When to Edit This File

This file is the project's **institutional memory**. Update it whenever a task introduces something that future agents must know.

### Update this file when:
| Trigger | What to add |
|---------|-------------|
| New module-level constant or utility added | Add to Section 4 (Patterns) or Section 5 (Global State) |
| New DB table or column added | Update Section 6 (Database Tables) |
| New background worker added | Update Section 7 (Workers) |
| New API route or route group added | Update Section 8 (API Routes) |
| A bug is fixed that had a non-obvious root cause | Add a DON'T rule in Section 4 or Section 11 |
| A new CSS variable is added to `:root` | Update the CSS variables table in Section 4 |
| Known tech debt is resolved | Remove it from Section 10 |
| A new security constraint is established | Add to Section 9 |

### Do NOT update this file for:
- One-off feature implementations that don't introduce a reusable pattern
- Temporary workarounds or hotfixes that will be reverted
- Task-specific details that only matter for the current session

### How to update:
- **Be concise** — one line per fact where possible
- **Be concrete** — bad: "use the helper"; good: `call _persist_kill_switch(True/False)`
- **Verify first** — only document patterns that are already implemented and working in code
