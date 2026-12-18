# Setup Engines (pluggable)

Two stamp engines share the same data plane (1m/5m candles, A-Zone/CPR, OC greeks,
m1 permission brain, cockpit / auto_live). Switch with env — no code edit.

## Switch

```bash
# Classic Gann square E→T (default)
ACTIVE_SETUP_ENGINE=gann_square

# Pricing-native Δ/γ ticket (no Gann levels)
ACTIVE_SETUP_ENGINE=pricing_native
```

**UI:** header dropdown **Engine** (next to LIVE status) sets a **runtime override**
via `POST /api/gann/setup-engine?engine=...` (no `.env` rewrite; lasts until process restart).

Legacy alias (if `ACTIVE_SETUP_ENGINE` unset and no UI override): `TICKET_ENGINE=...`.

Priority: **UI override > env `ACTIVE_SETUP_ENGINE` > `TICKET_ENGINE` > `gann_square`**.

## Engines

| Name | Package | Ticket source | Permission |
|------|---------|---------------|------------|
| `gann_square` | [`gann/engines/gann_square/`](../gann/engines/gann_square/) | Gann ladder E→T via `square_scalp` | m1 + square confirm |
| `pricing_native` | [`gann/engines/pricing_native/`](../gann/engines/pricing_native/) | `pricing_oracle` Δ/γ | m1 only (soft RICH/thin alerts) |

Orchestrator dispatch: [`signal_orchestrator._stamp_square_scalp`](../gann/signal_orchestrator.py) → `get_active_engine().stamp(ctx)`.

Packet always sets `active_engine`. Cockpit / auto_live read that field (not env) for ticket preference.

## Layout

```text
gann/engines/
  __init__.py           # registry
  protocol.py           # EngineContext
  common.py             # shared m1 / regime prep
  gann_square/engine.py
  pricing_native/engine.py
gann/pricing_oracle.py  # math only — used by pricing_native
gann/square_scalp.py    # untouched Gann math — used by gann_square
```

## Related

- [PRICING_NATIVE_BUBBLE.md](./PRICING_NATIVE_BUBBLE.md)
- [OPEN_POSITION_SL_ABORT_PLAN.md](./OPEN_POSITION_SL_ABORT_PLAN.md)
- [BUBBLE_ARCHITECTURE.md](./BUBBLE_ARCHITECTURE.md)
