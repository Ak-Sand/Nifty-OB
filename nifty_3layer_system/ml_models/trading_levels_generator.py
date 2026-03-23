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


class TradingLevelsGenerator:
    """Convert ML predictions into actual trading levels"""
    
    def __init__(self, atr_multiplier: float = 1.5, buffer_pct: float = 0.05):
        """
        Initialize levels generator
        
        Args:
            atr_multiplier: How many ATRs for SL (1.5 ATR = conservative)
            buffer_pct: Buffer % for entry (0.05 = 0.05% above/below current)
        """
        self.predictor = LivePredictor()
        self.atr_multiplier = atr_multiplier
        self.buffer_pct = buffer_pct
        self.ist = pytz.timezone('Asia/Kolkata')
    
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
        
        Args:
            df: DataFrame with OHLCV data
            live_oc_data: Real option chain features (PCR, max pain, OI)
            ob_features: Order book imbalance features
            pattern_data: Pattern analysis result from PatternService.analyze()
        
        Returns:
            Dictionary with Level, Entry, Exit, SL, and metadata
        """
        # Generate features for quality checks (keep raw df for predict_direction)
        df_raw = df.copy() if ('rsi' not in df.columns or 'ema_20' not in df.columns) else None
        if 'rsi' not in df.columns or 'ema_20' not in df.columns:
            df = self.predictor.fe.generate_all_features(df, live_oc_data=live_oc_data)
        
        # Get ML prediction — pass RAW df so features are generated cleanly (not twice)
        predict_input = df_raw if df_raw is not None else df
        ml_result = self.predictor.predict_direction(predict_input, live_oc_data=live_oc_data, ob_features=ob_features, pattern_data=pattern_data)
        
        # Current market data
        current_price = df['close'].iloc[-1]
        atr = df['atr'].iloc[-1] if 'atr' in df.columns else (df['high'].iloc[-20:].mean() - df['low'].iloc[-20:].mean())
        
        # Get recent high/low for zone
        recent_high = df['high'].iloc[-20:].max()
        recent_low = df['low'].iloc[-20:].min()
        
        # Confidence-based risk/reward - convert from 0-100 to 0-1 scale
        confidence = ml_result['confidence'] / 100  # Convert to decimal
        
        # ========== NEUTRAL DIRECTION = WAIT (no clear trend) ==========
        if ml_result['direction'] == 'NEUTRAL':
            # Use probability bias to set correct level direction
            # so chart lines (entry/target/SL) make sense visually
            is_bearish_bias = ml_result.get('down_probability', 50) > ml_result.get('up_probability', 50)
            bias_dir = 'SELL' if is_bearish_bias else 'BUY'
            
            if is_bearish_bias:
                exit_target = round(current_price - atr * 1.5, 2)
                stoploss = round(current_price + atr * 1.0, 2)
            else:
                exit_target = round(current_price + atr * 1.5, 2)
                stoploss = round(current_price - atr * 1.0, 2)
            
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
                'risk_reward_ratio': 1.5,
                'current_price': round(current_price, 2),
                'atr': round(atr, 2),
                'recent_20c_high': round(recent_high, 2),
                'recent_20c_low': round(recent_low, 2),
                'wait_reason': "No clear trend — EMAs not aligned. Waiting for trend.",
                # Market data overlays
                'oc_pcr': ml_result.get('oc_pcr'),
                'oc_max_pain': ml_result.get('oc_max_pain'),
                'ob_imbalance': ml_result.get('ob_imbalance'),
                # Pattern analysis overlays
                'pattern_boost': ml_result.get('pattern_boost', 0),
                'pattern_direction': ml_result.get('pattern_direction'),
                'pattern_score': ml_result.get('pattern_score'),
                'pattern_summary': ml_result.get('pattern_summary'),
            }
        
        # ========== QUALITY FILTER CHECK ==========
        entry_quality = ml_result.get('entry_quality', ml_result['confidence'])
        trend_strength = ml_result.get('trend_strength', 50)
        quality = self._check_signal_quality(df, ml_result['direction'], ml_result['confidence'], entry_quality, trend_strength, ml_result=ml_result)
        
        if not quality['is_quality_signal']:
            # Signal failed quality check - return WAIT
            return {
                'direction': ml_result['direction'],
                'action': 'WAIT',
                'confidence': ml_result['confidence'],
                'up_probability': ml_result['up_probability'],
                'down_probability': ml_result['down_probability'],
                'timestamp_ist': self.get_ist_time(),
                'forecast_horizon': '15-30 minutes',
                
                # Quality info
                'quality_score': quality['quality_pct'],
                'quality_checks': quality['checks'],
                'rejection_reasons': quality['rejection_reasons'],
                
                # Partial levels (for reference only, NOT tradable)
                'level_zone': round(recent_low if ml_result['direction'] == 'BUY' else recent_high, 2),
                'entry': round(current_price, 2),
                'exit_target': round(current_price + atr * (1.5 if ml_result['direction'] == 'BUY' else -1.5), 2),
                'stoploss': round(current_price - atr * (1.0 if ml_result['direction'] == 'BUY' else -1.0), 2),
                'risk_reward_ratio': 1.5,
                
                # Current market info
                'current_price': round(current_price, 2),
                'atr': round(atr, 2),
                'recent_20c_high': round(recent_high, 2),
                'recent_20c_low': round(recent_low, 2),
                
                # Reason
                'wait_reason': f"Low quality signal ({quality['quality_pct']:.0f}%): {'; '.join(quality['rejection_reasons'][:2])}",
                # Pattern analysis overlays
                'pattern_boost': ml_result.get('pattern_boost', 0),
                'pattern_direction': ml_result.get('pattern_direction'),
                'pattern_score': ml_result.get('pattern_score'),
                'pattern_summary': ml_result.get('pattern_summary'),
            }
        
        # ========== QUALITY PASSED - Generate levels ==========
        if ml_result['direction'] == 'BUY':
            levels = self._calculate_buy_levels(
                current_price, atr, recent_high, recent_low, confidence, ml_result
            )
        else:
            levels = self._calculate_sell_levels(
                current_price, atr, recent_high, recent_low, confidence, ml_result
            )
        
        # Add quality info to levels
        levels['quality_score'] = quality['quality_pct']
        levels['quality_checks'] = quality['checks']
        # Add pattern analysis overlays
        levels['pattern_boost'] = ml_result.get('pattern_boost', 0)
        levels['pattern_direction'] = ml_result.get('pattern_direction')
        levels['pattern_score'] = ml_result.get('pattern_score')
        levels['pattern_summary'] = ml_result.get('pattern_summary')
        
        return levels
    
    def _calculate_buy_levels(self, price, atr, high, low, confidence, ml_result) -> Dict:
        """Calculate BUY setup levels using actual support/resistance"""
        
        # LEVEL (Zone): Support zone for potential bounce
        level_zone = low  # Recent 20-candle low = support zone
        
        # ENTRY: At current price (no artificial buffer that creates false resistance)
        entry = round(price, 2)
        
        # EXIT TARGET: Based on confidence
        if confidence >= 0.75:
            target_atr = atr * 2.5
        elif confidence >= 0.65:
            target_atr = atr * 2.0
        else:
            target_atr = atr * 1.5
        
        exit_price = entry + target_atr
        
        # STOPLOSS: Below recent support (not arbitrary ATR distance)
        # Use the lower of: ATR-based SL or distance to support zone
        atr_sl = entry - (atr * self.atr_multiplier)
        support_sl = low - (atr * 0.3)  # Slightly below support
        sl_price = max(atr_sl, support_sl)  # Tighter SL (closer to entry)
        
        # Cap SL at 25 points max
        if entry - sl_price > 25:
            sl_price = entry - 25
        
        # Risk/Reward Ratio
        risk = entry - sl_price
        reward = exit_price - entry
        rr_ratio = reward / risk if risk > 0 else 0
        
        return {
            'direction': 'BUY',
            'confidence': ml_result['confidence'],
            'up_probability': ml_result['up_probability'],
            'down_probability': ml_result['down_probability'],
            'action': ml_result['action'],
            'timestamp_ist': self.get_ist_time(),
            'forecast_horizon': '15-30 minutes',
            
            # TRADING LEVELS
            'level_zone': round(level_zone, 2),
            'entry': round(entry, 2),
            'exit_target': round(exit_price, 2),
            'stoploss': round(sl_price, 2),
            
            # METRICS
            'current_price': round(price, 2),
            'atr': round(atr, 2),
            'risk_per_trade': round(risk, 2),
            'reward_per_trade': round(reward, 2),
            'risk_reward_ratio': round(rr_ratio, 2),
            'recent_20c_high': round(high, 2),
            'recent_20c_low': round(low, 2),
            
            # SIGNALS
            'zone_description': f"Support zone between {round(low, 2)} - {round(level_zone + (atr*0.5), 2)}",
            'entry_description': f"Buy on touch of {round(level_zone, 2)} or break above {round(entry, 2)}",
            'exit_description': f"Take profit at {round(exit_price, 2)} (target {round(target_atr, 2)} points)",
            'sl_description': f"Stop loss at {round(sl_price, 2)} (risk {round(risk, 2)} points)"
        }
    
    def _calculate_sell_levels(self, price, atr, high, low, confidence, ml_result) -> Dict:
        """Calculate SELL setup levels using actual support/resistance"""
        
        # LEVEL (Zone): Resistance zone for potential pullback
        level_zone = high  # Recent 20-candle high = resistance zone
        
        # ENTRY: At current price (no artificial buffer)
        entry = round(price, 2)
        
        # EXIT TARGET: Based on confidence
        if confidence >= 0.75:
            target_atr = atr * 2.5
        elif confidence >= 0.65:
            target_atr = atr * 2.0
        else:
            target_atr = atr * 1.5
        
        exit_price = entry - target_atr
        
        # STOPLOSS: Above recent resistance
        atr_sl = entry + (atr * self.atr_multiplier)
        resistance_sl = high + (atr * 0.3)  # Slightly above resistance
        sl_price = min(atr_sl, resistance_sl)  # Tighter SL
        
        # Cap SL at 25 points max
        if sl_price - entry > 25:
            sl_price = entry + 25
        
        # Risk/Reward Ratio
        risk = sl_price - entry
        reward = entry - exit_price
        rr_ratio = reward / risk if risk > 0 else 0
        
        return {
            'direction': 'SELL',
            'confidence': ml_result['confidence'],
            'up_probability': ml_result['up_probability'],
            'down_probability': ml_result['down_probability'],
            'action': ml_result['action'],
            'timestamp_ist': self.get_ist_time(),
            'forecast_horizon': '15-30 minutes',
            
            # TRADING LEVELS
            'level_zone': round(level_zone, 2),
            'entry': round(entry, 2),
            'exit_target': round(exit_price, 2),
            'stoploss': round(sl_price, 2),
            
            # METRICS
            'current_price': round(price, 2),
            'atr': round(atr, 2),
            'risk_per_trade': round(risk, 2),
            'reward_per_trade': round(reward, 2),
            'risk_reward_ratio': round(rr_ratio, 2),
            'recent_20c_high': round(high, 2),
            'recent_20c_low': round(low, 2),
            
            # SIGNALS
            'zone_description': f"Resistance zone between {round(high - (atr*0.5), 2)} - {round(level_zone, 2)}",
            'entry_description': f"Sell on touch of {round(level_zone, 2)} or break below {round(entry, 2)}",
            'exit_description': f"Take profit at {round(exit_price, 2)} (target {round(target_atr, 2)} points)",
            'sl_description': f"Stop loss at {round(sl_price, 2)} (risk {round(risk, 2)} points)"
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
