# Trade Rulebook

## Scope

This rulebook defines the first-phase Telegram-only MMM trade alerts.

- Seed time: 9:20 IST after the first 5-minute close is available.
- Index seed: first 5-minute index close.
- Premium seeds: first 5-minute ATM CE and ATM PE closes captured at the same time.
- Output: Telegram alert only when a top-confidence setup is ready.

## Core Anchors

### Index side

- Build the index Gann map from the 9:20 index seed.
- Use only index Gann support/resistance to detect trigger zones.

### Premium side

- Build the premium Gann map from the premium's first 5-minute close seed.
- The premium Gann center is the entry anchor.

Premium center formula:

$$
Center = (\lfloor\sqrt{Seed}\rfloor - 1)^2
$$

## Mandatory Confluence

All of the following must align for a valid setup:

1. Spot is near a valid index Gann support/resistance.
2. Writers at that zone are dominant in the expected direction.
3. The premium to be bought is near its own Gann center.
4. The opposite premium is near one of its first three 360-degree resistance values.
5. A matching fresh order block is present.

If any mandatory check fails, the result is `NO TRADE`.

## Writer Dominance

Use a 3-strike cluster around the nearest strike to the index Gann trigger.

### CE buy

- Spot must be near index support.
- PE writers must dominate the cluster.
- PE dominance default:
  - Total PE OI >= 1.25x total CE OI
  - Total PE OI change > 0
  - At least 2 of 3 strikes show positive PE buildup

### PE buy

- Spot must be near index resistance.
- CE writers must dominate the cluster.
- CE dominance default:
  - Total CE OI >= 1.25x total PE OI
  - Total CE OI change > 0
  - At least 2 of 3 strikes show positive CE buildup

## Valid Index Trigger Zone

- Use the nearest cardinal index Gann level.
- Spot must be within 0.10% of that level.
- For CE buy: valid support trigger.
- For PE buy: valid resistance trigger.

## Valid Premium Positioning

### Bought premium

- Must be near its own Gann center.
- Default threshold: within max(₹3, 2.5%) of center.
- Center is the entry anchor.

### Opposite premium

- Must be near one of its first three 360-degree resistance values.
- Default threshold: within max(₹3, 3%) of the matched 360 target.
- It should not be cleanly accepting above that matched 360 target.

## Order Block Rule

Order block is mandatory.

### CE buy

- Require a fresh bullish order block aligned with the index support zone.

### PE buy

- Require a fresh bearish order block aligned with the index resistance zone.

Default alignment:

- Best: OB midpoint within 0.30% of the index trigger
- Acceptable: OB midpoint within 0.50%

## Entry Logic

### CE buy

1. Spot reaches a valid index Gann support.
2. PE writers dominate that zone.
3. CE premium is near its Gann center.
4. PE premium is near one of its 360-degree resistance targets.
5. A bullish order block is aligned.
6. Entry = CE premium center.

### PE buy

1. Spot reaches a valid index Gann resistance.
2. CE writers dominate that zone.
3. PE premium is near its Gann center.
4. CE premium is near one of its 360-degree resistance targets.
5. A bearish order block is aligned.
6. Entry = PE premium center.

## Stop Loss

Stop loss is premium-side only.

Formula:

$$
SL = (\sqrt{Center} - 2)^2
$$

- Use the premium center/entry only.
- Do not derive SL from the index chart.

## Targets

Targets are the first three 360-degree expansions above the premium center.

$$
T1 = (\sqrt{Center} + 1)^2
$$

$$
T2 = (\sqrt{Center} + 2)^2
$$

$$
T3 = (\sqrt{Center} + 3)^2
$$

All targets are premium-side only.

## Telegram Output

When a setup is valid, Telegram should include:

- Symbol
- Side
- Confidence
- Index trigger level
- Writer dominance summary
- Premium center/entry
- Opposite premium 360 target match
- Order block summary
- Entry
- SL
- T1
- T2
- T3
- Short reason lines

If no setup is valid, Telegram stays quiet in phase 1.