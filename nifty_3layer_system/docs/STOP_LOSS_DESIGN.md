# Stop loss and trailing (Indian index options)

This is the finalised design. It is app-managed: no broker-native SL order exists,
so the dashboard must stay running for stops to fire.

## One stop line

There is exactly **one** stop per position: `_POSITION_RISK[pos_id]["sl"]`.

- It starts below entry as the protective stop.
- You may drag it anywhere below the live premium, including **above entry**, to lock profit.
- The trailing engine ratchets that same value upward. There is no second `trailing_sl` field; old state files are migrated on load.

The chart line, the SL badge, the position SL input and the exit check all read and
write that one value, so what you see is what will execute.

## Validation

`POST /api/set-position-risk` accepts an `sl` when:

| Rule | Reason |
|------|--------|
| `sl > 0` | A zero/negative premium stop is meaningless |
| `sl < current premium` | A stop at or above price is already hit and would exit instantly |

Entry price is **not** a limit. If no premium is known yet (no tick and no synced
price), a lock above entry is refused because it cannot be validated; a protective
stop below entry is still allowed.

## Trailing rules

Implemented in `webapp.app.compute_trailed_sl()` and covered by
`tests/test_trailing_sl.py` + `tests/test_stop_engine.py`.

| Parameter | Value | Purpose |
|-----------|-------|---------|
| `_TRAIL_ARM_PCT` / `_TRAIL_ARM_ABS` | 15% of entry, min ₹8 | Trailing stays off until the move is real |
| `_TRAILING_SL_PCT` | 25% of the move from entry | Locks a modest share, leaves room to breathe |
| `_TRAIL_BUFFER_PCT` | 8% under the last print | The stop can never sit on top of price |
| `_TRAIL_CONFIRM_TICKS` | 3 fresh ticks | A single spike print cannot lift the stop; the confirmed high is the level that **held**, not the spike tip |
| `_TRAIL_STEP_FRACTION` | 50% of the remaining gap per update | The stop eases up instead of jumping in one tick |
| `_TRAIL_MIN_STEP` | ₹0.05 | Ignores sub-tick churn |

The stop only ever moves up. A pullback never lowers it.

Why this shape: weekly NIFTY/BANKNIFTY/SENSEX premiums routinely spike and
mean-revert several percent within seconds. The earlier settings (arm at 10%, lock
50%, 4% buffer, no spike confirmation) placed the first trailed stop close under a
spike high, so the next normal pullback exited the trade immediately.

## Feed freshness

Every tick is stored with a monotonic receipt time (`OPTION_TICK_TS`). Trailing and
exits require a tick newer than `_TICK_STALE_SECONDS` (3s):

- A frozen or missing feed **freezes** the stop; it does not fire on an old price.
- Entry/fill prices seed the display cache only, never the tick timestamp.
- Stale positions are flagged (`feed_stale`) and re-subscribed automatically.

Open-position contracts stay subscribed regardless of which option chain the UI is
showing, are rebuilt after every WebSocket reconnect, re-checked by a watchdog every
~10s, and subscribed after broker imports.

## Exits

Exits are claimed per position, so the stop worker, a manual exit click and the kill
switch can never submit two SELL orders. A rejected exit backs off 5s before retrying.

## Observability

`GET /api/risk-status` returns the active tuning, each managed position's stop state
(`sl`, `sl_source`, `trail_high`, `trail_armed`) and its feed health (`tick_age_seconds`,
`subscribed`, `fresh`, `exit_in_flight`). Trail raises are logged as
`↗ Trail <side> <strike> (id N): SL ₹x → ₹y` and pushed to the UI as `sl_update`.

## Tuning

Change the constants at the top of `webapp/app.py` (a smaller `_TRAILING_SL_PCT` or a
larger `_TRAIL_BUFFER_PCT` gives more room; the reverse locks profit faster) and rerun:

```bash
./.venv/bin/python -m pytest tests -q
```
