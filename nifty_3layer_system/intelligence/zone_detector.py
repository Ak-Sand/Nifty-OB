"""
ZONE DETECTOR: Predictive Support/Resistance & Supply/Demand Zone Identification
=================================================================================

Transforms the system from REACTIVE (entry = current_price always) to PREDICTIVE:

  OLD (Reactive)  → "Generate" → Entry = current_price, SL/Target from ATR
  NEW (Predictive) → Identify S/R & Supply/Demand zones first →
                     Only when price REACHES a zone → calculate Entry, Target, SL

Zone Sources (in priority order):
  1. Volume Profile HVN (High Volume Nodes)  — strongest magnetic zones
  2. Volume Profile POC / VAH / VAL          — institutional reference levels
  3. Supply/Demand Zones (impulse-base detection) — smart money footprints
  4. Swing High / Low clusters               — market memory (multi-touch levels)
  5. CPR / Classic Pivot levels              — widely-watched intraday levels

Proximity Logic:
  - ZONE_PROXIMITY_PCT = 0.25% of price (configurable via class attribute)
  - At NIFTY ≈ 23 000: ≈ 57 pts
  - Price within that distance of ANY zone  → system_state = "ZONE_TRIGGERED"
  - Price outside all zone proximities      → system_state = "SCANNING"

Usage:
    from intelligence.zone_detector import ZoneDetector

    detector  = ZoneDetector()
    zones     = detector.detect_zones(df, vol_profile=vp, cpr_data=cpr)
    zone_ctx  = detector.get_zone_context(current_price, zones)

    if zone_ctx['is_zone_triggered']:
        trigger_zone = zone_ctx['trigger_zone']
        # → run full ML pipeline with zone-based SL/Target
    else:
        # → return SCANNING state; show zones on chart
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from typing import Dict, List, Optional, Tuple
from loguru import logger


class ZoneDetector:
    """
    Identifies and monitors S/R and Supply/Demand zones from raw OHLCV data.

    The detector is intentionally self-contained: it does not import other
    project modules (no circular-import risk) and recalculates ATR/CPR
    from the OHLCV DataFrame when needed.
    """

    # ── Tunable Parameters ────────────────────────────────────────────────────
    ZONE_PROXIMITY_PCT    = 0.0025   # 0.25 % → ~57 pts at NIFTY 23 000
    MIN_IMPULSE_FACTOR    = 1.5      # candle body ≥ 1.5 × ATR → impulse candle
    BASE_LOOKBACK         = 5        # candles to examine for the S/D base
    MAX_ZONE_DISTANCE_PCT = 0.030    # drop zones >3 % away from current price
    MERGE_THRESHOLD_ATR   = 0.40     # merge zones within 0.40 × ATR of each other

    # ── Visual Colours for Frontend Chart Rendering ───────────────────────────
    ZONE_COLORS: Dict[str, str] = {
        "RESISTANCE": "rgba(239, 83, 80, 0.25)",    # red
        "SUPPLY":     "rgba(239, 83, 80, 0.20)",    # light red
        "SUPPORT":    "rgba(38, 166, 154, 0.25)",   # green
        "DEMAND":     "rgba(38, 166, 154, 0.20)",   # light green
    }

    # ── Human-Readable Source Labels ──────────────────────────────────────────
    SOURCE_LABELS: Dict[str, str] = {
        "VP_POC":     "Volume POC",
        "VP_VAH":     "Value Area High",
        "VP_VAL":     "Value Area Low",
        "VP_HVN":     "High Volume Node",
        "SD_ZONE":    "Supply/Demand Zone",
        "SWING_HIGH": "Swing Resistance",
        "SWING_LOW":  "Swing Support",
        "CPR_PIVOT":  "Daily Pivot",
        "CPR_TC":     "CPR Top Central",
        "CPR_BC":     "CPR Bottom Central",
        "CPR_R1":     "CPR R1", "CPR_R2": "CPR R2", "CPR_R3": "CPR R3",
        "CPR_S1":     "CPR S1", "CPR_S2": "CPR S2", "CPR_S3": "CPR S3",
    }

    # ══════════════════════════════════════════════════════════════════════════
    # PUBLIC: Main Detection Pipeline
    # ══════════════════════════════════════════════════════════════════════════

    def detect_zones(
        self,
        df: pd.DataFrame,
        vol_profile: Optional[Dict] = None,
        cpr_data: Optional[Dict]    = None,
    ) -> List[Dict]:
        """
        Full zone-detection pipeline.

        Args:
            df:          OHLCV DataFrame (DatetimeIndex preferred; ≥ 50 candles).
            vol_profile: Output of ``VolumeProfile.build_profile()`` — optional
                         but strongly recommended for highest-quality zones.
            cpr_data:    CPR / Pivot dict (keys: pivot, tc, bc, r1, r2, r3,
                         s1, s2, s3) — auto-computed from df if not supplied.

        Returns:
            List of zone dicts sorted by distance from current price
            (nearest first).  Each zone contains:
            {
                zone_id, zone_type, price_level, zone_high, zone_low,
                strength (0-100), touch_count, source,
                distance_pts, distance_pct, is_above, is_proximate,
                zone_color, source_label
            }
        """
        if len(df) < 50:
            logger.warning("ZoneDetector: <50 candles — skipping zone detection")
            return []

        current_price = float(df["close"].iloc[-1])
        atr = self._calc_atr(df)
        if atr <= 0:
            logger.warning("ZoneDetector: ATR = 0 — cannot determine zone widths")
            return []

        logger.debug(f"ZoneDetector | price={current_price:.2f}  ATR={atr:.2f}")

        # ── Auto-compute CPR if not provided ──────────────────────────────────
        if cpr_data is None:
            cpr_data = self._compute_cpr(df)

        zones: List[Dict] = []

        # 1. Volume Profile zones (highest authority)
        if vol_profile:
            zones.extend(self._extract_vp_zones(vol_profile, current_price, atr))

        # 2. Supply/Demand zones (impulse-base detection)
        zones.extend(self._detect_sd_zones(df, atr))

        # 3. Swing High/Low clusters
        zones.extend(self._detect_swing_zones(df, atr))

        # 4. CPR / Pivot levels
        if cpr_data:
            zones.extend(self._extract_cpr_zones(cpr_data, current_price, atr))

        # ── Post-processing ───────────────────────────────────────────────────

        # Remove zones that are too far from current price to matter
        zones = [
            z for z in zones
            if abs(z["price_level"] - current_price) / current_price
            <= self.MAX_ZONE_DISTANCE_PCT
        ]

        # Merge overlapping / very-close zones
        zones = self._merge_nearby_zones(zones, atr)

        # Enrich each zone with computed metrics
        for z in zones:
            dist_pts = abs(current_price - z["price_level"])
            dist_pct = dist_pts / current_price
            z["distance_pts"]  = round(dist_pts, 2)
            z["distance_pct"]  = round(dist_pct * 100, 3)
            z["is_above"]      = z["price_level"] > current_price
            z["is_proximate"]  = dist_pct <= self.ZONE_PROXIMITY_PCT
            z["zone_color"]    = self.ZONE_COLORS.get(z["zone_type"], "rgba(128,128,128,0.2)")
            z["source_label"]  = self.SOURCE_LABELS.get(z["source"], z["source"])

        # Sort nearest-first
        zones.sort(key=lambda z: z["distance_pts"])

        n_prox = sum(1 for z in zones if z["is_proximate"])
        logger.info(
            f"ZoneDetector | {len(zones)} zones found | "
            f"{n_prox} proximate | ATR={atr:.1f}"
        )
        return zones

    # ══════════════════════════════════════════════════════════════════════════
    # PUBLIC: Zone Context & Proximity Check
    # ══════════════════════════════════════════════════════════════════════════

    def get_zone_context(self, current_price: float, zones: List[Dict]) -> Dict:
        """
        Analyse the zone landscape and return a structured trading context.

        Returns a dict with:
            is_zone_triggered   (bool)   — True if price is at/near any zone
            proximate_zones     (list)   — zones currently being touched
            nearest_resistance  (dict)   — closest zone above current price
            nearest_support     (dict)   — closest zone below current price
            all_above           (list)   — resistance zones, nearest-first (max 6)
            all_below           (list)   — support zones, nearest-first (max 6)
            trigger_zone        (dict)   — best zone to use for level generation
            trigger_direction   (str)    — 'BUY' or 'SELL' implied by trigger zone
            proximity_threshold_pts (float)
            proximity_threshold_pct (float)
            scan_message        (str)    — human-readable status
        """
        above = sorted(
            [z for z in zones if z["price_level"] > current_price],
            key=lambda z: z["distance_pts"],
        )
        below = sorted(
            [z for z in zones if z["price_level"] < current_price],
            key=lambda z: z["distance_pts"],
        )
        proximate = [z for z in zones if z.get("is_proximate", False)]

        # Sort proximate zones: strongest first
        proximate.sort(key=lambda z: z.get("strength", 0), reverse=True)

        # Best trigger zone + implied direction
        trigger_zone: Optional[Dict] = None
        trigger_direction: Optional[str] = None
        if proximate:
            best = proximate[0]
            trigger_zone = best
            if best["zone_type"] in ("SUPPLY", "RESISTANCE"):
                trigger_direction = "SELL"
            elif best["zone_type"] in ("DEMAND", "SUPPORT"):
                trigger_direction = "BUY"

        # Proximity threshold in absolute points
        prox_pts = round(current_price * self.ZONE_PROXIMITY_PCT, 1)

        # Human-readable scan message
        if proximate:
            z = proximate[0]
            scan_msg = (
                f"⚡ ZONE TRIGGERED: Price within {z['distance_pts']:.0f} pts of "
                f"{z['zone_type']} @ {z['price_level']} ({z['source_label']}). "
                f"Generating {trigger_direction} levels."
            )
        else:
            r_info = (
                f"{above[0]['price_level']} ({above[0]['source_label']}, "
                f"{above[0]['distance_pts']:.0f}pts)"
                if above else "None"
            )
            s_info = (
                f"{below[0]['price_level']} ({below[0]['source_label']}, "
                f"{below[0]['distance_pts']:.0f}pts)"
                if below else "None"
            )
            scan_msg = (
                f"📡 SCANNING: {len(zones)} zones active. "
                f"Nearest resistance: {r_info} | "
                f"Nearest support: {s_info}. "
                f"Trigger threshold: ±{prox_pts:.0f} pts."
            )

        return {
            "is_zone_triggered":       len(proximate) > 0,
            "proximate_zones":         proximate,
            "nearest_resistance":      above[0] if above else None,
            "nearest_support":         below[0] if below else None,
            "all_above":               above[:6],
            "all_below":               below[:6],
            "trigger_zone":            trigger_zone,
            "trigger_direction":       trigger_direction,
            "proximity_threshold_pts": prox_pts,
            "proximity_threshold_pct": round(self.ZONE_PROXIMITY_PCT * 100, 3),
            "scan_message":            scan_msg,
        }

    # ══════════════════════════════════════════════════════════════════════════
    # PRIVATE: Zone Source Extractors
    # ══════════════════════════════════════════════════════════════════════════

    def _extract_vp_zones(
        self, vol_profile: Dict, current_price: float, atr: float
    ) -> List[Dict]:
        """Extract zones from Volume Profile nodes (POC, VAH, VAL, HVN)."""
        zones: List[Dict] = []
        buf = max(atr * 0.25, 5.0)  # half-width (at least 5 pts)

        poc  = vol_profile.get("poc")
        vah  = vol_profile.get("vah")
        val  = vol_profile.get("val")
        hvns = vol_profile.get("hvn", [])

        # Point of Control — strongest single level
        if poc:
            zones.append(self._make_zone(
                zone_id=f"POC_{int(poc)}",
                zone_type="RESISTANCE" if poc > current_price else "SUPPORT",
                price_level=poc, half_width=buf * 1.0,
                strength=92, touch_count=5, source="VP_POC",
            ))

        # Value Area High
        if vah and vah != poc:
            zones.append(self._make_zone(
                zone_id=f"VAH_{int(vah)}",
                zone_type="RESISTANCE",
                price_level=vah, half_width=buf * 0.8,
                strength=75, touch_count=3, source="VP_VAH",
            ))

        # Value Area Low
        if val and val != poc:
            zones.append(self._make_zone(
                zone_id=f"VAL_{int(val)}",
                zone_type="SUPPORT",
                price_level=val, half_width=buf * 0.8,
                strength=75, touch_count=3, source="VP_VAL",
            ))

        # High Volume Nodes — strong S/R magnets
        for hvn in hvns:
            zones.append(self._make_zone(
                zone_id=f"HVN_{int(hvn)}",
                zone_type="RESISTANCE" if hvn > current_price else "SUPPORT",
                price_level=hvn, half_width=buf * 0.7,
                strength=82, touch_count=4, source="VP_HVN",
            ))

        return zones

    def _detect_sd_zones(self, df: pd.DataFrame, atr: float) -> List[Dict]:
        """
        Detect Supply / Demand zones from impulse-candle bases.

        Algorithm:
          1. Identify "impulse" candles: |close − open| ≥ MIN_IMPULSE_FACTOR × ATR
          2. For each impulse look back BASE_LOOKBACK candles to find the
             consolidation "base" immediately before the impulse.
          3. The base high/low defines the zone band:
             • Before a BULLISH impulse → Demand zone
             • Before a BEARISH impulse → Supply zone
        """
        if len(df) < self.BASE_LOOKBACK + 5:
            return []

        closes = df["close"].values
        opens  = df["open"].values
        highs  = df["high"].values
        lows   = df["low"].values
        n = len(df)

        impulse_thresh = atr * self.MIN_IMPULSE_FACTOR
        zones: List[Dict] = []

        for i in range(self.BASE_LOOKBACK + 1, n - 1):
            body = abs(closes[i] - opens[i])
            if body < impulse_thresh:
                continue

            is_bullish  = closes[i] > opens[i]
            base_start  = max(0, i - self.BASE_LOOKBACK)
            base_highs  = highs[base_start:i]
            base_lows   = lows[base_start:i]

            if len(base_highs) == 0:
                continue

            z_high = float(np.max(base_highs))
            z_low  = float(np.min(base_lows))
            z_mid  = (z_high + z_low) / 2.0

            # Base must show meaningful consolidation (not just noise)
            if z_high - z_low < atr * 0.15:
                continue

            # Strength scales with the impulse-to-ATR ratio
            impulse_ratio = min(body / atr, 4.0)
            strength = min(75.0, 35.0 + impulse_ratio * 10.0)

            zone_type = "DEMAND" if is_bullish else "SUPPLY"
            zones.append({
                "zone_id":     f"{zone_type}_{i}_{int(z_mid)}",
                "zone_type":   zone_type,
                "price_level": round(z_mid,  2),
                "zone_high":   round(z_high, 2),
                "zone_low":    round(z_low,  2),
                "strength":    round(strength, 1),
                "touch_count": 1,
                "source":      "SD_ZONE",
            })

        # De-duplicate S/D zones that landed on the same price
        return self._dedup_zones(zones, atr * 0.5)

    def _detect_swing_zones(self, df: pd.DataFrame, atr: float) -> List[Dict]:
        """
        Identify S/R zones from clustered swing-high / swing-low points.

        A price level touched multiple times by swing highs/lows is a robust zone.
        Uses a 2-bar pivot: a bar is a swing-high if it is strictly the highest
        in its 5-bar window (2 left + bar + 2 right).
        """
        if len(df) < 20:
            return []

        highs  = df["high"].values
        lows   = df["low"].values
        n      = len(df)
        window = 2  # bars on each side

        swing_highs: List[float] = []
        swing_lows:  List[float] = []

        for i in range(window, n - window):
            if all(highs[i] >= highs[i - j] for j in range(1, window + 1)) and \
               all(highs[i] >= highs[i + j] for j in range(1, window + 1)):
                swing_highs.append(float(highs[i]))

            if all(lows[i] <= lows[i - j] for j in range(1, window + 1)) and \
               all(lows[i] <= lows[i + j] for j in range(1, window + 1)):
                swing_lows.append(float(lows[i]))

        zones: List[Dict] = []

        # Cluster swing highs → resistance
        for level, count in self._cluster_levels(swing_highs, atr * 0.5):
            strength = min(88.0, 45.0 + count * 15.0)
            zones.append(self._make_zone(
                zone_id=f"RES_{int(level)}",
                zone_type="RESISTANCE",
                price_level=level, half_width=atr * 0.30,
                strength=strength, touch_count=count, source="SWING_HIGH",
            ))

        # Cluster swing lows → support
        for level, count in self._cluster_levels(swing_lows, atr * 0.5):
            strength = min(88.0, 45.0 + count * 15.0)
            zones.append(self._make_zone(
                zone_id=f"SUP_{int(level)}",
                zone_type="SUPPORT",
                price_level=level, half_width=atr * 0.30,
                strength=strength, touch_count=count, source="SWING_LOW",
            ))

        return zones

    def _extract_cpr_zones(
        self, cpr_data: Dict, current_price: float, atr: float
    ) -> List[Dict]:
        """Extract zones from CPR / Classic Pivot levels."""
        buf = max(atr * 0.30, 8.0)
        zones: List[Dict] = []

        piv = cpr_data.get("pivot", 0.0)
        pivot_type = "SUPPORT" if piv and piv < current_price else "RESISTANCE"

        level_configs: List[Tuple] = [
            ("pivot", pivot_type, 78, "CPR_PIVOT"),
            ("tc",    "RESISTANCE", 85, "CPR_TC"),
            ("bc",    "SUPPORT",    85, "CPR_BC"),
            ("r1",    "RESISTANCE", 72, "CPR_R1"),
            ("r2",    "RESISTANCE", 67, "CPR_R2"),
            ("r3",    "RESISTANCE", 62, "CPR_R3"),
            ("s1",    "SUPPORT",    72, "CPR_S1"),
            ("s2",    "SUPPORT",    67, "CPR_S2"),
            ("s3",    "SUPPORT",    62, "CPR_S3"),
        ]

        for key, zone_type, strength, source in level_configs:
            level = cpr_data.get(key)
            if not level:
                continue
            # Skip CPR levels more than 3 % away
            if abs(float(level) - current_price) / current_price > self.MAX_ZONE_DISTANCE_PCT:
                continue
            zones.append(self._make_zone(
                zone_id=f"{source}_{int(level)}",
                zone_type=zone_type,
                price_level=float(level), half_width=buf,
                strength=strength, touch_count=1, source=source,
            ))

        return zones

    # ══════════════════════════════════════════════════════════════════════════
    # PRIVATE: Helper & Utility Methods
    # ══════════════════════════════════════════════════════════════════════════

    @staticmethod
    def _make_zone(
        zone_id: str, zone_type: str, price_level: float,
        half_width: float, strength: float,
        touch_count: int, source: str,
    ) -> Dict:
        """Factory for consistent zone dict structure."""
        return {
            "zone_id":     zone_id,
            "zone_type":   zone_type,
            "price_level": round(price_level, 2),
            "zone_high":   round(price_level + half_width, 2),
            "zone_low":    round(price_level - half_width, 2),
            "strength":    round(strength, 1),
            "touch_count": touch_count,
            "source":      source,
        }

    @staticmethod
    def _calc_atr(df: pd.DataFrame, period: int = 14) -> float:
        """Return ATR. Uses pre-computed 'atr' column if available."""
        if "atr" in df.columns:
            val = df["atr"].dropna()
            return float(val.iloc[-1]) if len(val) > 0 else 0.0

        if len(df) < period + 1:
            return float((df["high"] - df["low"]).mean())

        tr = pd.concat([
            df["high"] - df["low"],
            (df["high"] - df["close"].shift(1)).abs(),
            (df["low"]  - df["close"].shift(1)).abs(),
        ], axis=1).max(axis=1)

        atr_series = tr.rolling(period).mean().dropna()
        return float(atr_series.iloc[-1]) if len(atr_series) > 0 else 0.0

    @staticmethod
    def _compute_cpr(df: pd.DataFrame) -> Optional[Dict]:
        """
        Compute CPR / Classic Pivot levels from the previous session's OHLC.
        Returns None when there is insufficient data for a full prior day.
        """
        try:
            # Group candles by calendar date
            if isinstance(df.index, pd.DatetimeIndex):
                date_col = df.index.date
            else:
                date_col = pd.to_datetime(df.index).date

            groups = df.groupby(date_col)
            if len(groups) < 2:
                return None

            # Previous day group
            prev_day_df = list(groups)[-2][1]
            ph = float(prev_day_df["high"].max())
            pl = float(prev_day_df["low"].min())
            pc = float(prev_day_df["close"].iloc[-1])

            pivot = (ph + pl + pc) / 3.0
            bc    = (ph + pl) / 2.0
            tc    = 2.0 * pivot - bc

            return {
                "pivot": round(pivot, 2),
                "tc":    round(tc,    2),
                "bc":    round(bc,    2),
                "r1":    round(2.0 * pivot - pl,            2),
                "r2":    round(pivot + (ph - pl),           2),
                "r3":    round(ph + 2.0 * (pivot - pl),    2),
                "s1":    round(2.0 * pivot - ph,            2),
                "s2":    round(pivot - (ph - pl),           2),
                "s3":    round(pl - 2.0 * (ph - pivot),    2),
            }
        except Exception as e:
            logger.debug(f"CPR compute failed: {e}")
            return None

    @staticmethod
    def _cluster_levels(
        levels: List[float], tolerance: float
    ) -> List[Tuple[float, int]]:
        """
        Group nearby price levels into clusters.
        Returns [(cluster_avg, touch_count)] sorted by cluster price.
        """
        if not levels:
            return []

        sorted_lvls = sorted(levels)
        clusters: List[Tuple[float, int]] = []
        current: List[float] = [sorted_lvls[0]]

        for lvl in sorted_lvls[1:]:
            if lvl - current[-1] <= tolerance:
                current.append(lvl)
            else:
                clusters.append((float(np.mean(current)), len(current)))
                current = [lvl]
        clusters.append((float(np.mean(current)), len(current)))

        return clusters

    def _merge_nearby_zones(
        self, zones: List[Dict], atr: float
    ) -> List[Dict]:
        """
        Merge zones within MERGE_THRESHOLD_ATR × ATR of each other.
        The stronger zone's attributes are kept; band is expanded to cover both.
        """
        if not zones:
            return []

        zones.sort(key=lambda z: z["price_level"])
        threshold = atr * self.MERGE_THRESHOLD_ATR
        merged: List[Dict] = [dict(zones[0])]

        for zone in zones[1:]:
            prev = merged[-1]
            if abs(zone["price_level"] - prev["price_level"]) <= threshold:
                # Keep stronger zone's core, expand bounds
                if zone["strength"] > prev["strength"]:
                    for k in ("zone_id", "zone_type", "price_level",
                              "strength", "touch_count", "source"):
                        merged[-1][k] = zone[k]
                merged[-1]["zone_high"]   = max(prev["zone_high"],   zone["zone_high"])
                merged[-1]["zone_low"]    = min(prev["zone_low"],    zone["zone_low"])
                merged[-1]["touch_count"] = max(
                    prev.get("touch_count", 1), zone.get("touch_count", 1))
            else:
                merged.append(dict(zone))

        return merged

    @staticmethod
    def _dedup_zones(zones: List[Dict], tolerance: float) -> List[Dict]:
        """Remove duplicate zones whose price_level is within `tolerance`."""
        if not zones:
            return []
        zones.sort(key=lambda z: z["price_level"])
        deduped: List[Dict] = [zones[0]]
        for zone in zones[1:]:
            if abs(zone["price_level"] - deduped[-1]["price_level"]) > tolerance:
                deduped.append(zone)
        return deduped
