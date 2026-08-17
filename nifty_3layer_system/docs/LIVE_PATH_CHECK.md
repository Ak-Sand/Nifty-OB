# Live path verification (2026-08-16)

App-managed SL + trailing SL architecture is unchanged. No broker-native SL orders.

## Smoke (running Mac dashboard)

| Check | Result |
|-------|--------|
| `GET /api/health` | OK |
| `GET /api/trading-mode` | `live`, `live_available: true` |
| `GET /api/live/funds` | OK — balance returned from Dhan |
| Place / exit / cancel routes present | Yes (`/api/live/place-order`, `/api/live/exit-order`, `/api/live/cancel-order`) |
| SL/trailing worker | Present — `_auto_sl_target_worker` → `_evaluate_managed_positions()` on the single `sl` line |

## Code-path walk

1. **Entry** — `place_live_order` → `DhanOrderClient.place_order` → poll / `confirm-fill` → local OPEN row, contract registered for ticks.
2. **Risk attach** — `POST /api/set-position-risk` writes the one canonical `sl` (+ optional `target`) to `position_risk.json`.
3. **Trail** — the worker ratchets that same `sl` upward via `compute_trailed_sl()`; the exit check reads the same value.
4. **Auto-exit** — on SL/target/time → claimed exit → `_execute_live_exit_order` SELL on Dhan.
5. **Sync** — `_sync_live_positions_with_broker` imports opens / closes ghosts when broker book fetch succeeds.

See `docs/STOP_LOSS_DESIGN.md` for the stop/trailing rules and tuning.

## Blocker fixed during this pass

- `DhanOrderClient.get_positions` / `get_orders` / `get_trades` previously returned `success: true` with empty lists on broker failure. Sync would treat that as a flat book and drop local rows + SL tracking. They now return `success: false` with an error so sync aborts safely.

## Known caveats

- Dashboard APIs are unauthenticated; bind is `0.0.0.0` by default.
- Stops exist only while the app + LTP stream are healthy (by design — no broker-native SL).
- Partial fills and live `add-to-position` without a broker BUY remain residual risks.
- Kill-switch evaluation can skip when the LTP cache is empty.
- Positions imported from the Dhan book carry no stop until one is set from the UI; `GET /api/risk-status` shows which open positions are unmanaged or stale.

Concurrent duplicate exits are no longer a risk: exits are claimed per position (`_EXIT_CLAIMS`), so the stop worker, a manual exit and the kill switch cannot each fire a SELL.

## No live money trades in CI

Automated tests mock Dhan. Manual entry/exit verification on a market day remains the operator’s responsibility before promoting a release to the trading Mac.
