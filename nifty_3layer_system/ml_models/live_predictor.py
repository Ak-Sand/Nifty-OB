"""
LIVE PREDICTOR: Real-Time Trend-Following Entry Quality Prediction
- Direction from EMA trend alignment (proven market edge)
- ML model judges entry TIMING quality (profitable vs unprofitable setup)
- Only emits signals when trend is clear AND entry quality is high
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
    Trend-following predictor with ML timing filter.
    
    OLD approach (failed): ML predicts direction → 50% accuracy = coin flip
    NEW approach: 
      - DIRECTION from EMA alignment (5 > 20 > 50 = BUY, opposite = SELL)
      - ML predicts entry QUALITY (is this a good time to enter?)
      - Only trade when trend is clear AND ML says timing is good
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
    
    def prepare_live_data(self, df: pd.DataFrame) -> pd.DataFrame:
        """Generate features from live candle data, return latest row"""
        df_features = self.fe.generate_all_features(df)
        return df_features.iloc[[-1]]
    
    def _determine_trend(self, df_prepared: pd.DataFrame) -> tuple:
        """
        Determine market direction from EMA alignment.
        This is the PROVEN edge — trend following works in markets.
        
        Returns:
            (direction: str, trend_strength: float)
            direction: 'BUY', 'SELL', or 'NEUTRAL'
            trend_strength: 0-100 score of how strong the trend alignment is
        """
        # Get EMA values from prepared features
        close = df_prepared['close'].iloc[-1] if 'close' in df_prepared.columns else 0
        ema5 = df_prepared['ema_5'].iloc[-1] if 'ema_5' in df_prepared.columns else close
        ema20 = df_prepared['ema_20'].iloc[-1] if 'ema_20' in df_prepared.columns else close
        ema50 = df_prepared['ema_50'].iloc[-1] if 'ema_50' in df_prepared.columns else close
        
        # Check EMA stacking
        bullish_stack = ema5 > ema20 > ema50  # Perfect uptrend
        bearish_stack = ema5 < ema20 < ema50  # Perfect downtrend
        
        # Partial alignments
        partial_bull = ema5 > ema20 and close > ema50  # Price above EMA50, short-term up
        partial_bear = ema5 < ema20 and close < ema50  # Price below EMA50, short-term down
        
        # Trend strength based on EMA spreads
        ema_spread_5_20 = abs(ema5 - ema20) / close * 10000  # In basis points
        ema_spread_20_50 = abs(ema20 - ema50) / close * 10000
        
        if bullish_stack:
            direction = "BUY"
            trend_strength = min(80 + ema_spread_5_20 * 2, 100)
        elif bearish_stack:
            direction = "SELL"
            trend_strength = min(80 + ema_spread_5_20 * 2, 100)
        elif partial_bull:
            direction = "BUY"
            trend_strength = min(50 + ema_spread_5_20 * 2, 75)
        elif partial_bear:
            direction = "SELL"
            trend_strength = min(50 + ema_spread_5_20 * 2, 75)
        else:
            direction = "NEUTRAL"
            trend_strength = 0
        
        return direction, trend_strength
    
    def predict_direction(self, df: pd.DataFrame) -> Dict:
        """
        Predict using TREND for direction + ML for entry timing quality.
        
        Returns:
            {
                'direction': 'BUY' | 'SELL' | 'NEUTRAL',
                'confidence': float (0-100) — overall signal confidence,
                'entry_quality': float (0-100) — ML's estimate of entry timing quality,
                'trend_strength': float (0-100) — EMA alignment strength,
                'up_probability': float (0-100),
                'down_probability': float (0-100),
                'action': 'BUY' | 'SELL' | 'WAIT',
                'timestamp': str
            }
        """
        try:
            # Prepare features
            df_prepared = self.prepare_live_data(df)
            X = df_prepared[self.feature_cols]
            
            # === DIRECTION from trend alignment (not ML) ===
            direction, trend_strength = self._determine_trend(df_prepared)
            
            # === ENTRY QUALITY from ML model ===
            # Model predicts: "Is this a good time to enter in the trend direction?"
            # Class 1 = good entry (would have been profitable)
            # Class 0 = bad entry (would have lost)
            probabilities = self.model.predict_proba(X, validate_features=False)[0]
            entry_quality = probabilities[1] * 100  # Probability of profitable entry
            
            # === COMBINED CONFIDENCE ===
            # confidence = blend of trend strength and entry quality
            if direction == "NEUTRAL":
                confidence = entry_quality * 0.3  # Low confidence when no trend
                action = "WAIT"
            else:
                confidence = (trend_strength * 0.4 + entry_quality * 0.6)
                
                # Only trade if both trend and timing agree
                if entry_quality >= 55 and trend_strength >= 50:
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
                'action': action
            }
            
            logger.info(
                f"Prediction: {direction} | Trend: {trend_strength:.0f}% | "
                f"Entry Quality: {entry_quality:.0f}% | Confidence: {confidence:.0f}% | "
                f"Action: {action}"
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
