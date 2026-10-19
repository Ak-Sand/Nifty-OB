# Bubble Architecture

Detailed documentation of the live square-scalp bubble stack: 1-minute–driven
permission and timing, CPR/A-Zone as magnets, MoveBubble + gann one-square
execution, and cockpit Tape commentary for audit.

This matches the implementation as of the m1 setup engine integration
(`gann/m1_setup_engine.py` as primary prep gate).

---

## 1. What the system is trying to do

**Goal:** Catch a short index move (usually under an hour) that expands option
premium by **exactly one gann square** (LIMIT at root `E` → next square `T`).

**Design bet:** Direction and timing for that square come from **continuous
index 1m analysis at known levels**, not from waiting for finished 15m/1H bars.

| Layer | Role |
|-------|------|
| A-Zone ladder (from 1H history) | **Map / magnets** — day bands and edges |
| CPR (S1/R1/TC/BC/pivot…) | **Day magnets** |
| OB + OI + volume on 1m | **Evidence** at those magnets |
| 1m engine | **Brain** — side, level state, next-15×1m box, bubble gates, commentary |
| MoveBubble + square_scalp | **Execution envelope** — room, gann E→T, no-chase, LIMIT |
| Cockpit strip | **Human audit** — live “Tape” every poll |

**Explicitly removed as a hard gate:** 1H HH/HL trend permission (`trend_block_*`).
1H structure may still be shown as info; it does **not** block CE/PE.

---

## 2. End-to-end data flow

```text
Dashboard / gann router (order-blocks live path)
  │
  ├─ fetch 5m candles (OB, A-Zone phase, legacy context)
  ├─ fetch 1m candles (last ~120)  ← primary brain input
  ├─ CPR rules, order blocks, order flow / OI
  │
  ▼
signal_orchestrator.evaluate(...)
  │
  ├─ a_zone.evaluate_a_zone(...)     → ladder, active band, phase, soft side/continuation
  │                                     (1H trend no longer blocks buy_ok / setup_valid)
  │
  └─ _stamp_square_scalp(...)
        │
        ├─ m1_setup_engine.build_m1_setup(...)   ★ PRIMARY PREP
        │     magnets → nearest level → state machine
        │     → vol/OB/OI/micro score → next-15 forecast
        │     → bubble_state + allow_5m_arm / allow_1m_entry + commentary
        │
        ├─ bubble_prep_15m (legacy, debug only; H1 gate always ALLOW)
        │
        └─ square_scalp.evaluate_best_side(..., bubble_prep=m1)
              ├─ build_move_bubble (bubble window from A-Zone phase/location)
              ├─ demote ACTIVE→PREPARE if !allow_5m_arm
              ├─ block entry if !allow_1m_entry
              └─ option 1m pullback + OB at gann E, no chase → ok / reason
  │
  ▼
packet: m1_setup, bubble_15m (= m1), move_bubble, square_scalp, a_zone, cockpit
  │
  ▼
cockpit_view.project → UI strip: 1m row + Tape commentary + Bubble + Plan
```

### Key files

| File | Responsibility |
|------|----------------|
| `gann/m1_setup_engine.py` | 1m brain |
| `gann/signal_orchestrator.py` | Wire candles → m1 → square_scalp → packet |
| `gann/square_scalp.py` | MoveBubble + gann square entry rules |
| `gann/a_zone.py` | Day ladder / phases; `_trend_allows` always true for CE/PE |
| `gann/bubble_prep_15m.py` | Legacy 15m prep (H1 permission forced ALLOW) |
| `gann/cockpit_view.py` | Cockpit DTO + rules checklist |
| `webapp/static/app.js` | Strip UI (1m + Tape rows) |
| `webapp/routers/gann.py` | Fetches `interval=1` index candles into `evaluate` |

---

## 3. Magnets (where 1m “looks”)

`collect_magnets()` builds a price list from:

1. **CPR** — S1/S2, R1/R2, pivot, TC, BC (flat keys or `structure.key_levels` like `S1`, `R1`)
2. **A-Zone active band** — `AZ↓` (low), `AZ↑` (high)
3. **OI walls** — support / resist from OI structure / cpr_rules
4. **Order blocks** — mid of zone (soft)

