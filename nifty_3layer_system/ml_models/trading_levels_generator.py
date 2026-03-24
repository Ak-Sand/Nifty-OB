"""
TRADING LEVELS GENERATOR: Convert ML Predictions to Actual Trading Setup
- Uses ML probability to calculate Level, Entry, Exit, SL
- IST timezone
- 15-30min forecast
"""

import pandas as pd
import numpy as np
from datetime import datetime, timedelta
import pytz
from loguru import logger
from typing import Dict, Optional
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from ml_models.live_predictor import LivePredictor
from intelligence.regime_detector import RegimeDetector
from intelligence.volume_profile import VolumeProfile
from intelligence.vix_analyzer import VIXAnalyzer


class TradingLevelsGenerator:
    """Convert ML predictions into actual trading levels with market-aware intelligence."""
    
    def __init__(self, atr_multiplier: float = 1.5, dhan_client=None):
        self.predictor = LivePredictor()
        self.atr_multiplier = atr_multiplier
        self.ist = pytz.timezone('Asia/Kolkata')
        
        # Tier 1 intelligence engines
        self.regime_detector = RegimeDetector()
        self.volume_profile = VolumeProfile(num_bins=50)
        self.vix_analyzer = VIXAnalyzer(dhan_client=dhan_client)
    
    def get_ist_time(self) -> str:
        """Get current time in IST"""
        ist_now = datetime.now(self.ist)
        return ist_now.strftime("%Y-%m-%d %H:%M:%S IST")
    
    def _check_signal_quality(self, df: pd.DataFrame, direction: str, ml_confidence: float, entry_quality: float = 50, trend_strength: float = 0, ml_result: dict = None) -> Dict:
        """
        Check if signal quality is high enough to trade.
        
        Quality checks:
        1. Trend strength >= 50% (6-EMA alignment + MTF)
        2. Entry quality >= 55% (ML timing model)
        3. RSI not extreme against direction
        4. MACD histogram confirms direction
        5. Not in choppy market
        6. Option chain alignment (if available)
        """
        quality_score = 0
        max_score = 6  # 6 checks now
        rejection_reasons = []
        
        # Get latest values
        close = df['close'].iloc[-1]
        
        # === CHECK 1: Trend Strength >=50% (EMA alignment) ===
        if trend_strength >= 70:
            quality_score += 1
        elif trend_strength >= 50:
            quality_score += 0.7
        else:
            rejection_reasons.append(f"Weak trend: {trend_strength:.0f}% < 50%")
        
        # === CHECK 2: Entry Quality >= 45% (ML timing) ===
        if entry_quality >= 65:
            quality_score += 1
        elif entry_quality >= 45:
            quality_score += 0.7
        else:
            rejection_reasons.append(f"Poor entry timing: {entry_quality:.0f}% < 45%")
        
        # === CHECK 3: RSI Not Extreme Against Direction ===
        rsi = df['rsi'].iloc[-1] if 'rsi' in df.columns else 50
        
        if direction == 'BUY':
            if rsi < 70:  # Not overbought
                quality_score += 1
            elif rsi < 80:  # Slightly overbought
                quality_score += 0.5
            else:
                rejection_reasons.append(f"RSI overbought: {rsi:.1f} - risky to BUY")
            
            # Bonus: RSI coming from oversold (good for BUY)
            if rsi < 40:
                quality_score += 0.5
        else:  # SELL
            if rsi > 30:  # Not oversold
                quality_score += 1
            elif rsi > 20:  # Slightly oversold
                quality_score += 0.5
            else:
                rejection_reasons.append(f"RSI oversold: {rsi:.1f} - risky to SELL")
            
            # Bonus: RSI coming from overbought (good for SELL)
            if rsi > 60:
                quality_score += 0.5
        
        # === CHECK 4: MACD Histogram Direction ===
        macd_hist = df['macd_histogram'].iloc[-1] if 'macd_histogram' in df.columns else 0
        macd_hist_prev = df['macd_histogram'].iloc[-2] if 'macd_histogram' in df.columns and len(df) > 1 else 0
        
        if direction == 'BUY':
            if macd_hist > 0 or (macd_hist > macd_hist_prev):  # Positive or improving
                quality_score += 1
            else:
                rejection_reasons.append(f"MACD bearish: histogram {macd_hist:.2f}")
        else:  # SELL
            if macd_hist < 0 or (macd_hist < macd_hist_prev):  # Negative or declining
                quality_score += 1
            else:
                rejection_reasons.append(f"MACD bullish: histogram {macd_hist:.2f}")
        
        # === CHECK 5: Not in Choppy/Ranging Market ===
        # Check if recent candles are too choppy (many direction changes)
        recent_changes = df['close'].iloc[-10:].diff().dropna()
        direction_changes = (recent_changes > 0).astype(int).diff().abs().sum()
        
        if direction_changes <= 5:  # Trending, not choppy
            quality_score += 1
        elif direction_changes <= 7:
            quality_score += 0.5
        else:
            rejection_reasons.append(f"Choppy market: {int(direction_changes)} direction changes in 10 candles")
        
        # === CHECK 6: Option Chain Alignment (if real OC data available) ===
        oc_pcr = ml_result.get('oc_pcr') if ml_result else None
        oc_score = 0.5  # Neutral default
        if oc_pcr is not None:
            if direction == 'BUY' and oc_pcr > 0.9:  # Put heavy = bullish support
                oc_score = 1.0
            elif direction == 'SELL' and oc_pcr < 1.1:  # Call heavy = bearish support
                oc_score = 1.0
            elif direction == 'BUY' and oc_pcr < 0.6:
                oc_score = 0
                rejection_reasons.append(f"OC bearish: PCR {oc_pcr:.2f} (call heavy, risky to BUY)")
            elif direction == 'SELL' and oc_pcr > 1.8:
                oc_score = 0
                rejection_reasons.append(f"OC bullish: PCR {oc_pcr:.2f} (put heavy, risky to SELL)")
            else:
                oc_score = 0.5
        quality_score += oc_score
        
        # Final quality assessment
        quality_pct = (quality_score / max_score) * 100
        is_quality_signal = quality_pct >= 50  # Need at least 50% quality (3/6 checks)
        
        return {
            'quality_score': quality_score,
            'max_score': max_score,
            'quality_pct': quality_pct,
            'is_quality_signal': is_quality_signal,
            'rejection_reasons': rejection_reasons,
            'checks': {
                'ml_confidence': ml_confidence,
                'entry_quality': entry_quality,
                'trend_strength': trend_strength,
                'rsi': rsi,
                'macd_histogram': macd_hist,
                'close': close
            }
        }
    
    def calculate_levels(self, df: pd.DataFrame, live_oc_data: dict = None, ob_features: dict = None, pattern_data: dict = None) -> Dict:
        """
        Convert ML prediction to trading levels WITH QUALITY FILTERS
        + Market Regime + Volume Profile + VIX-adjusted sizing.
        """
        # Generate features for quality checks (keep raw df for predict_direction)
        df_raw = df.copy() if ('rsi' not in df.columns or 'ema_20' not in df.columns) else None
        if 'rsi' not in df.columns or 'ema_20' not in df.columns:
            df = self.predictor.fe.generate_all_features(df, live_oc_data=live_oc_data)
        
        # Get ML prediction
        predict_input = df_raw if df_raw is not None else df
        ml_result = self.predictor.predict_direction(predict_input, live_oc_data=live_oc_data, ob_features=ob_features, pattern_data=pattern_data)
        
        # Current market data
        current_price = df['close'].iloc[-1]
        atr = df['atr'].iloc[-1] if 'atr' in df.columns else (df['high'].iloc[-20:].mean() - df['low'].iloc[-20:].mean())
        
        recent_high = df['high'].iloc[-20:].max()
        recent_low = df['low'].iloc[-20:].min()
        confidence = ml_result['confidence'] / 100
        
        # ═══ TIER 1 INTELLIGENCE ═══
        # Use raw OHLCV (not feature-enriched df) for regime & profile analysis
        intel_df = df_raw if df_raw is not None else df
        
        # 1. Market Regime Detection
        regime_data = self.regime_detector.classify(intel_df)
        
        # 2. Volume Profile — today's data only for intraday relevance
        today = pd.Timestamp.now().normalize()
        today_df = intel_df[intel_df.index >= today] if hasattr(intel_df.index, 'date') else intel_df
        if len(today_df) >= 15:
            vol_profile = self.volume_profile.build_profile(today_df)
        else:
            # Early morning or insufficient data — use last 50 candles
            vol_profile = self.volume_profile.build_profile(intel_df, lookback=50)
        
        # 3. ATR-based Volatility Analysis (replaces broken VIX API)
        vix_data = self.vix_analyzer.analyze(atr, current_price, intel_df)
        
        # ═══ REGIME-BASED TRADE FILTER ═══
        # If regime says don't trade, override with WAIT regardless of ML
        regime_blocked = False
        if not regime_data.get('should_trade', True):
            regime_blocked = True
        if vix_data and not vix_data.get('trade_allowed', True):
            regime_blocked = True
        
        # ========== NEUTRAL DIRECTION = WAIT ==========
        if ml_result['direction'] == 'NEUTRAL':
            is_bearish_bias = ml_result.get('down_probability', 50) > ml_result.get('up_probability', 50)
            bias_dir = 'SELL' if is_bearish_bias else 'BUY'
            
            # Use volume profile for sensible levels even in WAIT
            vp_levels = self.volume_profile.get_nearest_levels(current_price, vol_profile, bias_dir)
            if is_bearish_bias:
                exit_target = round(vp_levels['target_level'], 2)
                stoploss = round(vp_levels['sl_level'], 2)
            else:
                exit_target = round(vp_levels['target_level'], 2)
                stoploss = round(vp_levels['sl_level'], 2)
            
            risk = abs(current_price - stoploss)
            reward = abs(exit_target - current_price)
            
            return {
                'direction': bias_dir,
                'action': 'WAIT',
                'confidence': ml_result['confidence'],
                'up_probability': ml_result['up_probability'],
                'down_probability': ml_result['down_probability'],
                'entry_quality': ml_result.get('entry_quality', 0),
                'trend_strength': ml_result.get('trend_strength', 0),
                'timestamp_ist': self.get_ist_time(),
                'forecast_horizon': '15-30 minutes',
                'quality_score': 0,
                'level_zone': round((recent_high + recent_low) / 2, 2),
                'entry': round(current_price, 2),
                'exit_target': exit_target,
                'stoploss': stoploss,
                'risk_reward_ratio': round(reward / (risk + 1e-10), 2),
                'current_price': round(current_price, 2),
                'atr': round(atr, 2),
                'recent_20c_high': round(recent_high, 2),
                'recent_20c_low': round(recent_low, 2),
                'wait_reason': f"No clear trend \u2014 EMAs not aligned. Regime: {regime_data['regime']}",
                # Market data overlays
                'oc_pcr': ml_result.get('oc_pcr'),
                'oc_max_pain': ml_result.get('oc_max_pain'),
                'ob_imbalance': ml_result.get('ob_imbalance'),
                # Pattern analysis overlays
                'pattern_boost': ml_result.get('pattern_boost', 0),
                'pattern_direction': ml_result.get('pattern_direction'),
                'pattern_score': ml_result.get('pattern_score'),
                'pattern_summary': ml_result.get('pattern_summary'),
                # Tier 1 intelligence overlays
                'regime': regime_data.get('regime'),
                'regime_strength': regime_data.get('regime_strength'),
                'regime_note': regime_data.get('regime_note'),
                'adx': regime_data.get('adx'),
                'hurst': regime_data.get('hurst'),
                'vol_regime': vix_data.get('vol_regime') if vix_data else None,
                'vol_label': vix_data.get('vol_label') if vix_data else None,
                'vol_trend': vix_data.get('vol_trend') if vix_data else None,
                'atr_pct': vix_data.get('atr_pct') if vix_data else None,
                'poc': vol_profile.get('poc'),
                'vah': vol_profile.get('vah'),
                'val': vol_profile.get('val'),
            }
        
        # ========== QUALITY FILTER CHECK ==========
        entry_quality = ml_result.get('entry_quality', ml_result['confidence'])
        trend_strength = ml_result.get('trend_strength', 50)
        quality = self._check_signal_quality(df, ml_result['direction'], ml_result['confidence'], entry_quality, trend_strength, ml_result=ml_result)
        
        if not quality['is_quality_signal'] or regime_blocked:
            # Signal failed quality check or regime blocked — WAIT
            wait_reason = ''
            if regime_blocked:
                wait_reason = f"Regime: {regime_data['regime']} \u2014 {regime_data.get('regime_note', 'No trade')}"
            else:
                wait_reason = f"Low quality ({quality['quality_pct']:.0f}%): {'; '.join(quality['rejection_reasons'][:2])}"
            
            # Use volume profile for reference levels
            vp_levels = self.volume_profile.get_nearest_levels(
                current_price, vol_profile, ml_result['direction'])
            
            if ml_result['direction'] == 'BUY':
                ref_target = round(vp_levels['target_level'], 2)
                ref_sl = round(vp_levels['sl_level'], 2)
            else:
                ref_target = round(vp_levels['target_level'], 2)
                ref_sl = round(vp_levels['sl_level'], 2)
            
            ref_risk = abs(current_price - ref_sl)
            ref_reward = abs(ref_target - current_price)
            
            return {
                'direction': ml_result['direction'],
                'action': 'WAIT',
                'confidence': ml_result['confidence'],
                'up_probability': ml_result['up_probability'],
                'down_probability': ml_result['down_probability'],
                'timestamp_ist': self.get_ist_time(),
                'forecast_horizon': '15-30 minutes',
                
                'quality_score': quality['quality_pct'],
                'quality_checks': quality['checks'],
                'rejection_reasons': quality['rejection_reasons'],
                
                'level_zone': round(recent_low if ml_result['direction'] == 'BUY' else recent_high, 2),
                'entry': round(current_price, 2),
                'exit_target': ref_target,
                'stoploss': ref_sl,
                'risk_reward_ratio': round(ref_reward / (ref_risk + 1e-10), 2),
                
                'current_price': round(current_price, 2),
                'atr': round(atr, 2),
                'recent_20c_high': round(recent_high, 2),
                'recent_20c_low': round(recent_low, 2),
                
                'wait_reason': wait_reason,
                'pattern_boost': ml_result.get('pattern_boost', 0),
                'pattern_direction': ml_result.get('pattern_direction'),
                'pattern_score': ml_result.get('pattern_score'),
                'pattern_summary': ml_result.get('pattern_summary'),
                # Tier 1 intelligence
                'regime': regime_data.get('regime'),
                'regime_strength': regime_data.get('regime_strength'),
                'regime_note': regime_data.get('regime_note'),
                'adx': regime_data.get('adx'),
                'hurst': regime_data.get('hurst'),
                'vol_regime': vix_data.get('vol_regime') if vix_data else None,
                'vol_label': vix_data.get('vol_label') if vix_data else None,
                'vol_trend': vix_data.get('vol_trend') if vix_data else None,
                'atr_pct': vix_data.get('atr_pct') if vix_data else None,
                'poc': vol_profile.get('poc'),
                'vah': vol_profile.get('vah'),
                'val': vol_profile.get('val'),
            }
        
        # ========== QUALITY PASSED - Generate structure-aware levels ==========
        
        # Get structure levels from volume profile
        vp_levels = self.volume_profile.get_nearest_levels(
            current_price, vol_profile, ml_result['direction'])
        
        # Get VIX multipliers
        sl_mult = vix_data.get('sl_multiplier', 1.0) if vix_data else 1.0
        tgt_mult = vix_data.get('target_multiplier', 1.0) if vix_data else 1.0
        
        if ml_result['direction'] == 'BUY':
            levels = self._calculate_buy_levels(
                current_price, atr, recent_high, recent_low, confidence,
                ml_result, vp_levels, sl_mult, tgt_mult
            )
        else:
            levels = self._calculate_sell_levels(
                current_price, atr, recent_high, recent_low, confidence,
                ml_result, vp_levels, sl_mult, tgt_mult
            )
        
        # Add quality + intelligence overlays
        levels['quality_score'] = quality['quality_pct']
        levels['quality_checks'] = quality['checks']
        levels['pattern_boost'] = ml_result.get('pattern_boost', 0)
        levels['pattern_direction'] = ml_result.get('pattern_direction')
        levels['pattern_score'] = ml_result.get('pattern_score')
        levels['pattern_summary'] = ml_result.get('pattern_summary')
        # Tier 1 intelligence
        levels['regime'] = regime_data.get('regime')
        levels['regime_strength'] = regime_data.get('regime_strength')
        levels['regime_note'] = regime_data.get('regime_note')
        levels['adx'] = regime_data.get('adx')
        levels['hurst'] = regime_data.get('hurst')
        levels['is_squeeze'] = regime_data.get('is_squeeze', False)
        levels['vol_regime'] = vix_data.get('vol_regime') if vix_data else None
        levels['vol_label'] = vix_data.get('vol_label') if vix_data else None
        levels['vol_trend'] = vix_data.get('vol_trend') if vix_data else None
        levels['atr_pct'] = vix_data.get('atr_pct') if vix_data else None
        levels['poc'] = vol_profile.get('poc')
        levels['vah'] = vol_profile.get('vah')
        levels['val'] = vol_profile.get('val')
        
        return levels
    
    def _calculate_buy_levels(self, price, atr, high, low, confidence, ml_result,
                               vp_levels: Dict = None, sl_mult: float = 1.0,
                               tgt_mult: float = 1.0) -> Dict:
        """Calculate BUY levels using volume profile structure + VIX scaling."""
        
        entry = round(price, 2)
        
        # ── TARGET: Structure-aware ──
        # Start with ATR-based target, but CAP at next resistance (volume profile)
        if confidence >= 0.75:
            target_atr = atr * 2.5
        elif confidence >= 0.65:
            target_atr = atr * 2.0
        else:
            target_atr = atr * 1.5
        
        target_atr *= tgt_mult  # VIX adjustment
        atr_target = entry + target_atr
        
        # If volume profile resistance is closer, use it (don't fight the wall)
        if vp_levels and vp_levels['resistance'] > entry:
            structure_target = vp_levels['resistance']
            # Use the CLOSER of ATR target or structure resistance
            # But ensure minimum 1:1 R:R is still achievable
            exit_price = min(atr_target, structure_target)
        else:
            exit_price = atr_target
        
        # ── STOPLOSS: Behind structure support ──
        # Place SL behind the nearest volume support, not arbitrary ATR
        atr_sl = entry - (atr * self.atr_multiplier * sl_mult)
        
        if vp_levels and vp_levels['support'] < entry:
            structure_sl = vp_levels['support'] - (atr * 0.2)  # Below structure
            # Use structure SL if it's tighter than ATR SL
            sl_price = max(structure_sl, atr_sl)
        else:
            support_sl = low - (atr * 0.3)
            sl_price = max(atr_sl, support_sl)
        
        # Dynamic SL cap based on VIX (not hard 25)
        max_sl = atr * 2.5 * sl_mult  # ~2.5 ATR max, scaled by VIX
        max_sl = max(max_sl, 15)  # At least 15 points
        if entry - sl_price > max_sl:
            sl_price = entry - max_sl
        
        # Ensure minimum R:R of 1.0
        risk = entry - sl_price
        reward = exit_price - entry
        if reward < risk and risk > 0:
            exit_price = entry + risk  # Force at least 1:1
            reward = risk
        
        rr_ratio = reward / risk if risk > 0 else 0
        level_zone = vp_levels['support'] if vp_levels else low
        
        return {
            'direction': 'BUY',
            'confidence': ml_result['confidence'],
            'up_probability': ml_result['up_probability'],
            'down_probability': ml_result['down_probability'],
            'action': ml_result['action'],
            'timestamp_ist': self.get_ist_time(),
            'forecast_horizon': '15-30 minutes',
            'level_zone': round(level_zone, 2),
            'entry': round(entry, 2),
            'exit_target': round(exit_price, 2),
            'stoploss': round(sl_price, 2),
            'current_price': round(price, 2),
            'atr': round(atr, 2),
            'risk_per_trade': round(risk, 2),
            'reward_per_trade': round(reward, 2),
            'risk_reward_ratio': round(rr_ratio, 2),
            'recent_20c_high': round(high, 2),
            'recent_20c_low': round(low, 2),
            'zone_description': f"VP Support {round(level_zone, 2)} | POC {vp_levels['poc'] if vp_levels else '--'}",
            'entry_description': f"Buy at {round(entry, 2)}",
            'exit_description': f"Target {round(exit_price, 2)} ({round(reward, 1)}pts)",
            'sl_description': f"SL {round(sl_price, 2)} ({round(risk, 1)}pts)"
        }
    
    def _calculate_sell_levels(self, price, atr, high, low, confidence, ml_result,
                                vp_levels: Dict = None, sl_mult: float = 1.0,
                                tgt_mult: float = 1.0) -> Dict:
        """Calculate SELL levels using volume profile structure + VIX scaling."""
        
        entry = round(price, 2)
        
        # ── TARGET: Structure-aware ──
        if confidence >= 0.75:
            target_atr = atr * 2.5
        elif confidence >= 0.65:
            target_atr = atr * 2.0
        else:
            target_atr = atr * 1.5
        
        target_atr *= tgt_mult  # VIX adjustment
        atr_target = entry - target_atr
        
        # Cap at next volume support (don't fight the floor)
        if vp_levels and vp_levels['support'] < entry:
            structure_target = vp_levels['support']
            exit_price = max(atr_target, structure_target)
        else:
            exit_price = atr_target
        
        # ── STOPLOSS: Above structure resistance ──
        atr_sl = entry + (atr * self.atr_multiplier * sl_mult)
        
        if vp_levels and vp_levels['resistance'] > entry:
            structure_sl = vp_levels['resistance'] + (atr * 0.2)
            sl_price = min(structure_sl, atr_sl)
        else:
            resistance_sl = high + (atr * 0.3)
            sl_price = min(atr_sl, resistance_sl)
        
        # Dynamic SL cap
        max_sl = atr * 2.5 * sl_mult
        max_sl = max(max_sl, 15)
        if sl_price - entry > max_sl:
            sl_price = entry + max_sl
        
        # Ensure minimum R:R of 1.0
        risk = sl_price - entry
        reward = entry - exit_price
        if reward < risk and risk > 0:
            exit_price = entry - risk
            reward = risk
        
        rr_ratio = reward / risk if risk > 0 else 0
        level_zone = vp_levels['resistance'] if vp_levels else high
        
        return {
            'direction': 'SELL',
            'confidence': ml_result['confidence'],
            'up_probability': ml_result['up_probability'],
            'down_probability': ml_result['down_probability'],
            'action': ml_result['action'],
            'timestamp_ist': self.get_ist_time(),
            'forecast_horizon': '15-30 minutes',
            'level_zone': round(level_zone, 2),
            'entry': round(entry, 2),
            'exit_target': round(exit_price, 2),
            'stoploss': round(sl_price, 2),
            'current_price': round(price, 2),
            'atr': round(atr, 2),
            'risk_per_trade': round(risk, 2),
            'reward_per_trade': round(reward, 2),
            'risk_reward_ratio': round(rr_ratio, 2),
            'recent_20c_high': round(high, 2),
            'recent_20c_low': round(low, 2),
            'zone_description': f"VP Resistance {round(level_zone, 2)} | POC {vp_levels['poc'] if vp_levels else '--'}",
            'entry_description': f"Sell at {round(entry, 2)}",
            'exit_description': f"Target {round(exit_price, 2)} ({round(reward, 1)}pts)",
            'sl_description': f"SL {round(sl_price, 2)} ({round(risk, 1)}pts)"
        }
    
    def format_for_display(self, levels: Dict) -> str:
        """Format levels for beautiful display"""
        
        output = f"""
╔══════════════════════════════════════════════════════════════════════════╗
║                     TRADING LEVELS - 15-30 MIN FORECAST                 ║
╚══════════════════════════════════════════════════════════════════════════╝

⏰ TIME (IST):             {levels['timestamp_ist']}
📊 FORECAST HORIZON:      {levels['forecast_horizon']}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

📈 ML PREDICTION:
   Direction:            {levels['direction']}
   Confidence:           {levels['confidence']:.1f}%
   UP Probability:       {levels['up_probability']:.1f}%
   DOWN Probability:     {levels['down_probability']:.1f}%
   Action:               {levels['action']} {'✓ TRADE THIS!' if levels['action'] != 'WAIT' else '✗ SKIP (low confidence)'}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

💰 CURRENT MARKET:
   Price Now:            {levels['current_price']}
   ATR (Volatility):     {levels['atr']}
   20-Candle High:       {levels['recent_20c_high']}
   20-Candle Low:        {levels['recent_20c_low']}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

🎯 TRADING SETUP:

   📍 LEVEL/ZONE:       {levels['level_zone']}
      └─ {levels['zone_description']}
   
   📥 ENTRY:            {levels['entry']}
      └─ {levels['entry_description']}
   
   ✅ EXIT TARGET:      {levels['exit_target']}
      └─ {levels['exit_description']}
   
   🛑 STOP LOSS:        {levels['stoploss']}
      └─ {levels['sl_description']}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

📊 RISK/REWARD:
   Risk per Trade:       {levels['risk_per_trade']} points
   Reward per Trade:     {levels['reward_per_trade']} points
   Risk:Reward Ratio:    1:{levels['risk_reward_ratio']}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
        return output


def main():
    """Test trading levels generation"""
    from ml_models.data_extractor import DataExtractor
    
    logger.info("=" * 70)
    logger.info("TRADING LEVELS GENERATOR TEST")
    logger.info("=" * 70)
    
    # Fetch recent data
    extractor = DataExtractor()
    df = extractor.fetch_historical_data(days=5, interval=5)
    
    logger.info(f"Fetched {len(df)} candles")
    
    # Generate levels
    generator = TradingLevelsGenerator()
    levels = generator.calculate_levels(df)
    
    # Display
    print(generator.format_for_display(levels))
    
    logger.info("\n" + "=" * 70)
    logger.info("✓ LEVELS GENERATED SUCCESSFULLY")
    logger.info("=" * 70)


if __name__ == "__main__":
    main()
