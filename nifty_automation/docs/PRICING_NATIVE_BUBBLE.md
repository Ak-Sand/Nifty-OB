# Pricing-Native Bubble Ticket

**Status:** Implemented (soft alerts + ticket authority). Structure engines still own permission.

## Goal

Index structure (m1 / magnets / CVD-lite / regime) decides **if** and **which side**.

When `ACTIVE_SETUP_ENGINE=pricing_native`, the **pricing_native** pluggable engine
(`gann/engines/pricing_native/`) owns **entry, T1, target, and SL** from live option
premium and index runway — **not** Gann square E→T.

The Gann path (`ACTIVE_SETUP_ENGINE=gann_square`, default) is a separate engine and
is not modified by pricing.

See [SETUP_ENGINES.md](./SETUP_ENGINES.md).

## Contract

| Layer | Role |
|--------|------|
| m1 + magnets + REJECT | Permission / timing (`allow_1m_entry`) |
| `pricing_oracle.build_ticket` | Premium levels + soft tags (pricing engine only) |
| Soft / hard alerts | `CHEAP`/`RICH` soft; **`thin_runway` / `low_rr` hard-block** ticket (`available=False`) when `PRICING_HARD_ECON=1` |
| `auto_live_entry` | LIMIT + `set_risk` from pricing ticket when `active_engine=pricing_native` |
| Structure abort | Market flatten on RECLAIM / STALL / STRUCTURE when `STRUCTURE_ABORT_AUTO=1` |

## Math

```text
expected_dP ≈ need_pts × |Δ| + ½ γ × need_pts²  − slip
T1     = entry + t1_frac × expected_dP
target = entry + expected_dP
sl_pts ≈ invalidation_index × |Δ| (+ γ term)
sl     = entry − sl_pts
```

`need_pts` prefers: locked magnet distance → A-Zone `room_pts` → m1 `required_pts` (not gann `(T−E)/δ`).

Fairness (soft): bid/ask location and optional BS mid when IV is present → `CHEAP` | `FAIR` | `RICH`.

## Env

| Var | Default | Meaning |
|-----|---------|---------|
| `ACTIVE_SETUP_ENGINE` | `gann_square` | `gann_square` \| `pricing_native` |
| `TICKET_ENGINE` | (legacy) | Alias if `ACTIVE_SETUP_ENGINE` unset |
| `PRICING_MIN_DP` | `12` | Min premium ΔP — below → thin_runway (**hard block**) |
| `PRICING_T1_FRAC` | `0.65` | Partial target fraction |
| `PRICING_MIN_RR` | `0.8` | Min R:R — below → low_rr (**hard block**) |
| `PRICING_SLIP_PTS` | `1` | Subtracted from expected ΔP |
| `PRICING_MIN_NEED_PTS` | `20` | Magnet distance must clear this or fall back to m1/room |
| `PRICING_HARD_ECON` | `1` | `1` = thin/low_rr unavailable; `0` = soft-only (legacy) |
| `STRUCTURE_ABORT_AUTO` | `1` | Market flatten on structure abort |

## Files

- `gann/engines/pricing_native/` — pluggable engine
- `gann/pricing_oracle.py` — pure oracle math
- `gann/engines/gann_square/` — untouched Gann engine
- `gann/signal_orchestrator.py` — dispatches via `get_active_engine()`
- Cockpit UI — **Price** Tape row when `active_engine=pricing_native`

## Flip engines

```bash
ACTIVE_SETUP_ENGINE=pricing_native
# or back:
ACTIVE_SETUP_ENGINE=gann_square
```

## Professional automation checklist

Done for this path:

- [x] Defined premium entry / target / SL from live greeks + runway
- [x] Soft economics alerts on Tape
- [x] Auto entry uses pricing ticket when engine on
- [x] Structure abort can market-flatten open size

Still operator-owned:

- Paper → small size → scale
- Daily loss / kill switch (existing)
- Forward calibration of Δ/γ freshness and min ΔP
