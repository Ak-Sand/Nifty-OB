# Trade Intelligence Rulebook

The MMM signal card wraps the existing Gann/order-block candidate with an
explainable intraday lifecycle. It is decision support, not a profit guarantee.

## Lifecycle

- `DATA_STALE`: index WebSocket is older than 8 seconds, ATM premium tape is
  older than 10 seconds, or the tape has not collected enough samples.
- `NO_TRADE`: data is fresh but the candidate fails session, tape, location, or
  contradiction gates.
- `PREPARE`: a setup/reversal is forming but confirmation has not held for
  enough fresh evaluations.
- `ENTER`: the existing candidate passed all hard gates, or a side reversal
  completed the required `INVALIDATED → PREPARE → ENTER` sequence.
- `HOLD`: an open position's thesis remains intact.
- `EXIT`: advisory warning that the open thesis is invalidated.
- `INVALIDATED`: the old CE/PE candidate lost its BE/CPR thesis. It is never
  allowed to flip directly into an opposite entry.

## Execution safety

The intelligence layer never places or exits an order.

- Only the canonical app-managed SL line automatically closes a normal trade.
- Target and time-exit hits set an advisory flag; they do not flatten.
- `EXIT` on the card is advisory; exit manually or let the SL line manage risk.
- The existing kill switch remains an emergency flatten path.

This means the Mac, dashboard process, internet connection, and Dhan price feed
must remain healthy for the app-managed SL to work.

## Input precedence

1. Fresh index WebSocket tick (REST/candle spot is not accepted for ENTER).
2. **Gann `build_trade_decision` is the trade signal** — BUY / WATCH / SIT OUT and the strike ticket.
3. Server-owned ATM CE/PE history for reference meters only (CE vs PE bar).
4. Previous-session index CPR and premium CPR (reference + invalidation context).
5. Current-session VWAP and 09:15–09:30 opening range.
6. XGBoost timing direction as a soft vote only.

The intelligence wrap may overlay HOLD/EXIT on an open position and applies a 15-minute
dwell so the Gann chip does not twitch every poll. It does **not** veto a Gann BUY because
30-second CE/PE premium moved.

## CPR and location

Index and CE/PE premium CPR use the previous completed session's high, low, and
close. CPR adds location, target, and invalidation context; it does not replace
Gann, BE, OB, OI, VWAP, or the opening range.

- Above TC: bullish location.
- Below BC: bearish location.
- Inside CPR: range/chop warning.
- Nearby CPR/VWAP/opening-range levels enter the existing scalp-window level
  selection.
- Premium CPR's next reachable level is shown as an advisory target.

## Reversal rule

A PE-to-CE switch requires:

1. Index touches BE-/CPR support.
2. Three fresh evaluations hold above the reclaimed level.
3. CE gains at least 1% over 30 seconds, PE is no stronger than 0.5%, and CE
   leads PE by at least 2 percentage points.
4. Confirmation tape does not contradict the fast move.
5. The card first invalidates PE, then shows PREPARE CE, then ENTER CE.

CE-to-PE is the exact inverse at BE+/CPR resistance. This hysteresis prevents a
single premium spike from immediately flipping the signal.

## Sessions (IST)

- Opening, 09:15–10:30: no entry in the first five minutes; stronger
  confirmation is shown around narrow CPR.
- Midday, 10:30–13:30: level-to-level policy; inside-CPR contradictions are
  visible.
- Closing, 13:30–15:30: manage continuation/unwind; no fresh entries in the
  final ten minutes.

## ML policy

XGBoost is one confidence vote. It cannot create an entry and cannot veto a
fully confirmed deterministic setup. Missing or failed ML leaves the rule
engine operational.

## Journal and calibration

`trade_intelligence_journal` records every lifecycle state (rate-limited to one
state/side/strike row per minute), the full evidence snapshot, session,
confidence, confluence, and linked position outcome. Actual closes are linked
from the same trade-close path used by the scalp offer journal.

`GET /api/gann/intelligence-calibration?symbol=NIFTY` reports read-only
per-session/per-side results. Auto-tuning is disabled. Threshold changes remain
operator-reviewed until at least 30 closed ENTER samples exist and offline
validation supports a change.