Near-duplicate prices within **`M1_MERGE_PTS` (default 8)** are merged; CPR/AZ
win over OB for the label.

Each poll picks **`nearest_magnet(spot)`** — that is the **event level `L`** for
the state machine.

---

## 4. Index 1m level state machine

On closed (prefer closed) 1m bars vs level `L`
(tolerance ≈ `max(3, price × 0.00035)` or a fraction of ATR):

```text
WATCH → PRESS → BREAK → HOLD_BEYOND → RETEST → REJECT
                                              ↘ RECLAIM (abort continuation)
```

| State | Meaning (simplified) |
|-------|----------------------|
| **WATCH** | Near level / touches; no sustained break |
| **PRESS** | Trading into level from one side |
| **BREAK** | Closes beyond + often expanding range |
| **HOLD_BEYOND** | ≥ `M1_HOLD_BARS` (default **3**) consecutive closes beyond |
| **RETEST** | Was beyond; price tags `L` from the break side |
| **REJECT** | Retest fails (close stays on break side) → continuation thesis |
| **RECLAIM** | Close back through against break → kill continuation |

Break side: **DOWN** → lean **PE**; **UP** → lean **CE**.

Classic chart story: break S1 → hold → retest as resistance → reject → put.

---

## 5. Supporting 1m reads

- **ATR₁ₘ** — average true range ~14 bars; sizes travel and tolerance
- **Volume spike** — last vol ≥ ~1.6× median of prior window
- **Micro bias** — short HH/HL vs LH/LL on ~12 bars → UP / DOWN / CHOP
- **OB align** — nearby OB geometry/type agrees with CE/PE
- **OI align** — wall at level or RESISTIVE/SUPPORTIVE context

---

## 6. Confluence score

`score_setup()` (arm/active thresholds are env-tunable):

| Evidence | Points |
|----------|--------|
| Level in BREAK / HOLD / RETEST / REJECT | +2 |
| HOLD ≥ HOLD_BARS | +2 |
| REJECT (retest reject) | +2 |
| Volume spike | +1 |
| OB aligned | +1 |
| OI aligned | +1 |
| Next-15m travel room OK | +2 |
| Micro agrees with break | +1 |
| Path CHOP | −2 |
| RECLAIM | −2 |
| Room vs need_pts tight | −1 |

- **Arm threshold:** `M1_SCORE_ARM` default **6**
- **Active threshold:** `M1_SCORE_ACTIVE` default **7**

---

## 7. Next-15×1m forecast (“15m trend without waiting for a 15m candle”)

`forecast_next_15()` outputs:

| Field | Meaning |
|-------|---------|
| `bias` | CE / PE / NONE |
| `path` | CONTINUATION / MEAN_REVERT / CHOP |
| `range_lo` / `range_hi` | Probable index box for the next **15 ones** |
| `travel_ok` | Box width ≥ ~`1.2 × ATR₁ₘ` and continuation with a side |
| `confidence` | Soft 0–0.95 |
| `horizon_bars` | Always 15 |

That box is the **bubble’s index range thesis**. Premium expansion is expected
only if index can walk enough of that box for one square.

---

## 8. Bubble lifecycle (m1)

`bubble_lifecycle()` → `bubble_state`:

| State | Typical conditions |
|-------|-------------------|
| **IDLE** | CHOP / no side / reclaim |
| **FORMING** | PRESS / BREAK, score rising |
| **ARMED** | HOLD/RETEST, score ≥ ARM, travel_ok |
| **ACTIVE** | REJECT + score ≥ ACTIVE (preferred precise entry) |

Mapped to **prep gates** (what `square_scalp` understands):

| bubble_state | prep `status` | `allow_5m_arm` | `allow_1m_entry` | Intent |
|--------------|---------------|----------------|------------------|--------|
| ACTIVE | VALID | True | **True** | Entry allowed |
| ARMED | VALID | True | False* | Wait retest (*True if hold ≥ HOLD+2 — “already running”) |
| FORMING | PREPARE | False | False | Watch only |
| IDLE / CHOP | IDLE | False | False | No bubble thesis |

Also exposes: `commentary`, `score`, `evidence`, `level`, `forecast`,
`range_lo/hi`, `engine: "m1_setup"`.

Packet fields:

