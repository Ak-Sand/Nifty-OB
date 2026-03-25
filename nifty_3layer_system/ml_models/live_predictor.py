"""
LIVE PREDICTOR: Real-Time Trend-Following Entry Quality Prediction
- Direction from 6-EMA trend alignment (5,12,20,50,100,200)
- ML model judges entry TIMING quality (profitable vs unprofitable setup)  
- Multi-timeframe confirmation (5m + 15m + 1h)
- Real option chain + order book data when available
- Pattern analysis (TA-Lib candlestick + chart patterns) for confidence boost
"""

import pandas as pd
import numpy as np
from pathlib import Path
import pickle
from datetime import datetime
from loguru import logger
from typing import Dict, Optional
import sys
sys.path.append(str(Path(__file__).parent.parent))

from ml_models.feature_engineer import FeatureEngineer


class LivePredictor:
    """
    Trend-following predictor with ML timing filter + real market data.
    
    Direction: 6-EMA alignment (5,12,20,50,100,200) + MTF confirmation
    Timing: XGBoost entry quality model
    Edge: Real option chain (PCR, max pain, OI) + order book imbalance
    """
    
    def __init__(self, model_path: Optional[str] = None):
        self.fe = FeatureEngineer()
        self.model = None
        self.feature_cols = self.fe.get_feature_columns()
        
        if model_path is None:
            model_path = Path(__file__).parent.parent / "models" / "xgboost_direction_model.pkl"
        
        self.load_model(model_path)
    
    def load_model(self, model_path: Path):
        """Load trained model from disk"""
        if not Path(model_path).exists():
            raise FileNotFoundError(f"Model not found: {model_path}\nRun model_trainer.py first!")
        
        with open(model_path, 'rb') as f:
            self.model = pickle.load(f)
        
        logger.info(f"✓ Model loaded: {model_path}")
    
    def prepare_live_data(self, df: pd.DataFrame, live_oc_data: dict = None) -> pd.DataFrame:
        """Generate features from live candle data, return latest row"""
        df_features = self.fe.generate_all_features(df, live_oc_data=live_oc_data)
        return df_features.iloc[[-1]]
    
    def _determine_trend(self, df_prepared: pd.DataFrame) -> tuple:
        """
        Determine market direction from 6-EMA alignment + multi-timeframe.
        
        EMAs used: 5, 12, 20, 50, 100, 200
        Perfect bullish: EMA5 > EMA12 > EMA20 > EMA50 > EMA100 > EMA200
        Perfect bearish: Reverse
        
        Also considers:
        - MTF agreement (5m + 15m + 1h)
        - Price position relative to EMA ribbon
        
        Returns:
            (direction: str, trend_strength: float)
            direction: 'BUY', 'SELL', or 'NEUTRAL'
            trend_strength: 0-100 score of how strong the trend alignment is
        """
        # Get ALL 6 EMA values from prepared features
        close = df_prepared['close'].iloc[-1] if 'close' in df_prepared.columns else 0
        ema5 = df_prepared['ema_5'].iloc[-1] if 'ema_5' in df_prepared.columns else close
        ema12 = df_prepared['ema_12'].iloc[-1] if 'ema_12' in df_prepared.columns else close
        ema20 = df_prepared['ema_20'].iloc[-1] if 'ema_20' in df_prepared.columns else close
        ema50 = df_prepared['ema_50'].iloc[-1] if 'ema_50' in df_prepared.columns else close
        ema100 = df_prepared['ema_100'].iloc[-1] if 'ema_100' in df_prepared.columns else close
        ema200 = df_prepared['ema_200'].iloc[-1] if 'ema_200' in df_prepared.columns else close
        
        # Count correctly ordered EMA pairs (5 pairs total)
        bull_pairs = sum([
            ema5 > ema12, ema12 > ema20, ema20 > ema50, 
            ema50 > ema100, ema100 > ema200
        ])
        bear_pairs = sum([
            ema5 < ema12, ema12 < ema20, ema20 < ema50, 
            ema50 < ema100, ema100 < ema200
        ])
        
        # EMA spread (wider = stronger trend)
        ema_spread_5_20 = abs(ema5 - ema20) / close * 10000  # basis points
        
        # Multi-timeframe agreement boost
        mtf = df_prepared['mtf_agreement'].iloc[-1] if 'mtf_agreement' in df_prepared.columns else 0
        
        # Price position in EMA ribbon
        ribbon_pos = df_prepared['price_vs_ema_ribbon'].iloc[-1] if 'price_vs_ema_ribbon' in df_prepared.columns else 0.5
        
        if bull_pairs >= 4:  # At least 4 of 5 pairs aligned bullish
            direction = "BUY"
            # Base 60 + pair bonus + spread bonus + MTF bonus
            base = 60 + (bull_pairs - 4) * 10  # 60-70 base
            spread_bonus = min(ema_spread_5_20 * 1.5, 15)
            mtf_bonus = max(mtf, 0) * 5  # +5 per aligned timeframe
            trend_strength = min(base + spread_bonus + mtf_bonus, 100)
            
        elif bear_pairs >= 4:  # At least 4 of 5 pairs aligned bearish
            direction = "SELL"
            base = 60 + (bear_pairs - 4) * 10
            spread_bonus = min(ema_spread_5_20 * 1.5, 15)
            mtf_bonus = max(-mtf, 0) * 5  # MTF should be negative for SELL
            trend_strength = min(base + spread_bonus + mtf_bonus, 100)
            
        elif bull_pairs >= 3 and ribbon_pos > 0.6:  # Partial bull with price above most EMAs
            direction = "BUY"
            trend_strength = min(40 + ema_spread_5_20 * 2 + max(mtf, 0) * 5, 65)
            
        elif bear_pairs >= 3 and ribbon_pos < 0.4:  # Partial bear with price below most EMAs
            direction = "SELL"
            trend_strength = min(40 + ema_spread_5_20 * 2 + max(-mtf, 0) * 5, 65)
            
        else:
            direction = "NEUTRAL"
            trend_strength = 0
        
        return direction, trend_strength
    
    def predict_direction(self, df: pd.DataFrame, live_oc_data: dict = None, ob_features: dict = None, pattern_data: dict = None) -> Dict:
        """
        Predict using TREND for direction + ML for entry timing quality.
        
        Args:
            df: OHLCV DataFrame
            live_oc_data: Real option chain data (PCR, max pain, OI) from OptionChainFeatures
            ob_features: Order book features from OrderBookFeatures
            pattern_data: Pattern analysis result from PatternService.analyze()
        
        Returns:
            {
                'direction': 'BUY' | 'SELL' | 'NEUTRAL',
                'confidence': float (0-100),
                'entry_quality': float (0-100),
                'trend_strength': float (0-100),
                'up_probability': float (0-100),
                'down_probability': float (0-100),
                'action': 'BUY' | 'SELL' | 'WAIT',
                'timestamp': str,
                'oc_pcr': float (if available),
                'oc_max_pain': float (if available),
                'ob_imbalance': float (if available),
                'pattern_boost': float (if available),
                'pattern_direction': str (if available),
            }
        """
        try:
            # Prepare features (with real OC data if available)
            df_prepared = self.prepare_live_data(df, live_oc_data=live_oc_data)
            X = df_prepared[self.feature_cols]
            
            # === DIRECTION from 6-EMA trend alignment + MTF ===
            direction, trend_strength = self._determine_trend(df_prepared)
            
            # === ENTRY QUALITY from ML model ===
            probabilities = self.model.predict_proba(X, validate_features=False)[0]
            entry_quality = probabilities[1] * 100
            
            # === OPTION CHAIN CONFIDENCE BOOST/PENALTY ===
            oc_boost = 0
            if live_oc_data and live_oc_data.get('pcr') is not None:
                pcr = live_oc_data['pcr']
                max_pain = live_oc_data.get('max_pain', 0)
                spot = live_oc_data.get('spot', df['close'].iloc[-1])
                
                # PCR > 1.2 = put heavy = bullish for underlying
                # PCR < 0.8 = call heavy = bearish for underlying
                if direction == "BUY" and pcr > 1.0:
                    oc_boost += min((pcr - 1.0) * 10, 10)  # Up to +10
                elif direction == "SELL" and pcr < 1.0:
                    oc_boost += min((1.0 - pcr) * 10, 10)
                elif direction == "BUY" and pcr < 0.7:
                    oc_boost -= 10  # OC says bearish, we say buy → penalty
                elif direction == "SELL" and pcr > 1.5:
                    oc_boost -= 10  # OC says bullish, we say sell → penalty
                
                # Max pain proximity: price tends to move toward max pain
                if max_pain > 0 and spot > 0:
                    if direction == "BUY" and max_pain > spot:
                        oc_boost += 5  # Max pain above → price likely to rise
                    elif direction == "SELL" and max_pain < spot:
                        oc_boost += 5  # Max pain below → price likely to fall
            
            # === ORDER BOOK CONFIDENCE BOOST/PENALTY ===
            ob_boost = 0
            if ob_features and ob_features.get('ob_bid_ask_imbalance', 0) != 0:
                imbalance = ob_features['ob_bid_ask_imbalance']
                absorption = ob_features.get('ob_absorption_score', 0)
                
                if direction == "BUY" and imbalance > 0.2:
                    ob_boost += min(imbalance * 15, 10)  # Bid-heavy → supports BUY
                elif direction == "SELL" and imbalance < -0.2:
                    ob_boost += min(abs(imbalance) * 15, 10)
                elif direction == "BUY" and imbalance < -0.3:
                    ob_boost -= 8  # Sellers dominating but we're buying → penalty
                elif direction == "SELL" and imbalance > 0.3:
                    ob_boost -= 8
                
                # Absorption confirms direction
                if direction == "BUY" and absorption > 0.2:
                    ob_boost += 5
                elif direction == "SELL" and absorption < -0.2:
                    ob_boost += 5
            
            # === PATTERN ANALYSIS CONFIDENCE BOOST/PENALTY ===
            pattern_boost = 0
            if pattern_data and pattern_data.get('pattern_boost') is not None:
                pattern_boost = pattern_data['pattern_boost']  # ±12 from PatternService
                
                # If pattern strongly contradicts our direction, extra penalty
                pat_dir = pattern_data.get('pattern_direction', 'NEUTRAL')
                if direction == "BUY" and pat_dir == 'BEARISH' and pattern_boost < -5:
                    pattern_boost *= 1.2  # Amplify contradiction penalty
                elif direction == "SELL" and pat_dir == 'BULLISH' and pattern_boost > 5:
                    pattern_boost *= 1.2
            
            # === COMBINED CONFIDENCE ===
            # === NEWS SENTIMENT BOOST/PENALTY ===
            news_boost = 0
            try:
                from intelligence.news_agent import get_news_agent
                news_score, news_label = get_news_agent().get_mood_score()
                # news_score: -1.0 to +1.0
                if direction == "BUY" and news_score > 0.1:
                    news_boost = min(news_score * 8, 6)    # Up to +6
                elif direction == "SELL" and news_score < -0.1:
                    news_boost = min(abs(news_score) * 8, 6)
                elif direction == "BUY" and news_score < -0.3:
                    news_boost = max(news_score * 5, -5)   # Penalty up to -5
                elif direction == "SELL" and news_score > 0.3:
                    news_boost = max(-news_score * 5, -5)
            except Exception:
                news_boost = 0

            if direction == "NEUTRAL":
                confidence = entry_quality * 0.3
                action = "WAIT"
            else:
                base_confidence = (trend_strength * 0.35 + entry_quality * 0.55)
                confidence = base_confidence + oc_boost + ob_boost + pattern_boost + news_boost
                confidence = max(0, min(confidence, 100))
                
                # Only trade if both trend and timing agree
                if entry_quality >= 45 and trend_strength >= 40:
                    action = direction
                else:
                    action = "WAIT"
            
            # For backward compatibility: up/down probabilities
            if direction == "BUY":
                up_prob = confidence
                down_prob = 100 - confidence
            elif direction == "SELL":
                up_prob = 100 - confidence
                down_prob = confidence
            else:
                up_prob = 50
                down_prob = 50
            
            result = {
                'direction': direction,
                'confidence': round(confidence, 2),
                'entry_quality': round(entry_quality, 2),
                'trend_strength': round(trend_strength, 2),
                'up_probability': round(up_prob, 2),
                'down_probability': round(down_prob, 2),
                'timestamp': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                'action': action,
                # Real market data overlays
                'oc_pcr': live_oc_data.get('pcr') if live_oc_data else None,
                'oc_max_pain': live_oc_data.get('max_pain') if live_oc_data else None,
                'oc_boost': round(oc_boost, 1),
                'ob_imbalance': ob_features.get('ob_bid_ask_imbalance') if ob_features else None,
                'ob_boost': round(ob_boost, 1),
                # Pattern analysis overlays
                'pattern_boost': round(pattern_boost, 1) if pattern_boost else 0,
                'pattern_direction': pattern_data.get('pattern_direction') if pattern_data else None,
                'pattern_score': pattern_data.get('pattern_score') if pattern_data else None,
                'pattern_summary': pattern_data.get('summary') if pattern_data else None,
                # News sentiment overlay
                'news_boost': round(news_boost, 1),
            }
            
            # Log with market data context
            oc_str = f" | PCR: {live_oc_data['pcr']}" if live_oc_data and live_oc_data.get('pcr') else ""
            ob_str = f" | OB: {ob_features['ob_bid_ask_imbalance']:+.2f}" if ob_features and ob_features.get('ob_bid_ask_imbalance') else ""
            pat_str = f" | PAT: {pattern_boost:+.1f} ({pattern_data.get('pattern_direction', 'N/A')})" if pattern_data and pattern_boost else ""
            news_str = f" | NEWS: {news_boost:+.1f}" if news_boost else ""
            logger.info(
                f"Prediction: {direction} | Trend: {trend_strength:.0f}% | "
                f"Entry Quality: {entry_quality:.0f}% | Confidence: {confidence:.0f}% | "
                f"Action: {action}{oc_str}{ob_str}{pat_str}{news_str}"
            )
            
            return result
        
        except Exception as e:
            logger.error(f"Prediction error: {e}")
            raise
    
    def predict_from_current_candle(self, current_candle: Dict) -> Dict:
        """Predict from single candle dict"""
        df = pd.DataFrame([current_candle])
        df['timestamp'] = pd.to_datetime(df['timestamp'])
        df.set_index('timestamp', inplace=True)
        return self.predict_direction(df)


