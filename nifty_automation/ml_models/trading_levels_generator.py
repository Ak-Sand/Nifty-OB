"""
TRADING LEVELS GENERATOR — Zone-Based Predictive Engine
=========================================================

ARCHITECTURE SHIFT: Reactive → Predictive
------------------------------------------
OLD (Reactive):
    Click "Generate" → entry = current_price → SL/Target from ATR
    Problem: Generates levels at any random price; no market-structure awareness

NEW (Predictive):
    Step 1 → Identify S/R & Supply/Demand zones from price structure
    Step 2 → Check proximity: is current price AT a zone?
              YES → "ZONE_TRIGGERED": generate live Entry, Target, SL anchored to zone
              NO  → "SCANNING":       show zones on chart + preview levels at nearest zone

Key behavioural changes in level calculation:
  • ZONE_TRIGGERED BUY  → SL placed *below zone_low* (not a raw ATR below price)
  • ZONE_TRIGGERED SELL → SL placed *above zone_high*
  • Target → aimed at the NEXT opposing zone (not pure ATR multiple)
  • SCANNING           → entry previewed AT the nearest relevant zone price
                         (so trader can see in advance what the setup will look like)

All existing response fields are preserved for backward compatibility.
New fields added: system_state, zones, zone_context, scan_message, trigger_zone,
                  is_zone_triggered, is_preview.
"""

import pandas as pd
import numpy as np
from datetime import datetime
import pytz
from loguru import logger
from typing import Dict, List, Optional
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from ml_models.live_predictor import LivePredictor
from intelligence.regime_detector import RegimeDetector
from intelligence.volume_profile import VolumeProfile
from intelligence.vix_analyzer import VIXAnalyzer
from intelligence.zone_detector import ZoneDetector          # ← NEW


