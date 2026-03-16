"""
DATA EXTRACTOR: Fetch Historical Data from Dhan API
- Pulls 90 days of 5m candles
- Creates training labels (UP/DOWN for next 30min)
- Saves to CSV for model training
"""

import sys
from pathlib import Path
sys.path.append(str(Path(__file__).parent.parent))

import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from integrations.dhan_client import DhanAPIClient, DhanConfig
from loguru import logger


class DataExtractor:
    """Extract and prepare historical data for ML training"""
    
    def __init__(self):
        self.client = DhanAPIClient()
        self.nifty_security_id = "13"  # NIFTY 50 index (correct Dhan API ID)
        self.exchange_segment = "IDX_I"
        self.instrument = "OPTIDX"
    
    def fetch_historical_data(self, days: int = 90, interval: int = 5) -> pd.DataFrame:
        """
        Fetch historical candles from Dhan API
        
        Args:
            days: Number of days to fetch (max 90)
            interval: Candle interval in minutes (1, 5, 15, 25, 60)
        
        Returns:
            DataFrame with OHLCV data
        """
        logger.info(f"Fetching {days} days of {interval}m candles...")
        
        try:
            df = self.client.get_historical_candles(
                security_id=self.nifty_security_id,
                exchange_segment=self.exchange_segment,
                instrument=self.instrument,
                interval=interval,
                days=days
            )
            
            logger.info(f"✓ Fetched {len(df)} candles from {df.index[0]} to {df.index[-1]}")
            return df
        
        except Exception as e:
            logger.error(f"Failed to fetch data: {e}")
            raise
    
    def create_labels(self, df: pd.DataFrame, horizon_minutes: int = 30, rr_ratio: float = 1.5) -> pd.DataFrame:
        """
        Create labels for TREND-FOLLOWING ENTRY QUALITY.
        
        OLD approach (failed): Predict direction (BUY/SELL) → 50% accuracy = coin flip.
        NEW approach: Predict whether a trend-following entry RIGHT NOW would be profitable.
        
        For each candle:
        1. Determine short-term trend from EMA5 vs EMA20 (objective, no ML needed)
        2. Simulate entry in trend direction at current close
        3. Set target = close ± ATR*rr_ratio (in trend direction)
        4. Set stoploss = close ∓ ATR (against trend)
        5. Check if target hit BEFORE stoploss within horizon
        6. Label = 1 (good entry → profitable), -1 (bad entry → would have lost)
        
        The ML model becomes an ENTRY TIMING predictor, not a direction predictor.
        Direction comes from trend alignment (proven edge in markets).
        
        Args:
            df: DataFrame with OHLCV data
            horizon_minutes: How far ahead to look for target/SL hit (default 30min)
            rr_ratio: Reward:Risk ratio for target (default 1.5 → target = 1.5x risk)
        
        Returns:
            DataFrame with 'target' column: 1 = good entry, -1 = bad entry
        """
        logger.info(f"Creating TREND-FOLLOWING ENTRY QUALITY labels (RR {rr_ratio}, {horizon_minutes}min horizon)...")
        
        candles_ahead = horizon_minutes // 5  # 6 candles for 30min on 5m chart
        
        # Compute short-term trend direction
        ema5 = df['close'].ewm(span=5, adjust=False).mean()
        ema20 = df['close'].ewm(span=20, adjust=False).mean()
        trend = np.where(ema5 > ema20, 1, -1)  # 1=uptrend, -1=downtrend
        
        # Compute ATR for risk sizing
        tr = np.maximum(
            df['high'] - df['low'],
            np.maximum(
                np.abs(df['high'] - df['close'].shift(1)),
                np.abs(df['low'] - df['close'].shift(1))
            )
        )
        atr = tr.rolling(14).mean()
        
        # Pre-extract arrays for speed (avoid iloc in loop)
        closes = df['close'].values
        highs = df['high'].values
        lows = df['low'].values
        atrs = atr.values
        n = len(df)
        
        labels = np.full(n, np.nan)
        
        for i in range(n - candles_ahead):
            a = atrs[i]
            if np.isnan(a) or a <= 0:
                continue
            
            entry = closes[i]
            t = trend[i]
            target_dist = a * rr_ratio
            sl_dist = a
            
            # Future candle data (i+1 to i+candles_ahead inclusive)
            future_highs = highs[i+1 : i+1+candles_ahead]
            future_lows = lows[i+1 : i+1+candles_ahead]
            
            if t == 1:  # Uptrend → BUY entry
                target_price = entry + target_dist
                sl_price = entry - sl_dist
                
                hit_target_mask = future_highs >= target_price
                hit_sl_mask = future_lows <= sl_price
                
                hit_target = hit_target_mask.any()
                hit_sl = hit_sl_mask.any()
                
                if hit_target and not hit_sl:
                    labels[i] = 1  # Target hit, SL safe → good entry
                elif not hit_target and not hit_sl:
                    labels[i] = -1  # Neither hit → trade expired, bad timing
                elif hit_target and hit_sl:
                    # Both hit — which came first?
                    target_idx = np.argmax(hit_target_mask)
                    sl_idx = np.argmax(hit_sl_mask)
                    labels[i] = 1 if target_idx <= sl_idx else -1
                else:
                    labels[i] = -1  # SL hit only → bad entry
                    
            else:  # Downtrend → SELL entry
                target_price = entry - target_dist
                sl_price = entry + sl_dist
                
                hit_target_mask = future_lows <= target_price
                hit_sl_mask = future_highs >= sl_price
                
                hit_target = hit_target_mask.any()
                hit_sl = hit_sl_mask.any()
                
                if hit_target and not hit_sl:
                    labels[i] = 1
                elif not hit_target and not hit_sl:
                    labels[i] = -1
                elif hit_target and hit_sl:
                    target_idx = np.argmax(hit_target_mask)
                    sl_idx = np.argmax(hit_sl_mask)
                    labels[i] = 1 if target_idx <= sl_idx else -1
                else:
                    labels[i] = -1
        
        df['target'] = labels
        df['trend_direction'] = trend
        df['profit_potential'] = atr * rr_ratio  # Potential profit in points
        
        # Drop NaN labels (warmup period + tail)
        df_labeled = df.dropna(subset=['target']).copy()
        df_labeled['target'] = df_labeled['target'].astype(int)
        
        # Statistics
        good = (df_labeled['target'] == 1).sum()
        bad = (df_labeled['target'] == -1).sum()
        total = len(df_labeled)
        
        logger.info(f"✓ Labels created: {total} samples")
        logger.info(f"  GOOD ENTRIES (profitable):  {good} ({good/total*100:.1f}%)")
        logger.info(f"  BAD ENTRIES (would lose):   {bad} ({bad/total*100:.1f}%)")
        logger.info(f"  Trend-following RR ratio: 1:{rr_ratio}")
        logger.info(f"  ATR-based target: {rr_ratio}x ATR | SL: 1x ATR")
        
        return df_labeled
    
    def save_training_data(self, df: pd.DataFrame, filename: str = "training_data.csv"):
        """Save processed data to CSV"""
        output_path = Path(__file__).parent.parent / "models" / filename
        df.to_csv(output_path)
        logger.info(f"✓ Saved training data: {output_path}")
        return output_path
    
    def extract_and_save(self, days: int = 90) -> Path:
        """
        Complete extraction pipeline: fetch → label → save
        
        Returns:
            Path to saved CSV file
        """
        logger.info("="*70)
        logger.info("STARTING DATA EXTRACTION (15MIN HORIZON)")
        logger.info("="*70)
        
        # Step 1: Fetch data
        df = self.fetch_historical_data(days=days, interval=5)
        
        # Step 2: Create trend-following entry quality labels (30min horizon, 1.5 RR)
        df_labeled = self.create_labels(df, horizon_minutes=30, rr_ratio=1.5)
        
        # Step 3: Save to CSV
        output_path = self.save_training_data(df_labeled)
        
        logger.info("="*70)
        logger.info(f"✓ EXTRACTION COMPLETE: {len(df_labeled)} samples ready")
        logger.info("="*70)
        
        return output_path


def main():
    """Run data extraction"""
    extractor = DataExtractor()
    
    try:
        # Extract 90 days of data
        csv_path = extractor.extract_and_save(days=90)
        print(f"\n✓ SUCCESS: Training data saved to {csv_path}")
        
        # Show sample
        df = pd.read_csv(csv_path, index_col=0)
        print(f"\nSample data (first 5 rows):")
        print(df[['open', 'high', 'low', 'close', 'volume', 'target', 'pct_change']].head())
        
    except Exception as e:
        logger.error(f"Extraction failed: {e}")
        raise


if __name__ == "__main__":
    main()