def main():
    """Test live prediction with recent data"""
    from ml_models.data_extractor import DataExtractor
    
    logger.info("="*70)
    logger.info("TESTING LIVE PREDICTION")
    logger.info("="*70)
    
    # Fetch recent data (last 5 days)
    extractor = DataExtractor()
    df = extractor.fetch_historical_data(days=5, interval=5)
    
    logger.info(f"Fetched {len(df)} recent candles")
    
    # Initialize predictor
    predictor = LivePredictor()
    
    # Test prediction on last 10 candles
    logger.info("\nPredicting direction for last 10 candles:")
    logger.info("="*70)
    
    for i in range(-10, 0):
        # Get candles up to this point
        df_subset = df.iloc[:i+len(df)]
        
        # Predict
        result = predictor.predict_direction(df_subset)
        
        # Show result
        timestamp = df.index[i].strftime("%Y-%m-%d %H:%M")
        actual_price = df.iloc[i]['close']
        
        print(f"{timestamp} | {result['direction']:4s} | Conf: {result['confidence']:5.1f}% | "
              f"UP: {result['up_probability']:5.1f}% | DOWN: {result['down_probability']:5.1f}% | "
              f"Action: {result['action']:4s} | Price: {actual_price:.2f}")
    
    logger.info("="*70)
    logger.info("✓ PREDICTION TEST COMPLETE")
    logger.info("="*70)


if __name__ == "__main__":
    main()