class TradingLevelsGenerator:
    """Convert ML predictions into zone-aware trading levels with market intelligence."""

    def __init__(self, atr_multiplier: float = 1.5, dhan_client=None):
        self.predictor      = LivePredictor()
        self.atr_multiplier = atr_multiplier
        self.ist            = pytz.timezone('Asia/Kolkata')

        # Tier-1 intelligence engines
        self.regime_detector = RegimeDetector()
        self.volume_profile  = VolumeProfile(num_bins=50)
        self.vix_analyzer    = VIXAnalyzer(dhan_client=dhan_client)

        # Zone detection engine (NEW)
        self.zone_detector   = ZoneDetector()

    # ══════════════════════════════════════════════════════════════════════════
    # Utility
    # ══════════════════════════════════════════════════════════════════════════

    def get_ist_time(self) -> str:
        return datetime.now(self.ist).strftime("%Y-%m-%d %H:%M:%S IST")

    # ══════════════════════════════════════════════════════════════════════════
    # Signal Quality Filter (unchanged)
    # ══════════════════════════════════════════════════════════════════════════

    def _check_signal_quality(
        self, df: pd.DataFrame, direction: str,
        ml_confidence: float, entry_quality: float = 50,
        trend_strength: float = 0, ml_result: dict = None,
    ) -> Dict:
        """Six-check quality gate (EMA trend, timing, RSI, MACD, chop, OC)."""
        quality_score = 0
        max_score = 6
        rejection_reasons = []

        close = df['close'].iloc[-1]

        # CHECK 1: Trend strength
        if trend_strength >= 70:
            quality_score += 1
        elif trend_strength >= 50:
            quality_score += 0.7
        else:
            rejection_reasons.append(f"Weak trend: {trend_strength:.0f}% < 50%")

        # CHECK 2: Entry quality (ML timing)
        if entry_quality >= 65:
            quality_score += 1
        elif entry_quality >= 45:
            quality_score += 0.7
        else:
            rejection_reasons.append(f"Poor entry timing: {entry_quality:.0f}% < 45%")

        # CHECK 3: RSI
        rsi = df['rsi'].iloc[-1] if 'rsi' in df.columns else 50
        if direction == 'BUY':
            if rsi < 70:
                quality_score += 1
            elif rsi < 80:
                quality_score += 0.5
            else:
                rejection_reasons.append(f"RSI overbought: {rsi:.1f}")
            if rsi < 40:
                quality_score += 0.5
        else:
            if rsi > 30:
                quality_score += 1
            elif rsi > 20:
                quality_score += 0.5
            else:
                rejection_reasons.append(f"RSI oversold: {rsi:.1f}")
            if rsi > 60:
                quality_score += 0.5

        # CHECK 4: MACD histogram
        macd_hist      = df['macd_histogram'].iloc[-1] if 'macd_histogram' in df.columns else 0
        macd_hist_prev = df['macd_histogram'].iloc[-2] if 'macd_histogram' in df.columns and len(df) > 1 else 0
        if direction == 'BUY':
            if macd_hist > 0 or macd_hist > macd_hist_prev:
                quality_score += 1
            else:
                rejection_reasons.append(f"MACD bearish: {macd_hist:.2f}")
        else:
            if macd_hist < 0 or macd_hist < macd_hist_prev:
                quality_score += 1
            else:
                rejection_reasons.append(f"MACD bullish: {macd_hist:.2f}")

        # CHECK 5: Chop filter
        recent_changes   = df['close'].iloc[-10:].diff().dropna()
        direction_changes = (recent_changes > 0).astype(int).diff().abs().sum()
        if direction_changes <= 5:
            quality_score += 1
        elif direction_changes <= 7:
            quality_score += 0.5
        else:
            rejection_reasons.append(f"Choppy: {int(direction_changes)} swings")

        # CHECK 6: Option chain alignment
        oc_pcr   = ml_result.get('oc_pcr') if ml_result else None
        oc_score = 0.5
        if oc_pcr is not None:
            if direction == 'BUY' and oc_pcr > 0.9:
                oc_score = 1.0
            elif direction == 'SELL' and oc_pcr < 1.1:
                oc_score = 1.0
            elif direction == 'BUY' and oc_pcr < 0.6:
                oc_score = 0
                rejection_reasons.append(f"OC bearish: PCR {oc_pcr:.2f}")
            elif direction == 'SELL' and oc_pcr > 1.8:
                oc_score = 0
                rejection_reasons.append(f"OC bullish: PCR {oc_pcr:.2f}")
        quality_score += oc_score

        quality_pct      = (quality_score / max_score) * 100
        is_quality_signal = quality_pct >= 50

        return {
            'quality_score':      quality_score,
            'max_score':          max_score,
            'quality_pct':        quality_pct,
            'is_quality_signal':  is_quality_signal,
            'rejection_reasons':  rejection_reasons,
            'checks': {
                'ml_confidence':  ml_confidence,
                'entry_quality':  entry_quality,
                'trend_strength': trend_strength,
                'rsi':            rsi,
                'macd_histogram': macd_hist,
                'close':          close,
            },
        }

    # ══════════════════════════════════════════════════════════════════════════
    # Hold-Duration Estimator (unchanged)
    # ══════════════════════════════════════════════════════════════════════════

    def _estimate_hold_duration(
        self, confidence: float, quality_pct: float,
        regime_data: dict, vix_data: dict,
    ) -> int:
        base       = 15
        conf_bonus = max(0, (confidence - 50)) * 0.2
        qual_bonus = max(0, (quality_pct  - 50)) * 0.1
        regime     = (regime_data.get('regime', '') or '').upper()
        regime_adj = 8 if 'TREND' in regime else (0 if 'RANGE' in regime else -5)
        vol_regime = ((vix_data.get('vol_regime', '') if vix_data else '') or '').upper()
        vol_adj    = -3 if vol_regime == 'HIGH' else (3 if vol_regime == 'LOW' else 0)
        total      = base + conf_bonus + qual_bonus + regime_adj + vol_adj
        return max(5, min(45, round(total)))

    # ══════════════════════════════════════════════════════════════════════════
    # MAIN: calculate_levels  (zone-aware refactor)
    # ══════════════════════════════════════════════════════════════════════════

    def calculate_levels(
        self,
        df: pd.DataFrame,
        live_oc_data: dict  = None,
        ob_features:  dict  = None,
        pattern_data: dict  = None,
    ) -> Dict:
        """
        Convert ML prediction to zone-aware trading levels.

        Flow:
          1. Build Volume Profile → run Zone Detection
          2. Check zone proximity
          3a. ZONE_TRIGGERED → generate live Entry / Target / SL anchored to zone
          3b. SCANNING       → generate preview levels at the nearest zone
          4. Apply ML quality filters, regime filter, VIX sizing
          5. Return enriched response with `system_state`, `zones`, `zone_context`
        """
        # ── Feature generation ────────────────────────────────────────────────
        df_raw = (df.copy()
                  if ('rsi' not in df.columns or 'ema_20' not in df.columns)
                  else None)
        if df_raw is not None:
            df = self.predictor.fe.generate_all_features(df, live_oc_data=live_oc_data)

        # ── ML prediction ─────────────────────────────────────────────────────
        predict_input = df_raw if df_raw is not None else df
        ml_result = self.predictor.predict_direction(
            predict_input, live_oc_data=live_oc_data,
            ob_features=ob_features, pattern_data=pattern_data,
        )

        # ── Market data ───────────────────────────────────────────────────────
        current_price = df['close'].iloc[-1]
        atr = (df['atr'].iloc[-1]
               if 'atr' in df.columns
               else (df['high'].iloc[-20:].mean() - df['low'].iloc[-20:].mean()))
        recent_high = df['high'].iloc[-20:].max()
        recent_low  = df['low'].iloc[-20:].min()
        confidence  = ml_result['confidence'] / 100

        # ── Tier-1 intelligence ───────────────────────────────────────────────
        intel_df     = df_raw if df_raw is not None else df
        regime_data  = self.regime_detector.classify(intel_df)

        today = pd.Timestamp.now().normalize()
        today_df = (intel_df[intel_df.index >= today]
                    if hasattr(intel_df.index, 'date') else intel_df)
        vol_profile = (self.volume_profile.build_profile(today_df)
                       if len(today_df) >= 15
                       else self.volume_profile.build_profile(intel_df, lookback=50))

        vix_data = self.vix_analyzer.analyze(atr, current_price, intel_df)

        # ── ★ ZONE DETECTION (new) ────────────────────────────────────────────
        zones = self.zone_detector.detect_zones(
            intel_df, vol_profile=vol_profile   # CPR auto-computed inside
        )
        zone_ctx = self.zone_detector.get_zone_context(current_price, zones)

        is_zone_triggered = zone_ctx['is_zone_triggered']
        trigger_zone      = zone_ctx.get('trigger_zone')      # None if scanning
        system_state      = 'ZONE_TRIGGERED' if is_zone_triggered else 'SCANNING'

        # Determine the "effective entry price":
        #   ZONE_TRIGGERED  → current_price (price IS at the zone right now)
        #   SCANNING (BUY)  → nearest support zone price (preview)
        #   SCANNING (SELL) → nearest resistance zone price (preview)
        #   SCANNING (NEUTRAL) → current_price fallback
        if is_zone_triggered:
            effective_price = current_price
        else:
            if ml_result['direction'] == 'BUY':
                ns = zone_ctx.get('nearest_support')
                effective_price = ns['price_level'] if ns else current_price
            elif ml_result['direction'] == 'SELL':
                nr = zone_ctx.get('nearest_resistance')
                effective_price = nr['price_level'] if nr else current_price
            else:
                effective_price = current_price

        is_preview = not is_zone_triggered   # preview = SCANNING mode

        # ── Regime & VIX trade filter ─────────────────────────────────────────
        regime_blocked = (
            not regime_data.get('should_trade', True)
            or (vix_data and not vix_data.get('trade_allowed', True))
        )

        # ── Common zone overlay to attach to every response ───────────────────
        def _zone_overlay() -> Dict:
            return {
                'system_state':      system_state,
                'is_zone_triggered': is_zone_triggered,
                'is_preview':        is_preview,
                'scan_message':      zone_ctx.get('scan_message', ''),
                'zones':             zones,
                'zone_context': {
                    k: v for k, v in zone_ctx.items()
                    if k not in ('proximate_zones',)   # keep response lean
                },
                'trigger_zone':      trigger_zone,
                'nearest_resistance': zone_ctx.get('nearest_resistance'),
                'nearest_support':    zone_ctx.get('nearest_support'),
            }

        # ══════════════════════════════════════════════════════════════════════
        # NEUTRAL direction → WAIT (zone overlay still attached)
        # ══════════════════════════════════════════════════════════════════════
        if ml_result['direction'] == 'NEUTRAL':
            is_bearish_bias = (
                ml_result.get('down_probability', 50) > ml_result.get('up_probability', 50)
            )
            bias_dir  = 'SELL' if is_bearish_bias else 'BUY'
            vp_levels = self.volume_profile.get_nearest_levels(
                current_price, vol_profile, bias_dir)
            exit_target = round(vp_levels['target_level'], 2)
            stoploss    = round(vp_levels['sl_level'],     2)
            risk   = abs(current_price - stoploss)
            reward = abs(exit_target  - current_price)

            result = {
                'direction':       bias_dir,
                'action':          'WAIT',
                'confidence':      ml_result['confidence'],
                'up_probability':  ml_result['up_probability'],
                'down_probability':ml_result['down_probability'],
                'entry_quality':   ml_result.get('entry_quality', 0),
                'trend_strength':  ml_result.get('trend_strength', 0),
                'timestamp_ist':   self.get_ist_time(),
                'forecast_horizon':'15-30 minutes',
                'quality_score':   0,
                'level_zone':      round((recent_high + recent_low) / 2, 2),
                'entry':           round(current_price, 2),
                'exit_target':     exit_target,
                'stoploss':        stoploss,
                'risk_reward_ratio': round(reward / (risk + 1e-10), 2),
                'current_price':   round(current_price, 2),
                'atr':             round(atr, 2),
                'recent_20c_high': round(recent_high, 2),
                'recent_20c_low':  round(recent_low,  2),
                'wait_reason':     f"No clear trend — EMAs not aligned. Regime: {regime_data['regime']}",
                'oc_pcr':          ml_result.get('oc_pcr'),
                'oc_max_pain':     ml_result.get('oc_max_pain'),
                'ob_imbalance':    ml_result.get('ob_imbalance'),
                'pattern_boost':   ml_result.get('pattern_boost', 0),
                'pattern_direction':ml_result.get('pattern_direction'),
                'pattern_score':   ml_result.get('pattern_score'),
                'pattern_summary': ml_result.get('pattern_summary'),
                'regime':          regime_data.get('regime'),
                'regime_strength': regime_data.get('regime_strength'),
                'regime_note':     regime_data.get('regime_note'),
                'adx':             regime_data.get('adx'),
                'hurst':           regime_data.get('hurst'),
                'vol_regime':      vix_data.get('vol_regime') if vix_data else None,
                'vol_label':       vix_data.get('vol_label')  if vix_data else None,
                'vol_trend':       vix_data.get('vol_trend')  if vix_data else None,
                'atr_pct':         vix_data.get('atr_pct')   if vix_data else None,
                'poc':             vol_profile.get('poc'),
                'vah':             vol_profile.get('vah'),
                'val':             vol_profile.get('val'),
                'estimated_hold_minutes': max(
                    5, min(20, round(10 + (ml_result['confidence'] - 50) * 0.1))),
            }
            result.update(_zone_overlay())
            return result

        # ══════════════════════════════════════════════════════════════════════
        # Quality filter
        # ══════════════════════════════════════════════════════════════════════
        entry_quality   = ml_result.get('entry_quality',  ml_result['confidence'])
        trend_strength  = ml_result.get('trend_strength', 50)
        quality = self._check_signal_quality(
            df, ml_result['direction'], ml_result['confidence'],
            entry_quality, trend_strength, ml_result=ml_result,
        )

        if not quality['is_quality_signal'] or regime_blocked:
            wait_reason = (
                f"Regime: {regime_data['regime']} — {regime_data.get('regime_note', 'No trade')}"
                if regime_blocked
                else f"Low quality ({quality['quality_pct']:.0f}%): "
                     + '; '.join(quality['rejection_reasons'][:2])
            )
            vp_levels = self.volume_profile.get_nearest_levels(
                effective_price, vol_profile, ml_result['direction'])
            sl_mult  = vix_data.get('sl_multiplier',     1.0) if vix_data else 1.0
            tgt_mult = vix_data.get('target_multiplier', 1.0) if vix_data else 1.0

            fn = (self._calculate_buy_levels
                  if ml_result['direction'] == 'BUY'
                  else self._calculate_sell_levels)
            ref_levels = fn(
                effective_price, atr, recent_high, recent_low,
                confidence, ml_result, vp_levels, sl_mult, tgt_mult,
                trigger_zone=trigger_zone, zone_ctx=zone_ctx,
            )
            ref_levels['action']             = 'WAIT'
            ref_levels['wait_reason']        = wait_reason
            ref_levels['quality_score']      = quality['quality_pct']
            ref_levels['quality_checks']     = quality['checks']
            ref_levels['rejection_reasons']  = quality['rejection_reasons']
            ref_levels['regime']             = regime_data.get('regime')
            ref_levels['regime_strength']    = regime_data.get('regime_strength')
            ref_levels['regime_note']        = regime_data.get('regime_note')
            ref_levels['adx']                = regime_data.get('adx')
            ref_levels['hurst']              = regime_data.get('hurst')
            ref_levels['vol_regime']         = vix_data.get('vol_regime') if vix_data else None
            ref_levels['vol_label']          = vix_data.get('vol_label')  if vix_data else None
            ref_levels['vol_trend']          = vix_data.get('vol_trend')  if vix_data else None
            ref_levels['atr_pct']            = vix_data.get('atr_pct')   if vix_data else None
            ref_levels['poc']                = vol_profile.get('poc')
            ref_levels['vah']                = vol_profile.get('vah')
            ref_levels['val']                = vol_profile.get('val')
            ref_levels['estimated_hold_minutes'] = self._estimate_hold_duration(
                ml_result['confidence'], quality['quality_pct'], regime_data, vix_data)
            ref_levels.update(_zone_overlay())
            return ref_levels

        # ══════════════════════════════════════════════════════════════════════
        # Quality passed → generate structure-aware levels
        # ══════════════════════════════════════════════════════════════════════
        vp_levels = self.volume_profile.get_nearest_levels(
            effective_price, vol_profile, ml_result['direction'])
        sl_mult  = vix_data.get('sl_multiplier',     1.0) if vix_data else 1.0
        tgt_mult = vix_data.get('target_multiplier', 1.0) if vix_data else 1.0

        fn = (self._calculate_buy_levels
              if ml_result['direction'] == 'BUY'
              else self._calculate_sell_levels)
        levels = fn(
            effective_price, atr, recent_high, recent_low,
            confidence, ml_result, vp_levels, sl_mult, tgt_mult,
            trigger_zone=trigger_zone, zone_ctx=zone_ctx,
        )

        # ── Overlay quality + intelligence ────────────────────────────────────
        levels['quality_score']     = quality['quality_pct']
        levels['quality_checks']    = quality['checks']
        levels['pattern_boost']     = ml_result.get('pattern_boost', 0)
        levels['pattern_direction'] = ml_result.get('pattern_direction')
        levels['pattern_score']     = ml_result.get('pattern_score')
        levels['pattern_summary']   = ml_result.get('pattern_summary')
        levels['regime']            = regime_data.get('regime')
        levels['regime_strength']   = regime_data.get('regime_strength')
        levels['regime_note']       = regime_data.get('regime_note')
        levels['adx']               = regime_data.get('adx')
        levels['hurst']             = regime_data.get('hurst')
        levels['is_squeeze']        = regime_data.get('is_squeeze', False)
        levels['vol_regime']        = vix_data.get('vol_regime') if vix_data else None
        levels['vol_label']         = vix_data.get('vol_label')  if vix_data else None
        levels['vol_trend']         = vix_data.get('vol_trend')  if vix_data else None
        levels['atr_pct']           = vix_data.get('atr_pct')   if vix_data else None
        levels['poc']               = vol_profile.get('poc')
        levels['vah']               = vol_profile.get('vah')
        levels['val']               = vol_profile.get('val')
        levels['estimated_hold_minutes'] = self._estimate_hold_duration(
            ml_result['confidence'], quality['quality_pct'], regime_data, vix_data)
        levels.update(_zone_overlay())
        return levels

    # ══════════════════════════════════════════════════════════════════════════
    # BUY Level Calculator  (zone-aware)
    # ══════════════════════════════════════════════════════════════════════════

    def _calculate_buy_levels(
        self,
        price: float, atr: float, high: float, low: float,
        confidence: float, ml_result: dict,
        vp_levels:    Dict = None,
        sl_mult:      float = 1.0,
        tgt_mult:     float = 1.0,
        trigger_zone: Optional[Dict] = None,   # ← NEW
        zone_ctx:     Optional[Dict] = None,   # ← NEW
    ) -> Dict:
        """
        Calculate BUY levels using zone boundaries when available.

        Zone-triggered  : SL  = zone_low  − 0.20 × ATR  (behind demand zone floor)
                          TGT = next resistance zone price  (aim for the wall above)
        Scanning/No zone: existing VP + ATR logic (unchanged)
        """
        entry = round(price, 2)

        # ── TARGET ────────────────────────────────────────────────────────────
        # ATR-based baseline (continuous confidence scaling 30%→80%)
        target_factor = 1.7 + max(0, confidence - 0.30) * 1.6
        target_factor = max(1.7, min(2.5, target_factor))
        atr_target    = entry + atr * target_factor * tgt_mult

        if trigger_zone and zone_ctx:
            # Aim at the nearest resistance zone if it's beyond ATR target
            nr = zone_ctx.get('nearest_resistance')
            if nr and nr['price_level'] > entry:
                # Use zone resistance if it gives better R:R than pure ATR
                zone_tgt = nr['price_level']
                exit_price = zone_tgt if zone_tgt > atr_target * 0.95 else atr_target
            else:
                exit_price = atr_target
        else:
            # No trigger zone → VP-based target (existing logic)
            vp_is_real = vp_levels and not vp_levels.get('is_synthetic', False)
            if vp_is_real and vp_levels['resistance'] > entry:
                exit_price = min(atr_target, vp_levels['resistance'])
            else:
                exit_price = atr_target

        # ── STOPLOSS ──────────────────────────────────────────────────────────
        if trigger_zone:
            # Zone-based SL: just below the demand/support zone floor
            zone_sl   = trigger_zone['zone_low'] - atr * 0.20
            atr_sl    = entry - atr * self.atr_multiplier * sl_mult
            sl_price  = max(zone_sl, atr_sl)        # tighter of the two
        else:
            # No trigger zone → existing VP + ATR SL logic
            atr_sl   = entry - atr * self.atr_multiplier * sl_mult
            vp_is_real = vp_levels and not vp_levels.get('is_synthetic', False)
            if vp_is_real and vp_levels['support'] < entry:
                structure_sl = vp_levels['support'] - atr * 0.2
                sl_price = max(structure_sl, atr_sl)
            else:
                support_sl = low - atr * 0.3
                sl_price   = max(atr_sl, support_sl)

        # Dynamic SL cap
        max_sl = max(atr * 2.5 * sl_mult, 15)
        if entry - sl_price > max_sl:
            sl_price = entry - max_sl

        # Enforce minimum 1:1 R:R
        risk   = entry - sl_price
        reward = exit_price - entry
        if reward < risk and risk > 0:
            exit_price = entry + risk
            reward     = risk

        rr_ratio   = reward / risk if risk > 0 else 0
        level_zone = (trigger_zone['price_level']
                      if trigger_zone
                      else (vp_levels['support'] if vp_levels else low))

        # ── Zone-aware descriptions ───────────────────────────────────────────
        if trigger_zone:
            zone_desc  = (f"🎯 {trigger_zone['zone_type']} Zone @ "
                          f"{trigger_zone['price_level']} "
                          f"[{trigger_zone['zone_low']}–{trigger_zone['zone_high']}] "
                          f"({trigger_zone['source_label']}, "
                          f"strength {trigger_zone['strength']:.0f})")
            entry_desc = (f"Buy at {entry} — price AT {trigger_zone['zone_type']} zone"
                          if not (vp_levels is None)
                          else f"Buy at {entry}")
        else:
            nr = (zone_ctx or {}).get('nearest_support')
            zone_desc  = (f"📡 Preview: Buy entry at nearest SUPPORT zone "
                          f"{nr['price_level']} ({nr['source_label']}) "
                          f"[currently {abs(nr['distance_pts']):.0f} pts away]"
                          if nr else
                          f"VP Support {round(level_zone, 2)}")
            entry_desc = (f"Preview entry @ {entry} "
                          f"(price not yet at zone — currently {abs(float(vp_levels['support']) - float(entry)):.0f} pts away)"
                          if vp_levels and vp_levels.get('support')
                          else f"Buy at {entry}")

        return {
            'direction':        'BUY',
            'confidence':       ml_result['confidence'],
            'up_probability':   ml_result['up_probability'],
            'down_probability': ml_result['down_probability'],
            'action':           ml_result['action'],
            'timestamp_ist':    self.get_ist_time(),
            'forecast_horizon': '15-30 minutes',
            'level_zone':       round(level_zone, 2),
            'entry':            round(entry, 2),
            'exit_target':      round(exit_price, 2),
            'stoploss':         round(sl_price,   2),
            'current_price':    round(price, 2),
            'atr':              round(atr, 2),
            'risk_per_trade':   round(risk,   2),
            'reward_per_trade': round(reward, 2),
            'risk_reward_ratio':round(rr_ratio, 2),
            'recent_20c_high':  round(high, 2),
            'recent_20c_low':   round(low,  2),
            'zone_description': zone_desc,
            'entry_description':entry_desc,
            'exit_description': f"Target {round(exit_price,2)} ({round(reward,1)}pts)",
            'sl_description':   f"SL {round(sl_price,2)} ({round(risk,1)}pts)",
            # Extra zone fields
            'entry_quality':    ml_result.get('entry_quality', 0),
            'trend_strength':   ml_result.get('trend_strength', 0),
            'oc_pcr':           ml_result.get('oc_pcr'),
            'oc_max_pain':      ml_result.get('oc_max_pain'),
            'ob_imbalance':     ml_result.get('ob_imbalance'),
        }

    # ══════════════════════════════════════════════════════════════════════════
    # SELL Level Calculator  (zone-aware)
    # ══════════════════════════════════════════════════════════════════════════

    def _calculate_sell_levels(
        self,
        price: float, atr: float, high: float, low: float,
        confidence: float, ml_result: dict,
        vp_levels:    Dict = None,
        sl_mult:      float = 1.0,
        tgt_mult:     float = 1.0,
        trigger_zone: Optional[Dict] = None,   # ← NEW
        zone_ctx:     Optional[Dict] = None,   # ← NEW
    ) -> Dict:
        """
        Calculate SELL levels using zone boundaries when available.

        Zone-triggered  : SL  = zone_high + 0.20 × ATR  (behind supply zone ceiling)
                          TGT = next support zone price   (aim for the floor below)
        Scanning/No zone: existing VP + ATR logic (unchanged)
        """
        entry = round(price, 2)

        # ── TARGET ────────────────────────────────────────────────────────────
        target_factor = 1.7 + max(0, confidence - 0.30) * 1.6
        target_factor = max(1.7, min(2.5, target_factor))
        atr_target    = entry - atr * target_factor * tgt_mult

        if trigger_zone and zone_ctx:
            ns = zone_ctx.get('nearest_support')
            if ns and ns['price_level'] < entry:
                zone_tgt   = ns['price_level']
                exit_price = zone_tgt if zone_tgt < atr_target * 1.05 else atr_target
            else:
                exit_price = atr_target
        else:
            vp_is_real = vp_levels and not vp_levels.get('is_synthetic', False)
            if vp_is_real and vp_levels['support'] < entry:
                exit_price = max(atr_target, vp_levels['support'])
            else:
                exit_price = atr_target

        # ── STOPLOSS ──────────────────────────────────────────────────────────
        if trigger_zone:
            zone_sl  = trigger_zone['zone_high'] + atr * 0.20
            atr_sl   = entry + atr * self.atr_multiplier * sl_mult
            sl_price = min(zone_sl, atr_sl)    # tighter of the two
        else:
            atr_sl   = entry + atr * self.atr_multiplier * sl_mult
            vp_is_real = vp_levels and not vp_levels.get('is_synthetic', False)
            if vp_is_real and vp_levels['resistance'] > entry:
                structure_sl = vp_levels['resistance'] + atr * 0.2
                sl_price = min(structure_sl, atr_sl)
            else:
                resistance_sl = high + atr * 0.3
                sl_price      = min(atr_sl, resistance_sl)

        max_sl = max(atr * 2.5 * sl_mult, 15)
        if sl_price - entry > max_sl:
            sl_price = entry + max_sl

        risk   = sl_price  - entry
        reward = entry     - exit_price
        if reward < risk and risk > 0:
            exit_price = entry - risk
            reward     = risk

        rr_ratio   = reward / risk if risk > 0 else 0
        level_zone = (trigger_zone['price_level']
                      if trigger_zone
                      else (vp_levels['resistance'] if vp_levels else high))

        if trigger_zone:
            zone_desc  = (f"🎯 {trigger_zone['zone_type']} Zone @ "
                          f"{trigger_zone['price_level']} "
                          f"[{trigger_zone['zone_low']}–{trigger_zone['zone_high']}] "
                          f"({trigger_zone['source_label']}, "
                          f"strength {trigger_zone['strength']:.0f})")
            entry_desc = f"Sell at {entry} — price AT {trigger_zone['zone_type']} zone"
        else:
            nr = (zone_ctx or {}).get('nearest_resistance')
            zone_desc  = (f"📡 Preview: Sell entry at nearest RESISTANCE zone "
                          f"{nr['price_level']} ({nr['source_label']}) "
                          f"[currently {abs(nr['distance_pts']):.0f} pts away]"
                          if nr else
                          f"VP Resistance {round(level_zone, 2)}")
            entry_desc = f"Preview entry @ {entry}"

        return {
            'direction':        'SELL',
            'confidence':       ml_result['confidence'],
            'up_probability':   ml_result['up_probability'],
            'down_probability': ml_result['down_probability'],
            'action':           ml_result['action'],
            'timestamp_ist':    self.get_ist_time(),
            'forecast_horizon': '15-30 minutes',
            'level_zone':       round(level_zone, 2),
            'entry':            round(entry, 2),
            'exit_target':      round(exit_price, 2),
            'stoploss':         round(sl_price,   2),
            'current_price':    round(price, 2),
            'atr':              round(atr, 2),
            'risk_per_trade':   round(risk,   2),
            'reward_per_trade': round(reward, 2),
            'risk_reward_ratio':round(rr_ratio, 2),
            'recent_20c_high':  round(high, 2),
            'recent_20c_low':   round(low,  2),
            'zone_description': zone_desc,
            'entry_description':entry_desc,
            'exit_description': f"Target {round(exit_price,2)} ({round(reward,1)}pts)",
            'sl_description':   f"SL {round(sl_price,2)} ({round(risk,1)}pts)",
            'entry_quality':    ml_result.get('entry_quality', 0),
            'trend_strength':   ml_result.get('trend_strength', 0),
            'oc_pcr':           ml_result.get('oc_pcr'),
            'oc_max_pain':      ml_result.get('oc_max_pain'),
            'ob_imbalance':     ml_result.get('ob_imbalance'),
        }

    # ══════════════════════════════════════════════════════════════════════════
    # Quick Zone Scan (for /api/zones endpoint — no ML pipeline)
    # ══════════════════════════════════════════════════════════════════════════

    def scan_zones(self, df: pd.DataFrame) -> Dict:
        """
        Fast zone scan without running the full ML pipeline.
        Used by the /api/zones endpoint for lightweight chart overlays.

        Returns:
            {
                'zones': List[Dict],
                'zone_context': Dict,
                'current_price': float,
                'atr': float,
                'system_state': str,
                'scan_message': str,
            }
        """
        if len(df) < 50:
            return {
                'zones': [], 'zone_context': {}, 'current_price': 0,
                'atr': 0, 'system_state': 'SCANNING',
                'scan_message': 'Insufficient data for zone detection',
            }

        current_price = float(df['close'].iloc[-1])
        atr = ZoneDetector._calc_atr(df)

        # Build Volume Profile for richer zones
        try:
            today = pd.Timestamp.now().normalize()
            today_df = (df[df.index >= today]
                        if hasattr(df.index, 'date') else df)
            if len(today_df) >= 15:
                vp = self.volume_profile.build_profile(today_df)
            else:
                vp = self.volume_profile.build_profile(df, lookback=50)
        except Exception:
            vp = None

        zones    = self.zone_detector.detect_zones(df, vol_profile=vp)
        zone_ctx = self.zone_detector.get_zone_context(current_price, zones)

        return {
            'zones':         zones,
            'zone_context':  zone_ctx,
            'current_price': round(current_price, 2),
            'atr':           round(atr, 2),
            'system_state':  'ZONE_TRIGGERED' if zone_ctx['is_zone_triggered'] else 'SCANNING',
            'scan_message':  zone_ctx.get('scan_message', ''),
        }

    # ══════════════════════════════════════════════════════════════════════════
    # Display Formatter (updated with zone state)
    # ══════════════════════════════════════════════════════════════════════════

    def format_for_display(self, levels: Dict) -> str:
        system_state = levels.get('system_state', 'UNKNOWN')
        state_badge  = (
            "⚡ ZONE TRIGGERED — LIVE TRADE SETUP"
            if system_state == 'ZONE_TRIGGERED'
            else "📡 SCANNING — PREVIEW LEVELS (price not yet at zone)"
        )
        trigger      = levels.get('trigger_zone')
        trigger_info = (
            f"\n🎯 TRIGGER ZONE: {trigger['zone_type']} @ {trigger['price_level']}"
            f" [{trigger['zone_low']}–{trigger['zone_high']}]"
            f" | Strength: {trigger['strength']:.0f}"
            f"\n   Source: {trigger.get('source_label', trigger.get('source', ''))}"
            if trigger else ""
        )
        zone_count   = len(levels.get('zones', []))
        zones_above  = sum(1 for z in levels.get('zones', []) if z.get('is_above'))
        zones_below  = zone_count - zones_above

        return f"""
╔══════════════════════════════════════════════════════════════════════════╗
║          TRADING LEVELS — ZONE-BASED PREDICTIVE ENGINE                  ║
╚══════════════════════════════════════════════════════════════════════════╝

⏰ TIME (IST):             {levels.get('timestamp_ist', '--')}
📊 SYSTEM STATE:           {state_badge}
{trigger_info}
🗺  ZONES DETECTED:        {zone_count} total  ({zones_above} resistance | {zones_below} support)
   {levels.get('scan_message', '')}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

📈 ML PREDICTION:
   Direction:            {levels.get('direction', '--')}
   Confidence:           {levels.get('confidence', 0):.1f}%
   Action:               {levels.get('action', '--')} {'✓ TRADE!' if levels.get('action') not in ('WAIT', None) else '✗ WAIT'}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

💰 MARKET:
   Current Price:        {levels.get('current_price', '--')}
   ATR (Volatility):     {levels.get('atr', '--')}
   Proximity Threshold:  {levels.get('zone_context', {}).get('proximity_threshold_pts', '--')} pts

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

🎯 TRADING SETUP {'(LIVE)' if system_state == 'ZONE_TRIGGERED' else '(PREVIEW — wait for zone touch)'}:

   📍 ZONE:             {levels.get('level_zone', '--')}
      └─ {levels.get('zone_description', '--')}

   📥 ENTRY:            {levels.get('entry', '--')}
      └─ {levels.get('entry_description', '--')}

   ✅ TARGET:           {levels.get('exit_target', '--')}
      └─ {levels.get('exit_description', '--')}

   🛑 STOP LOSS:        {levels.get('stoploss', '--')}
      └─ {levels.get('sl_description', '--')}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

📊 RISK/REWARD:
   Risk:                 {levels.get('risk_per_trade', '--')} pts
   Reward:               {levels.get('reward_per_trade', '--')} pts
   R:R Ratio:            1:{levels.get('risk_reward_ratio', '--')}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""


# ══════════════════════════════════════════════════════════════════════════════
# Standalone test
# ══════════════════════════════════════════════════════════════════════════════

def main():
    """Test zone-based level generation with live data."""
    from ml_models.data_extractor import DataExtractor

    logger.info("=" * 70)
    logger.info("ZONE-BASED TRADING LEVELS GENERATOR — TEST")
    logger.info("=" * 70)

    extractor = DataExtractor()
    df = extractor.fetch_historical_data(days=5, interval=5)
    logger.info(f"Fetched {len(df)} candles")

    generator = TradingLevelsGenerator()
    levels    = generator.calculate_levels(df)

    print(generator.format_for_display(levels))

    logger.info(f"\n✓ System State : {levels.get('system_state')}")
    logger.info(f"✓ Zones Found  : {len(levels.get('zones', []))}")
    logger.info(f"✓ Zone Triggered: {levels.get('is_zone_triggered')}")
    logger.info("=" * 70)


if __name__ == "__main__":
    main()