- `packet["m1_setup"]` — full m1 result
- `packet["bubble_15m"]` — same object used as primary prep (engine stamped `m1_setup`)
- Session keeps a thin `m1_setup` / `bubble_15m` snapshot for identity across polls

---

## 9. MoveBubble vs m1 prep (two cooperating layers)

### A) m1 prep (permission / timing)

Decides **whether** the square machine may arm and enter
(`allow_5m_arm`, `allow_1m_entry`, side).

### B) MoveBubble in `square_scalp.build_move_bubble`

Still uses **A-Zone phase + location + room vs need_pts**:

- Opens / keeps a bubble when phase/setup/location/space OK
- **Kills** on aggressive outside (unless continuation), invalid phase, no space
- Statuses: IDLE / PREPARE / ACTIVE / KILLED / EXPIRED / FILLED
- Computes **room_pts** vs **need_pts** for one square (premium E→T mapped to index via delta)

Then `evaluate_square_plan` applies m1 gates:

1. If prep denies `allow_5m_arm` and bubble is ACTIVE → demote to **PREPARE**
   (legacy reason strings may still say `wait_15m_prep`)
2. If prep denies `allow_1m_entry` → entry blocked (`wait_15m_break` / `wait_15m_entry`)
3. Side mismatch with prep soft-flags reason

### C) Precise entry (option 1m + gann)

Only when bubble active **and** m1 allows 1m entry:

1. Build gann ladder from seed; pick step `E`, next square `T`
2. Absolute SL (gann / A-Zone helper)
3. **No chase:** if premium LTP already past `E + tol` without confirmed pullback → `chase_past_gann`
4. Option **1m pullback** into `E` + premium OB near `E`
5. `p_next` / RR soft checks
6. Success reason: `square_entry_ok` → cockpit BUY path / auto LIMIT

**Unit of trade:** one square. Day/session fill can lock further bubbles
(`FILLED` / `bubble_filled`).

---

## 10. What A-Zone still does (and does not)

### Still does

- Day-frozen **ladder** from long 1H key history
- Active band edges on chart (AZ↓ / AZ↑)
- Phase machine (APPROACHING, EDGE_TOUCH, PULLBACK_OK, EDGE_REJECT, BREAK_OUT, …)
- Soft **continuation** when price is outside band (side hint for PE/CE)
- Room geometry for MoveBubble

### Does not

- Block CE because 1H is DOWN (or PE because 1H is UP)
- `_trend_allows` → always `True` if side is CE or PE

So A-Zone = **structure map**; m1 = **permission + timing**.

Legacy `bubble_prep_15m.h1_permission` also always returns **ALLOW** when side is
CE/PE (kept for debug / secondary line).

---

## 11. Cockpit: live commentary

Every poll, cockpit gets `m1_setup` / `bubble_15m` (same engine):

**1m row** — e.g.

```text
ACTIVE PE · CONTINUATION · CPR_S1@22440 · box 22380–22442 · sc 8 · ENTER
```

**Tape row** — full `commentary`, e.g.

```text
CPR_S1 reject → PE continuation [level_reject, hold_4, vol_spike, room_15m] · …
```

**Bubble row** — MoveBubble status / room

**Plan row** — strike, E → T, SL

**How to use it:** if Tape says HOLD/REJECT but price is chopping inside CPR with
no break, the processor is wrong — tune levels/thresholds, don’t “trust” BUY.

Rules checklist:

- **1m setup / next-15m** — live gate rule
- **1H map (info)** — non-blocking informational

---

## 12. Environment knobs (`m1_setup_engine`)

| Env | Default | Meaning |
|-----|---------|---------|
| `M1_SCORE_ARM` | 6 | Min score to ARMED |
| `M1_SCORE_ACTIVE` | 7 | Min score to ACTIVE on reject |
| `M1_HOLD_BARS` | 3 | Closes beyond for HOLD_BEYOND |
| `M1_LEVEL_TOL` | 0.00035 | Fractional level tolerance |
| `M1_MERGE_PTS` | 8 | Merge nearby magnets (pts) |
| `M1_MIN_TRAVEL_ATR` | 1.2 | Min forecast width vs ATR for `travel_ok` |

---

## 13. Ideal trade story (how pieces click)

