# Local Trade Analytics

## Modes

| Mode | Source of truth | Capital | UI |
|------|-----------------|---------|-----|
| **PAPER** | Local `option_positions` + `trade_rounds` (`source=paper`) | Virtual **₹10,000** (`TJ_START_CAPITAL`) | Same Trader Journal as live |
| **LIVE** | Dhan trade book → `trade_fills` / `trade_rounds` | Dhan funds | Trader Journal + Sync Trades |

Paper validates the algo on real market ticks without real money. Promote only proven behavior to LIVE.

**Clean start:** Performance → **Reset Paper** (or admin API). After reset, Available = ₹10,000 and Realized today = ₹0. Hero cards use **today's** closed paper trades only; equity = start capital + all paper P&L since wipe.

**Min capture:** auto entry requires `MIN_TARGET_PTS` (default **20** premium points entry→target). Thin tickets return reason `target_lt_20pts`.

## Storage

SQLite: `data/trading_metrics.db`

| Table | Role |
|-------|------|
| `trade_fills` | Dhan trade-book fills (`source=dhan_tradebook`) |
| `trade_rounds` | Closed round trips (`source=paper` or `dhan_reconcile`) |
| `option_positions` | Live mirror + paper sim (`trade_mode`) |
| `live_trade_journal` | Live order audit (kept across paper reset) |

Backups: `data/backups/trading_metrics_<IST>.db`

## Reset paper (start clean at ₹10k)

Performance → **Reset Paper** (PAPER mode), or:

```bash
curl -X POST 'http://127.0.0.1:8000/api/admin/reset-analytics' \
  -H 'Content-Type: application/json' \
  -d '{"confirm":"RESET_ANALYTICS","scope":"paper","keep_live_journal":true,"force":true}'
```

Clears paper positions, paper rounds/fills, scalp/intelligence journals, resets adaptive weights + auto-fired locks. **Keeps** Dhan live ledger and `live_trade_journal`.

## APIs

| Endpoint | Purpose |
|----------|---------|
| `GET /api/trader-journal?mode=paper\|live` | Unified journal (paper = local @ 10k; live = Dhan) |
| `POST /api/admin/reset-analytics` | Backup + purge (`scope=paper` default) |
| `POST /api/live/sync-trades` | Live only — Dhan → fills/rounds |
| `GET /api/analytics/trades?source=paper` | Paginated rounds |
| `GET /api/analytics/summary?source=paper` | Win rate / PF / expectancy |
| `GET /api/analytics/export.csv?source=paper` | CSV |

## Env

```bash
TJ_START_CAPITAL=10000
TJ_COMPOUND_FROM=2026-10-06   # compounding ignores closed trades before this date
# TRADE_ANALYTICS_DB=data/trading_metrics.db
```

## Modules

- [`gann/trade_analytics.py`](../gann/trade_analytics.py) — schema, reset, pairing, `record_paper_round`
- [`gann/trade_reconcile.py`](../gann/trade_reconcile.py) — Dhan ingest (live)
