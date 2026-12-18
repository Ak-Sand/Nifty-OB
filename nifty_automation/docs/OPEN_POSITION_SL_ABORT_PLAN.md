# Open-Position SL / Abort Plan

Status: **Implemented** — market flatten when `STRUCTURE_ABORT_AUTO=1` (default).

Trail SL still ratchets independently. Soft `exit_advice` is always set on abort signals.

---

## What exists now

| Signal | Behavior |
|--------|----------|
| Spot **RECLAIM** of locked magnet | Blocks new entries; **market flattens** open size when auto on |
| Chain **STALL_KILL** | Same |
| Chain **STRUCTURE_ABORT** | Same |
| Chain **trail_sl** | Ratchets open-position SL upward when trail > current SL |
| Premium hard SL / target | Existing app path |

Implementation:

- `gann/auto_live_entry.maybe_exit_open(...)` — detects abort + `should_flatten`
- `webapp/app.py` `_auto_cockpit_buy` — calls `_dispatch_managed_exit` with outcome tag
- Clears bubble chain / locked magnet via `signal_orchestrator.clear_bubble_session`

Disable flatten (advisory only):

```bash
STRUCTURE_ABORT_AUTO=0
```

---

## Scale mode (multi-lot) — when `BUBBLE_LOT_MODE=scale`

| Event | Action |
|-------|--------|
| Hit T1 | Sell 60–70% (`BUBBLE_SCALE_EXIT_PCT`, default 0.65) — partial sell still separate; full abort flattens remaining |
| Remainder | SL → `E + BUBBLE_BE_BUFFER` (default 2) via trail |
| STALL / STRUCTURE / RECLAIM | Flatten remaining |

Binary mode: hard T / SL; structure abort still flattens when auto on.

---

## SL hierarchy

1. **Spot structure** (after T1) — STRUCTURE_ABORT → market exit
2. **Spot reclaim** — RECLAIM → market exit
3. **Chain stall** — STALL_KILL → market exit
4. **Premium trail_sl** — ratchet only
5. **Hard premium SL** — safety net

---

## Related env

- `STRUCTURE_ABORT_AUTO` = `1` \| `0`
- `BUBBLE_LOT_MODE` = `binary` \| `scale`
- `BUBBLE_SCALE_EXIT_PCT` = `0.65`
- `BUBBLE_BE_BUFFER` = `2.0`
- `BUBBLE_CHAIN_WINDOW_SEC` = `900`
- `TICKET_ENGINE` = `pricing_native` \| `gann_square` — legacy alias; prefer `ACTIVE_SETUP_ENGINE` — see [SETUP_ENGINES.md](./SETUP_ENGINES.md)
- `ACTIVE_SETUP_ENGINE` = `gann_square` \| `pricing_native`

See also: [BUBBLE_ARCHITECTURE.md](./BUBBLE_ARCHITECTURE.md).