1. Spot approaches CPR S1 / AZ edge → Tape: **PRESS / WATCH**
2. Cluster of 1m closes beyond + volume → **BREAK → HOLD_BEYOND**; forecast PE box
   under level → **FORMING / ARMED**
3. Price returns, tags level, rejects → **ACTIVE**, `allow_1m_entry=True`
4. MoveBubble ACTIVE with enough room; side PE
5. Premium pulls to gann **E** (not chased) → LIMIT → target next square **T**
6. Index walks the forecast box → premium expands one square → bubble **FILLED**

**Wrong path (system should refuse):** enter on the first break print mid-air, or
CE while 1m is holding below S1.

---

## 14. Mental model (one line)

**Magnets define where. 1m defines who is winning and the next-15m box.
MoveBubble + gann define one square. Cockpit Tape tells you if the brain is honest.**

---

## 15. Related tests

| Test module | Covers |
|-------------|--------|
| `tests/test_m1_setup_engine.py` | Magnets, level state, gates, H1-off, commentary |
| `tests/test_bubble_prep_15m.py` | Legacy prep; H1 no longer blocks |
| `tests/test_square_scalp.py` | MoveBubble / square entry |
| `tests/test_cockpit_view.py` | Cockpit projection / rules |

Run (from `nifty_3layer_system`):

```bash
.venv/bin/pytest tests/test_m1_setup_engine.py tests/test_bubble_prep_15m.py -q
```

---

## 16. Ops notes

- Restart the dashboard after pulling Python changes so `m1_setup_engine` and
  orchestrator wiring load.
- Live path must successfully fetch **1m index candles**; if fetch fails, the
  orchestrator falls back to recent 5m bars as a thin proxy (commentary still
  runs, but state quality is lower).
- Auto entry still respects LIMIT-at-root / no-chase / absolute SL on the square
  path (`auto_live_entry` + app cockpit buy hook).
- Set `BUBBLE_LOT_MODE=scale` when trading ≥2 lots to enable T1 scale-out.

---

## 17. Adaptive extensions (post m1 brain)

Stabilization layers added on top of the 1m engine:

1. **Magnet latch** — once PRESS/BREAK, lock Active Magnet ~15m (`locked_magnet`) until RECLAIM/expiry.
2. **Expansion capacity** — arm only if box/room ≥ `need_index_pts(E,T,δ) + slip`; else `EXPANSION_CAPACITY_INSUFFICIENT`.
3. **CVD-lite** — signed LTQ via LTP vs bid/ask (`gann/cvd_lite.py`); REJECT needs close location + delta/book pressure.
4. **Day regime** — IB 09:15–10:15 + OB/FVG + ATM ΔOI → `CHOP` (1 sq) / `TREND` (2–3) / `HIGH_MOMENTUM` (3–4) in `gann/day_regime.py`.
5. **Bubble chain** — conditional 15m timer; hit Tn extends toward T(n+1); stall / structure abort kills (`gann/bubble_chain.py`).
6. **Lot mode** — env `BUBBLE_LOT_MODE=binary|scale` (default binary): hard T1 on chop; trail BE on momentum; scale-out 65% at T1 when `scale`.
7. **Structure trail** — after T1, 1m fractal swing break on spot → `STRUCTURE_ABORT`.

Cockpit adds **Day** and **Chain** rows alongside **1m** / **Tape**.

### Pluggable setup engines

`ACTIVE_SETUP_ENGINE=gann_square|pricing_native` selects the stamp engine
(`gann/engines/`). Default remains **gann_square**. Pricing is a separate engine
and does not overlay Gann E→T. See [SETUP_ENGINES.md](./SETUP_ENGINES.md).

Env knobs (additional): `M1_MAGNET_LOCK_SEC`, `M1_EXPANSION_SLIP`, `M1_SPOT_NEAR_L_ATR`, `REGIME_*`, `BUBBLE_CHAIN_WINDOW_SEC`, `BUBBLE_LOT_MODE`, `BUBBLE_SCALE_EXIT_PCT`, `BUBBLE_BE_BUFFER`, `ACTIVE_SETUP_ENGINE`.

Open-position market abort / scale-out flatten:
[OPEN_POSITION_SL_ABORT_PLAN.md](./OPEN_POSITION_SL_ABORT_PLAN.md).
