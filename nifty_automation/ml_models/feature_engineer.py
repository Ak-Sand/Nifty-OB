"""
FEATURE ENGINEER: Create ML Features from OHLCV Data
- Technical indicators (RSI, MACD, Bollinger Bands, ATR)
- Price momentum and volume features
- Time-based features (hour, day of week)
- ~25-30 features optimized for XGBoost
"""

import pandas as pd
import numpy as np
from pathlib import Path
from loguru import logger
import sys
sys.path.append(str(Path(__file__).parent.parent))

from indicators.technical import TechnicalIndicators


class FeatureEngineer:
    """Generate ML features from raw OHLCV data"""
    
    def __init__(self):
        self.ti = TechnicalIndicators()
    
    def calculate_technical_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """Calculate core technical indicators"""
        # logger.info("Calculating technical indicators...")
        
        # RSI indicators
        df['rsi'] = self.ti.calculate_rsi(df['close'], period=14)
        df['rsi_5'] = self.ti.calculate_rsi(df['close'], period=5)
        df['rsi_21'] = self.ti.calculate_rsi(df['close'], period=21)
        
        # Moving averages — ALL 6 EMAs for full trend structure
        df['ema_5'] = self.ti.calculate_ema(df['close'], period=5)
        df['ema_12'] = self.ti.calculate_ema(df['close'], period=12)
        df['ema_20'] = self.ti.calculate_ema(df['close'], period=20)
        df['ema_50'] = self.ti.calculate_ema(df['close'], period=50)
        df['ema_100'] = self.ti.calculate_ema(df['close'], period=100)
        df['ema_200'] = self.ti.calculate_ema(df['close'], period=200)
        
        # VWAP (Volume Weighted Average Price) — DAILY RESET
        # Old code: cumsum across ALL data = meaningless for multi-day datasets
        # New code: reset each trading day
        if isinstance(df.index, pd.DatetimeIndex):
            df['_day'] = df.index.date
        else:
            df['_day'] = pd.to_datetime(df.index).date
        df['_cum_vp'] = df.groupby('_day', group_keys=False).apply(
            lambda x: (x['close'] * x['volume']).cumsum()
        )
        df['_cum_v'] = df.groupby('_day')['volume'].cumsum()
        df['vwap'] = df['_cum_vp'] / (df['_cum_v'] + 1e-10)
        df['dist_vwap'] = ((df['close'] - df['vwap']) / df['close']) * 100
        df.drop(columns=['_day', '_cum_vp', '_cum_v'], inplace=True)
        
        # MACD
        macd_data = self.ti.calculate_macd(df['close'])
        df['macd'] = macd_data['MACD']
        df['macd_signal'] = macd_data['Signal']
        df['macd_histogram'] = macd_data['Histogram']
        
        # Bollinger Bands (manual calculation)
        bb_period = 20
        bb_std = 2
        df['bb_middle'] = df['close'].rolling(window=bb_period).mean()
        bb_std_dev = df['close'].rolling(window=bb_period).std()
        df['bb_upper'] = df['bb_middle'] + (bb_std * bb_std_dev)
        df['bb_lower'] = df['bb_middle'] - (bb_std * bb_std_dev)
        df['bb_width'] = (df['bb_upper'] - df['bb_lower']) / (df['bb_middle'] + 1e-10)
        
        # ATR (volatility) - need to match column names
        df_temp = df.rename(columns={'high': 'High', 'low': 'Low', 'close': 'Close'})
        df['atr'] = self.ti.calculate_atr(df_temp, period=14)
        df['atr_pct'] = (df['atr'] / df['close']) * 100
        
        # logger.info("✓ Technical indicators calculated")
        return df
    
    def calculate_price_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """Price-based features"""
        # logger.info("Calculating price features...")
        
        # Price position relative to range
        df['high_low_range'] = df['high'] - df['low']
        df['close_position'] = (df['close'] - df['low']) / (df['high_low_range'] + 1e-10)
        
        # Price momentum
        df['price_change'] = df['close'].pct_change()
        df['price_change_5'] = df['close'].pct_change(periods=5)
        df['price_change_10'] = df['close'].pct_change(periods=10)
        
        # Rate of change
        df['roc_5'] = ((df['close'] - df['close'].shift(5)) / df['close'].shift(5)) * 100
        df['roc_10'] = ((df['close'] - df['close'].shift(10)) / df['close'].shift(10)) * 100
        
        # Distance from ALL 6 EMAs (percentage)
        df['dist_ema5'] = ((df['close'] - df['ema_5']) / df['close']) * 100
        df['dist_ema12'] = ((df['close'] - df['ema_12']) / df['close']) * 100
        df['dist_ema20'] = ((df['close'] - df['ema_20']) / df['close']) * 100
        df['dist_ema50'] = ((df['close'] - df['ema_50']) / df['close']) * 100
        df['dist_ema100'] = ((df['close'] - df['ema_100']) / df['close']) * 100
        df['dist_ema200'] = ((df['close'] - df['ema_200']) / df['close']) * 100
        
        # EMA alignment — full 6-EMA stacking score
        # Perfect bullish: EMA5 > EMA12 > EMA20 > EMA50 > EMA100 > EMA200
        # Score: count how many adjacent pairs are correctly ordered
        bull_pairs = (
            (df['ema_5'] > df['ema_12']).astype(int) +
            (df['ema_12'] > df['ema_20']).astype(int) +
            (df['ema_20'] > df['ema_50']).astype(int) +
            (df['ema_50'] > df['ema_100']).astype(int) +
            (df['ema_100'] > df['ema_200']).astype(int)
        )
        bear_pairs = (
            (df['ema_5'] < df['ema_12']).astype(int) +
            (df['ema_12'] < df['ema_20']).astype(int) +
            (df['ema_20'] < df['ema_50']).astype(int) +
            (df['ema_50'] < df['ema_100']).astype(int) +
            (df['ema_100'] < df['ema_200']).astype(int)
        )
        # +5 = perfect bullish stack, -5 = perfect bearish stack, 0 = mixed
        df['ema_alignment'] = bull_pairs - bear_pairs
        
        # Binary alignment: old-style for backward compat (3-EMA)
        df['ema_alignment_3'] = np.where(
            (df['ema_5'] > df['ema_20']) & (df['ema_20'] > df['ema_50']), 1,
            np.where((df['ema_5'] < df['ema_20']) & (df['ema_20'] < df['ema_50']), -1, 0)
        )

        # Macro baseline trend regime (EMA200)
        df['trend_regime'] = np.where(df['close'] >= df['ema_200'], 1, -1)
        
        # Price position relative to EMA ribbon (which EMA is price closest to)
        # Higher = price above all EMAs (strong uptrend), lower = below all
        ema_cols = ['ema_5', 'ema_12', 'ema_20', 'ema_50', 'ema_100', 'ema_200']
        above_count = sum((df['close'] > df[col]).astype(int) for col in ema_cols)
        df['price_vs_ema_ribbon'] = above_count / 6  # 0 to 1 (1 = above all 6)

        # EMA12 vs EMA100 crossover (medium-term trend change detector)
        df['ema12_above_ema100'] = (df['ema_12'] > df['ema_100']).astype(int)
        df['ema12_ema100_spread'] = ((df['ema_12'] - df['ema_100']) / df['close']) * 100
        
        # ===== NEW: Momentum persistence & candle structure features =====
        
        # Consecutive up/down candles count
        up_candle = (df['close'] > df['close'].shift(1)).astype(int)
        down_candle = (df['close'] < df['close'].shift(1)).astype(int)
        
        # Count consecutive up candles
        reset_up = up_candle.ne(up_candle.shift()).cumsum()
        df['consecutive_up'] = up_candle.groupby(reset_up).cumsum()
        # Count consecutive down candles
        reset_dn = down_candle.ne(down_candle.shift()).cumsum()
        df['consecutive_down'] = down_candle.groupby(reset_dn).cumsum()
        
        # Net consecutive direction (positive=up streak, negative=down streak)
        df['net_streak'] = df['consecutive_up'] - df['consecutive_down']
        
        # Candle body/wick ratio (body strength)
        body = (df['close'] - df['open']).abs()
        total_range = df['high'] - df['low'] + 1e-10
        df['body_ratio'] = body / total_range  # 1.0 = marubozu (strong), 0.0 = doji (indecision)
        
        # Upper/Lower wick ratios (buying/selling pressure)
        df['upper_wick_ratio'] = (df['high'] - df[['close', 'open']].max(axis=1)) / total_range
        df['lower_wick_ratio'] = (df[['close', 'open']].min(axis=1) - df['low']) / total_range
        
        # EMA slope (acceleration) — derivative of trend for ALL key EMAs
        df['ema5_slope'] = df['ema_5'].diff() / df['ema_5'].shift(1) * 1000
        df['ema12_slope'] = df['ema_12'].diff() / df['ema_12'].shift(1) * 1000
        df['ema20_slope'] = df['ema_20'].diff() / df['ema_20'].shift(1) * 1000
        df['ema50_slope'] = df['ema_50'].diff() / df['ema_50'].shift(1) * 1000
        
        # Slope acceleration (2nd derivative — is momentum accelerating or decelerating?)
        df['ema5_accel'] = df['ema5_slope'].diff()
        df['ema12_accel'] = df['ema12_slope'].diff()
        
        # logger.info("✓ Price features calculated")
        return df
    
    def calculate_volume_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """Volume-based features"""
        # logger.info("Calculating volume features...")
        
        # Volume moving averages
        df['volume_ma5'] = df['volume'].rolling(window=5).mean()
        df['volume_ma20'] = df['volume'].rolling(window=20).mean()
        
        # Volume ratio (current vs average)
        df['volume_ratio'] = df['volume'] / (df['volume_ma20'] + 1)
        
        # Volume change
        df['volume_change'] = df['volume'].pct_change()

        # Volume Z-score (volume drift)
        vol_mean = df['volume'].rolling(window=20).mean()
        vol_std = df['volume'].rolling(window=20).std()
        df['volume_zscore'] = (df['volume'] - vol_mean) / (vol_std + 1e-10)
        df['volume_zscore_ma5'] = df['volume_zscore'].rolling(window=5).mean()
        df['volume_drift'] = df['volume_zscore'] * df['price_change'].fillna(0)
        
        # Price-volume correlation
        df['pv_correlation'] = df['close'].rolling(window=20).corr(df['volume'])
        
        # logger.info("✓ Volume features calculated")
        return df
    
    def calculate_time_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """Time-based features (market hour, day of week)"""
        # logger.info("Calculating time features...")
        
        # Ensure timestamp is datetime
        if not isinstance(df.index, pd.DatetimeIndex):
            df.index = pd.to_datetime(df.index)
        
        # Hour of day (9-15 for market hours)
        df['hour'] = df.index.hour
        
        # Minute of hour (0, 5, 10, 15, ...)
        df['minute'] = df.index.minute
        
        # Day of week (0=Monday, 4=Friday)
        df['day_of_week'] = df.index.dayofweek
        
        # Market phase (0=opening, 1=mid, 2=closing)
        df['market_phase'] = np.where(df['hour'] < 11, 0,
                                       np.where(df['hour'] < 14, 1, 2))
        
        # logger.info("✓ Time features calculated")
        return df
    
    def calculate_multitimeframe_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        PROPER multi-timeframe features by resampling 5m data to 15m and 1h.
        This gives actual higher-timeframe structure, not fake EMA spans.
        """
        if not isinstance(df.index, pd.DatetimeIndex):
            df.index = pd.to_datetime(df.index)
        
        # ===== 15-MINUTE TIMEFRAME =====
        df_15m = df[['open', 'high', 'low', 'close', 'volume']].resample('15min').agg({
            'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'
        }).dropna()
        
        # 15m EMAs
        df_15m['ema5_15m'] = df_15m['close'].ewm(span=5, adjust=False).mean()
        df_15m['ema20_15m'] = df_15m['close'].ewm(span=20, adjust=False).mean()
        df_15m['ema50_15m'] = df_15m['close'].ewm(span=50, adjust=False).mean()
        df_15m['rsi_15m'] = self.ti.calculate_rsi(df_15m['close'], period=14)
        
        # 15m trend alignment
        df_15m['htf_15m_trend'] = np.where(
            (df_15m['ema5_15m'] > df_15m['ema20_15m']) & (df_15m['ema20_15m'] > df_15m['ema50_15m']), 1,
            np.where((df_15m['ema5_15m'] < df_15m['ema20_15m']) & (df_15m['ema20_15m'] < df_15m['ema50_15m']), -1, 0)
        )
        
        # 15m candle structure
        df_15m['htf_15m_body_ratio'] = (df_15m['close'] - df_15m['open']).abs() / (df_15m['high'] - df_15m['low'] + 1e-10)
        
        # Map back to 5m using forward-fill (each 5m bar gets its parent 15m value)
        htf_15m_cols = ['ema5_15m', 'ema20_15m', 'ema50_15m', 'rsi_15m', 'htf_15m_trend', 'htf_15m_body_ratio']
        for col in htf_15m_cols:
            df[col] = df_15m[col].reindex(df.index, method='ffill')
        
        # Distance from 15m EMAs
        df['dist_ema5_15m'] = ((df['close'] - df['ema5_15m']) / df['close']) * 100
        df['dist_ema20_15m'] = ((df['close'] - df['ema20_15m']) / df['close']) * 100
        
        # ===== 1-HOUR TIMEFRAME =====
        df_1h = df[['open', 'high', 'low', 'close', 'volume']].resample('1h').agg({
            'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'
        }).dropna()
        
        df_1h['ema5_1h'] = df_1h['close'].ewm(span=5, adjust=False).mean()
        df_1h['ema20_1h'] = df_1h['close'].ewm(span=20, adjust=False).mean()
        df_1h['rsi_1h'] = self.ti.calculate_rsi(df_1h['close'], period=14)
        
        # 1h trend
        df_1h['htf_1h_trend'] = np.where(
            df_1h['ema5_1h'] > df_1h['ema20_1h'], 1,
            np.where(df_1h['ema5_1h'] < df_1h['ema20_1h'], -1, 0)
        )
        
        # Map to 5m
        htf_1h_cols = ['ema5_1h', 'ema20_1h', 'rsi_1h', 'htf_1h_trend']
        for col in htf_1h_cols:
            df[col] = df_1h[col].reindex(df.index, method='ffill')
        
        df['dist_ema5_1h'] = ((df['close'] - df['ema5_1h']) / df['close']) * 100
        
        # ===== CROSS-TIMEFRAME ALIGNMENT =====
        # All 3 timeframes agreeing = strongest signal
        # 5m trend from ema_alignment_3
        if 'ema_alignment_3' not in df.columns:
            df['ema_alignment_3'] = np.where(
                (df['ema_5'] > df['ema_20']) & (df['ema_20'] > df['ema_50']), 1,
                np.where((df['ema_5'] < df['ema_20']) & (df['ema_20'] < df['ema_50']), -1, 0)
            )
        
        # MTF agreement: sum of 5m + 15m + 1h trend direction (-3 to +3)
        df['mtf_agreement'] = (
            df['ema_alignment_3'].fillna(0) + 
            df['htf_15m_trend'].fillna(0) + 
            df['htf_1h_trend'].fillna(0)
        )
        
        return df
    
    def calculate_prev_day_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Previous day's High, Low, Close features.
        These are CRITICAL for intraday scalping — price reacts to yesterday's range.
        """
        if not isinstance(df.index, pd.DatetimeIndex):
            df.index = pd.to_datetime(df.index)
        
        # Drop existing prev_day columns to avoid _x/_y suffix conflicts on re-merge
        prev_cols = [c for c in df.columns if c.startswith('prev_day_') or c == '_day_key']
        if prev_cols:
            df = df.drop(columns=prev_cols, errors='ignore')
        
        _day_s = pd.Series(df.index.date, index=df.index)
        
        # Daily aggregates
        daily = df.groupby(_day_s).agg({'high': 'max', 'low': 'min', 'close': 'last', 'open': 'first'})
        
        # Shift to get PREVIOUS day values
        prev_daily = daily.shift(1)
        prev_daily.columns = ['prev_day_high', 'prev_day_low', 'prev_day_close', 'prev_day_open']
        
        # Map back to 5m bars
        df['_day_key'] = _day_s
        df = df.merge(prev_daily, left_on='_day_key', right_index=True, how='left')
        
        # Distance from previous day levels (percentage)
        df['dist_prev_high'] = ((df['close'] - df['prev_day_high']) / df['close']) * 100
        df['dist_prev_low'] = ((df['close'] - df['prev_day_low']) / df['close']) * 100
        df['dist_prev_close'] = ((df['close'] - df['prev_day_close']) / df['close']) * 100
        
        # Previous day range (volatility context)
        df['prev_day_range'] = df['prev_day_high'] - df['prev_day_low']
        df['prev_day_range_pct'] = (df['prev_day_range'] / df['prev_day_close']) * 100
        
        # Price position relative to previous day's range
        # 0 = at prev low, 1 = at prev high, >1 = breakout above, <0 = breakdown below
        df['price_in_prev_range'] = (df['close'] - df['prev_day_low']) / (df['prev_day_range'] + 1e-10)
        
        # Is price breaking out of previous day's range?
        df['above_prev_high'] = (df['close'] > df['prev_day_high']).astype(int)
        df['below_prev_low'] = (df['close'] < df['prev_day_low']).astype(int)
        
        # Previous day candle type (bullish/bearish)
        df['prev_day_bullish'] = (df['prev_day_close'] > df['prev_day_open']).astype(int)
        
        # Clean up
        df.drop(columns=['_day_key'], inplace=True)
        
        return df
    
    def calculate_volatility_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """Volatility regime features"""
        # logger.info("Calculating volatility features...")
        
        # Rolling standard deviation
        df['volatility_5'] = df['close'].pct_change().rolling(window=5).std() * 100
        df['volatility_20'] = df['close'].pct_change().rolling(window=20).std() * 100
        
        # Volatility ratio (recent vs historical)
        df['volatility_ratio'] = df['volatility_5'] / (df['volatility_20'] + 1e-10)
        
        # Garman-Klass Volatility (intraday volatility measure)
        # More efficient than close-to-close, uses OHLC data
        df['gk_log_hl'] = np.log(df['high'] / df['low'])
        df['gk_log_co'] = np.log(df['close'] / df['open'])
        df['gk_vol'] = (0.5 * (df['gk_log_hl'] ** 2) - (2 * np.log(2) - 1) * (df['gk_log_co'] ** 2)).rolling(20).mean()
        df['gk_vol'] = np.sqrt(df['gk_vol']) * 100
        
        # Parkinson Volatility (uses high-low range)
        df['parkinson_vol'] = (np.log(df['high'] / df['low']) ** 2) / (4 * np.log(2))
        df['parkinson_vol'] = np.sqrt(df['parkinson_vol'].rolling(20).mean()) * 100
        
        # VIX-like indicator (volatility of volatility)
        df['vol_of_vol'] = df['volatility_5'].rolling(20).std()
        
        # logger.info("✓ Volatility features calculated")
        return df
    
    def calculate_microstructure_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """Market microstructure features (order flow, tick direction)"""
        # logger.info("Calculating market microstructure features...")
        
        # Tick direction (up tick = 1, down tick = -1)
        df['tick_direction'] = np.where(df['close'] > df['close'].shift(1), 1,
                                        np.where(df['close'] < df['close'].shift(1), -1, 0))
        
        # Up tick count in last 20 candles
        df['up_ticks_20'] = df['tick_direction'].rolling(20).apply(lambda x: (x == 1).sum(), raw=True)
        
        # Order flow imbalance (buy pressure vs sell pressure)
        # Buy pressure: volume on up moves, Sell pressure: volume on down moves
        df['buy_volume'] = np.where(df['tick_direction'] > 0, df['volume'], 0)
        df['sell_volume'] = np.where(df['tick_direction'] < 0, df['volume'], 0)
        
        df['buy_volume_ma'] = df['buy_volume'].rolling(20).mean()
        df['sell_volume_ma'] = df['sell_volume'].rolling(20).mean()
        
        # Order flow imbalance ratio
        df['order_flow_imbalance'] = (df['buy_volume_ma'] - df['sell_volume_ma']) / (df['buy_volume_ma'] + df['sell_volume_ma'] + 1)
        
        # Volume weighted tick direction
        df['vwtd'] = (df['volume'] * df['tick_direction']).rolling(20).mean() / (df['volume'].rolling(20).mean() + 1)
        
        # Bid-ask spread proxy (using high-low range as proxy)
        df['spread_proxy'] = ((df['high'] - df['low']) / df['close'] * 10000).rolling(5).mean()
        
        # logger.info("✓ Market microstructure features calculated")
        return df
    
    def calculate_support_resistance_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """Support/Resistance level features"""
        # logger.info("Calculating support/resistance features...")
        
        # Calculate support and resistance from last 20 candles
        window = 20
        df['resistance_20'] = df['high'].rolling(window).max()
        df['support_20'] = df['low'].rolling(window).min()
        df['midpoint_20'] = (df['resistance_20'] + df['support_20']) / 2
        
        # Distance to support/resistance (percentage)
        df['dist_to_resistance'] = ((df['resistance_20'] - df['close']) / df['close']) * 100
        df['dist_to_support'] = ((df['close'] - df['support_20']) / df['close']) * 100
        
        # How many times has price touched support/resistance in last 20 candles
        df['resistance_touches'] = ((df['high'] >= df['resistance_20'] * 0.99).rolling(20).sum())
        df['support_touches'] = ((df['low'] <= df['support_20'] * 1.01).rolling(20).sum())
        
        # Price position within support-resistance range (0-1)
        df['price_position_in_range'] = (df['close'] - df['support_20']) / (df['resistance_20'] - df['support_20'] + 1e-10)
        
        # Is price near support or resistance? (within 0.5%)
        df['near_resistance'] = (df['resistance_20'] - df['close']) / df['close'] < 0.005
        df['near_support'] = (df['close'] - df['support_20']) / df['close'] < 0.005
        
        # CPR (Central Pivot Range) + FULL PIVOT LEVELS S1-S3, R1-R3
        # Uses PREVIOUS DAY'S high, low, close (not current candle!)
        if isinstance(df.index, pd.DatetimeIndex):
            _day = df.index.date
        else:
            _day = pd.to_datetime(df.index).date
        _day_s = pd.Series(_day, index=df.index)
        
        # Get previous day's HLC
        prev_day_data = df.groupby(_day_s).agg({'high': 'max', 'low': 'min', 'close': 'last'})
        prev_day_data = prev_day_data.shift(1)  # Shift to get PREVIOUS day
        prev_day_data.columns = ['prev_high', 'prev_low', 'prev_close']
        
        df['_day_key'] = _day_s
        df = df.merge(prev_day_data, left_on='_day_key', right_index=True, how='left')
        
        # ===== PIVOT POINT (Standard Pivot) =====
        df['pivot'] = (df['prev_high'] + df['prev_low'] + df['prev_close']) / 3
        
        # ===== CPR (Central Pivot Range) =====
        df['cpr_tc'] = (df['prev_high'] + df['prev_low']) / 2 * 2 - df['pivot']  # TC = (H+L)/2 adjusted
        # Simplified: TC = 2*Pivot - BC where BC = (H+L)/2
        bc = (df['prev_high'] + df['prev_low']) / 2
        df['cpr_tc'] = 2 * df['pivot'] - bc
        df['cpr_bc'] = bc
        df['cpr_width'] = (df['cpr_tc'] - df['cpr_bc']).abs()
        
        # ===== SUPPORT LEVELS S1, S2, S3 =====
        df['s1'] = 2 * df['pivot'] - df['prev_high']
        df['s2'] = df['pivot'] - (df['prev_high'] - df['prev_low'])
        df['s3'] = df['prev_low'] - 2 * (df['prev_high'] - df['pivot'])
        
        # ===== RESISTANCE LEVELS R1, R2, R3 =====
        df['r1'] = 2 * df['pivot'] - df['prev_low']
        df['r2'] = df['pivot'] + (df['prev_high'] - df['prev_low'])
        df['r3'] = df['prev_high'] + 2 * (df['pivot'] - df['prev_low'])
        
        # Clean up temp columns
        df.drop(columns=['_day_key', 'prev_high', 'prev_low', 'prev_close'], inplace=True)
        
        # ===== DISTANCE FROM ALL PIVOT LEVELS =====
        df['dist_to_pivot'] = ((df['close'] - df['pivot']) / df['close']) * 100
        df['dist_to_s1'] = ((df['close'] - df['s1']) / df['close']) * 100
        df['dist_to_s2'] = ((df['close'] - df['s2']) / df['close']) * 100
        df['dist_to_s3'] = ((df['close'] - df['s3']) / df['close']) * 100
        df['dist_to_r1'] = ((df['r1'] - df['close']) / df['close']) * 100
        df['dist_to_r2'] = ((df['r2'] - df['close']) / df['close']) * 100
        df['dist_to_r3'] = ((df['r3'] - df['close']) / df['close']) * 100
        
        # Distance from CPR levels
        df['dist_to_cpr_tc'] = ((df['cpr_tc'] - df['close']) / df['close']) * 100
        df['dist_to_cpr_bc'] = ((df['close'] - df['cpr_bc']) / df['close']) * 100
        df['cpr_midpoint'] = (df['cpr_tc'] + df['cpr_bc']) / 2
        df['dist_to_cpr_pivot'] = ((df['cpr_midpoint'] - df['close']) / df['close']) * 100
        
        # Is price above, below, or inside CPR?
        df['above_cpr'] = (df['close'] > df['cpr_tc']).astype(int)
        df['below_cpr'] = (df['close'] < df['cpr_bc']).astype(int)
        df['inside_cpr'] = ((df['close'] >= df['cpr_bc']) & (df['close'] <= df['cpr_tc'])).astype(int)
        
        # Proximity to CPR (0-1, where 1 is exactly at CPR)
        df['cpr_proximity'] = 1 - (np.abs(df['close'] - df['cpr_midpoint']) / (df['cpr_width'] / 2 + 1e-10))
        df['cpr_proximity'] = np.clip(df['cpr_proximity'], 0, 1)
        
        # ===== NEAREST PIVOT LEVEL DETECTION =====
        # Which S/R level is price closest to? (helps ML understand zone context)
        pivot_levels = {
            's3': df['s3'], 's2': df['s2'], 's1': df['s1'],
            'pivot': df['pivot'],
            'r1': df['r1'], 'r2': df['r2'], 'r3': df['r3']
        }
        all_dists = pd.DataFrame({
            name: (df['close'] - level).abs() for name, level in pivot_levels.items()
        })
        # Encode nearest level as number: S3=-3, S2=-2, S1=-1, Pivot=0, R1=1, R2=2, R3=3
        level_encoding = {'s3': -3, 's2': -2, 's1': -1, 'pivot': 0, 'r1': 1, 'r2': 2, 'r3': 3}
        # Handle rows where all pivot values are NaN (first day — no previous day data)
        has_pivots = all_dists.notna().any(axis=1)
        nearest_level_name = pd.Series(index=df.index, dtype='object')
        nearest_level_name.loc[has_pivots] = all_dists.loc[has_pivots].idxmin(axis=1)
        df['nearest_pivot_level'] = nearest_level_name.map(level_encoding).astype(float)
        df['dist_to_nearest_pivot'] = all_dists.min(axis=1) / df['close'] * 100
        
        # logger.info("✓ Support/resistance features calculated")
        return df
    
    def calculate_gap_open_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """Gap and open price features"""
        # logger.info("Calculating gap and open price features...")
        
        # Gap from previous close (open of current - close of previous)
        df['gap'] = ((df['open'] - df['close'].shift(1)) / df['close'].shift(1)) * 100
        
        # Filled gap or not (current close vs gap level)
        df['gap_filled'] = np.where(
            ((df['open'] > df['close'].shift(1)) & (df['close'] < df['close'].shift(1))) |
            ((df['open'] < df['close'].shift(1)) & (df['close'] > df['close'].shift(1))),
            1, 0
        )
        
        # Current candle: distance from open
        df['price_from_open'] = ((df['close'] - df['open']) / df['open']) * 100
        
        # Is close above or below open? (bullish or bearish candle)
        df['bullish_candle'] = np.where(df['close'] > df['open'], 1, -1)
        
        # Open price relative to range
        df['open_price_position'] = (df['open'] - df['low']) / (df['high'] - df['low'] + 1e-10)
        
        # Running distance from day's open (need to track day boundaries)
        df['time_index'] = range(len(df))
        if not isinstance(df.index, pd.DatetimeIndex):
            df.index = pd.to_datetime(df.index)
        
        df['day'] = df.index.date
        # Find first open of each day
        day_opens = df.groupby('day')['open'].first()
        df['day_open'] = df['day'].map(day_opens)
        df['dist_from_day_open'] = ((df['close'] - df['day_open']) / df['day_open']) * 100
        
        # logger.info("✓ Gap and open features calculated")
        return df
    
    def calculate_options_features(self, df: pd.DataFrame, live_oc_data: dict = None) -> pd.DataFrame:
        """
        Option chain features.
        
        During LIVE trading: pass live_oc_data dict with real PCR, max_pain, OI data.
        During TRAINING: uses volatility-derived proxies (best we can do without historical OC).
        
        live_oc_data format:
        {
            'pcr': float,           # Put-Call ratio
            'max_pain': float,      # Max pain strike
            'total_ce_oi': int,     # Total call OI
            'total_pe_oi': int,     # Total put OI
            'atm_ce_oi': int,       # ATM call OI
            'atm_pe_oi': int,       # ATM put OI
            'atm_iv': float,        # ATM implied volatility
            'oi_buildup_ce': int,   # Call OI change
            'oi_buildup_pe': int,   # Put OI change
        }
        """
        # Make sure volatility features exist
        if 'volatility_20' not in df.columns:
            df['volatility_20'] = df['close'].pct_change().rolling(window=20).std() * 100
        
        if live_oc_data and live_oc_data.get('pcr') is not None:
            # ===== REAL OPTION CHAIN DATA (live only) =====
            df['pcr'] = live_oc_data['pcr']
            df['max_pain'] = live_oc_data.get('max_pain', df['close'].iloc[-1])
            df['dist_to_max_pain'] = ((df['close'] - df['max_pain']) / df['close']) * 100
            
            total_ce = live_oc_data.get('total_ce_oi', 1)
            total_pe = live_oc_data.get('total_pe_oi', 1)
            df['oi_imbalance'] = (total_pe - total_ce) / (total_pe + total_ce + 1)
            
            atm_ce = live_oc_data.get('atm_ce_oi', 1)
            atm_pe = live_oc_data.get('atm_pe_oi', 1)
            df['atm_pcr'] = atm_pe / (atm_ce + 1)
            
            df['atm_iv'] = live_oc_data.get('atm_iv', df['volatility_20'].iloc[-1] if len(df) > 0 else 15)
            
            # OI buildup direction (call writing = bearish, put writing = bullish)
            ce_change = live_oc_data.get('oi_buildup_ce', 0)
            pe_change = live_oc_data.get('oi_buildup_pe', 0)
            df['oi_buildup_signal'] = np.where(
                pe_change > ce_change, 1,    # More put writing = bullish
                np.where(ce_change > pe_change, -1, 0)  # More call writing = bearish
            )
        else:
            # ===== TRAINING MODE: volatility-derived proxies =====
            # These are approximations for training when we don't have historical OC data
            # PCR proxy: high vol regime + downward momentum → higher PCR
            momentum_10 = ((df['close'] - df['close'].shift(10)) / df['close'].shift(10)) * 100
            df['pcr'] = 1.0 + (df['volatility_20'].fillna(0) / 200) - (momentum_10.fillna(0) / 200)
            df['pcr'] = df['pcr'].clip(0.3, 3.0)
            
            # Max pain proxy: use pivot point as approximation
            if 'pivot' in df.columns:
                df['max_pain'] = df['pivot']
            else:
                df['max_pain'] = df['close'].rolling(75).mean()  # ~1 day avg as proxy
            df['dist_to_max_pain'] = ((df['close'] - df['max_pain']) / df['close']) * 100
            
            df['oi_imbalance'] = (df['pcr'] - 1) / (df['pcr'] + 1)  # Derived from PCR proxy
            df['atm_pcr'] = df['pcr']  # Same as overall in proxy mode
            df['atm_iv'] = df['volatility_20'].fillna(15)
            
            # OI buildup signal from volume + price action
            vol_spike = df['volume'] > df['volume'].rolling(20).mean() * 1.5
            price_up = df['close'] > df['close'].shift(1)
            df['oi_buildup_signal'] = np.where(
                vol_spike & price_up, 1,     # High vol + up = likely put writing (bullish)
                np.where(vol_spike & ~price_up, -1, 0)  # High vol + down = call writing (bearish)
            )
        
        # Institutional activity proxy (volume spikes with price moves)
        df['inst_activity'] = ((df['volume'].rolling(5).std() / (df['volume_ma20'].fillna(df['volume'].mean()) + 1)) * 100).fillna(0)
        
        # logger.info("✓ Options-derived features calculated")
        return df
    
    def generate_all_features(self, df: pd.DataFrame, live_oc_data: dict = None) -> pd.DataFrame:
        """
        Generate complete feature set.
        
        Args:
            df: OHLCV DataFrame
            live_oc_data: Real option chain data dict (live trading only, None for training)
        """
        # logger.info("="*70)
        # logger.info("GENERATING FEATURES (15MIN HORIZON + OPTIONS DATA)")
        # logger.info("="*70)
        
        # Make copy to avoid modifying original
        df = df.copy()
        
        # Calculate all feature groups
        df = self.calculate_technical_indicators(df)
        df = self.calculate_price_features(df)
        df = self.calculate_volume_features(df)
        df = self.calculate_time_features(df)
        df = self.calculate_multitimeframe_features(df)      # 15m + 1h resampled
        df = self.calculate_prev_day_features(df)             # Previous day H/L/C
        df = self.calculate_volatility_features(df)
        df = self.calculate_microstructure_features(df)
        df = self.calculate_support_resistance_features(df)   # CPR + S1-S3, R1-R3
        df = self.calculate_gap_open_features(df)
        df = self.calculate_options_features(df, live_oc_data)  # Real OC when live
        
        # Drop NaN values from indicator calculations
        initial_rows = len(df)
        df = df.dropna()
        dropped_rows = initial_rows - len(df)
        
        # logger.info(f"✓ Dropped {dropped_rows} rows with NaN values")
        # logger.info(f"✓ Final dataset: {len(df)} rows")
        # logger.info("="*70)
        
        return df
    
    def get_feature_columns(self) -> list:
        """Return list of feature column names (excluding target)"""
        return [
            # Technical indicators (RSI multi-period)
            'rsi', 'rsi_5', 'rsi_21',
            'macd', 'macd_signal', 'macd_histogram',
            'bb_width', 'atr_pct',
            
            # Price features — ALL 6 EMAs (5,12,20,50,100,200)
            'close_position', 'price_change', 'price_change_5', 'price_change_10',
            'roc_5', 'roc_10',
            'dist_ema5', 'dist_ema12', 'dist_ema20', 'dist_ema50',
            'dist_ema100', 'dist_ema200',
            'dist_vwap',
            'ema_alignment',       # 6-EMA stack score (-5 to +5)
            'ema_alignment_3',     # Classic 3-EMA binary
            'trend_regime',        # Price vs EMA200
            'price_vs_ema_ribbon', # How many EMAs price is above (0-1)
            'ema12_above_ema100',  # Medium-term trend crossover
            'ema12_ema100_spread', # Medium-term trend spread
            
            # Momentum persistence & candle structure
            'consecutive_up', 'consecutive_down', 'net_streak',
            'body_ratio', 'upper_wick_ratio', 'lower_wick_ratio',
            'ema5_slope', 'ema12_slope', 'ema20_slope', 'ema50_slope',
            'ema5_accel', 'ema12_accel',
            
            # Multi-timeframe (PROPER 15m + 1h resampling)
            'rsi_15m', 'htf_15m_trend', 'htf_15m_body_ratio',
            'dist_ema5_15m', 'dist_ema20_15m',
            'rsi_1h', 'htf_1h_trend', 'dist_ema5_1h',
            'mtf_agreement',  # 5m + 15m + 1h alignment (-3 to +3)
            
            # Previous day levels
            'dist_prev_high', 'dist_prev_low', 'dist_prev_close',
            'prev_day_range_pct', 'price_in_prev_range',
            'above_prev_high', 'below_prev_low', 'prev_day_bullish',
            
            # Volume features
            'volume_ratio', 'volume_change', 'pv_correlation',
            'volume_zscore', 'volume_zscore_ma5', 'volume_drift',
            
            # Time features
            'hour', 'minute', 'day_of_week', 'market_phase',
            
            # Volatility features
            'volatility_5', 'volatility_20', 'volatility_ratio',
            'gk_vol', 'parkinson_vol', 'vol_of_vol',
            
            # Market Microstructure (order flow)
            'up_ticks_20', 'order_flow_imbalance', 'vwtd', 'spread_proxy',
            
            # Support/Resistance + FULL CPR + S1-S3, R1-R3
            'dist_to_resistance', 'dist_to_support', 'resistance_touches', 
            'support_touches', 'price_position_in_range', 'near_resistance', 'near_support',
            'cpr_width', 'dist_to_cpr_tc', 'dist_to_cpr_bc', 'dist_to_cpr_pivot',
            'above_cpr', 'below_cpr', 'inside_cpr', 'cpr_proximity',
            'dist_to_pivot', 'dist_to_s1', 'dist_to_s2', 'dist_to_s3',
            'dist_to_r1', 'dist_to_r2', 'dist_to_r3',
            'nearest_pivot_level', 'dist_to_nearest_pivot',
            
            # Gap & Open features
            'gap', 'gap_filled', 'price_from_open', 'bullish_candle',
            'open_price_position', 'dist_from_day_open',
            
            # Option chain features (real when live, proxy when training)
            'pcr', 'dist_to_max_pain', 'oi_imbalance', 'atm_pcr',
            'atm_iv', 'oi_buildup_signal', 'inst_activity'
        ]


def main():
    """Test feature generation"""
    from ml_models.data_extractor import DataExtractor
    
    logger.info("Testing feature generation...")
    
    # Load training data
    data_path = Path(__file__).parent.parent / "models" / "training_data.csv"
    
    if not data_path.exists():
        logger.info("Training data not found. Running extraction first...")
        extractor = DataExtractor()
        extractor.extract_and_save(days=90)
    
    # Load data
    df = pd.read_csv(data_path, index_col=0, parse_dates=True)
    logger.info(f"Loaded {len(df)} rows from {data_path}")
    
    # Generate features
    fe = FeatureEngineer()
    df_features = fe.generate_all_features(df)
    
    # Show feature summary
    feature_cols = fe.get_feature_columns()
    logger.info(f"\n✓ Generated {len(feature_cols)} features:")
    for feat in feature_cols:
        print(f"  - {feat}")
    
    # Save featured data
    output_path = Path(__file__).parent.parent / "models" / "featured_data.csv"
    df_features.to_csv(output_path)
    logger.info(f"\n✓ Saved featured data: {output_path}")
    
    # Show sample
    print(f"\nSample features (first 3 rows):")
    print(df_features[feature_cols[:5]].head(3))


if __name__ == "__main__":
    main()
