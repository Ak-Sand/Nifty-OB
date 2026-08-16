# Live path verification (2026-08-16)

App-managed SL + trailing SL architecture is unchanged. No broker-native SL orders.

## Smoke (running Mac dashboard)

| Check | Result |
|-------|--------|
| `GET /api/health` | OK |
| `GET /api/trading-mode` | `live`, `live_available: true` |
| `GET /api/live/funds` | OK — balance returned from Dhan |
| Place / exit / cancel routes present | Yes (`/api/live/place-order`, `/api/live/exit-order`, `/api/live/cancel-order`) |
| SL/trailing worker | Present — `_auto_sl_target_worker` uses `trailing_sl` or `sl` on the same risk line |

## Code-path walk

1. **Entry** — `place_live_order` → `DhanOrderClient.place_order` → poll / `confirm-fill` → local OPEN row.
2. **Risk attach** — `POST /api/set-position-risk` writes `sl` / `trailing_sl` / `target` to `position_risk.json` (same line for trail).
3. **Trail** — worker ratchets `trailing_sl` up after +10% arm; exit still uses that price as the stop.
4. **Auto-exit** — on SL/target/time → `_execute_live_exit_order` SELL on Dhan.
5. **Sync** — `_sync_live_positions_with_broker` imports opens / closes ghosts when broker book fetch succeeds.

## Blocker fixed during this pass

- `DhanOrderClient.get_positions` / `get_orders` / `get_trades` previously returned `success: true` with empty lists on broker failure. Sync would treat that as a flat book and drop local rows + SL tracking. They now return `success: false` with an error so sync aborts safely.

## Known caveats (deferred — not SL redesign)

- Dashboard APIs are unauthenticated; bind is `0.0.0.0` by default.
- Stops exist only while the app + LTP stream are healthy.
- Partial fills / concurrent exits / live `add-to-position` without a broker BUY remain residual risks.
- Kill-switch evaluation can skip when LTP cache is empty.

## No live money trades in CI

Automated tests mock Dhan. Manual entry/exit verification on a market day remains the operator’s responsibility before promoting a release to the trading Mac.
