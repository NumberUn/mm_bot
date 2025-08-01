import numpy as np
import pandas as pd
from typing import List, Dict
import configparser
import sys
from core.enums import PredictionResult, MarketRegime, PredictionEvaluation, Candle
import datetime
import inspect
import math

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']

class PredictionModule:
    indicators_params = {
        'sma_short': 20, 
        'sma_medium': 60, 
        'sma_long': 120, 
        'ema_short': 20, 
        'ema_medium': 60, 
        'ema_long': 120, 
        'macd_short': 20, 
        'macd_medium': 60, 
        'macd_long': 120, 
        'macd_signal': 9,  # MACD signal line period
        'rsi_short': 10, 
        'rsi_medium': 14,
        'rsi_long': 20,
        'roc_short': 10,
        'roc_long': 20,
        'bb_short': 20, 
        'bb_long': 40, 
        'atr_short': 30,
        'atr_long': 50,
        'vol_short': 20,
        'vol_medium': 60,
        'vol_long': 120,
        'volume_short': 20, 
        'volume_long': 40,  # Added missing parameter
        'momentum_short': 10, 
        'support_short': 20, 
        'resistance_short': 20, 
        'support_long': 40, 
        'resistance_long': 40,
        'support_resistance_lookback': 50
        }
    
    def __init__(self, candles: list[Candle], tests: bool = False):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.candles_df = self.get_start_candles_dataframe(candles)
        self.last_prediction = None
        self.prediction_history = []
        self.evaluation_history = []  # Store evaluation results
        self.volatility_thresholds = None  # Will be calculated from real data
        self.tests = tests
        self.lookback_size = max(self.indicators_params.values())
        # Single timeframe configuration - 3min candles only
        self.timeframe_minutes = 3  # 3-minute candles
        self.timeframe_lookback = 1440  # 1 day worth of 3-min candles
        self.last_regime = None
        # Default indicator weights (can be optimized)
        self.indicator_weights = {
            'multi_timeframe': 0.30,
            'momentum': 0.25,
            'moving_averages': 0.20,
            'macd': 0.15,
            'rsi': 0.10
        }
        
        # Multi-timeframe sub-weights
        self.timeframe_weights = {
            'short_term': 0.5,
            'medium_term': 0.3,
            'long_term': 0.2
        }
        
        # Moving average sub-weights
        self.ma_weights = {
            'short': 0.3,
            'medium': 0.3,
            'long': 0.4
        }

        # Volatility score weights
        self.volatility_score_weights = {
            'atr': 0.5,
            'price_volatility': 0.5
        }

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2025-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    def get_start_candles_dataframe(self, candles: list[Candle]) -> pd.DataFrame:
        """Get candles and convert to pandas DataFrame with technical indicators"""
        data = []
        for candle in candles:
            data.append({
                'timestamp': candle.timestamp,
                'open': float(candle.open),
                'high': float(candle.high),
                'low': float(candle.low),
                'close': float(candle.close),
                'volume': float(candle.volume) if hasattr(candle, 'volume') else 0,
                'volume_coin': float(candle.volume_coin) if hasattr(candle, 'volume_coin') else 0,
                'volume_usd': float(candle.volume_usd) if hasattr(candle, 'volume_usd') else 0
            })
        
        df = pd.DataFrame(data)
        
        # Handle timestamp conversion - check if it's already a datetime or needs conversion
        if isinstance(df['timestamp'].iloc[0], (pd.Timestamp, datetime.datetime)):
            # Already datetime objects, just convert to pandas datetime
            df['timestamp'] = pd.to_datetime(df['timestamp'])
        else:
            # Assume numeric timestamp in milliseconds
            df['timestamp'] = pd.to_datetime(pd.to_numeric(df['timestamp']), unit='ms')
        
        df.set_index('timestamp', inplace=True)
        
        # Sort by timestamp to ensure oldest-first order (newest at the end)
        df = df.sort_index()
        
        # Add technical indicators
        self._add_technical_indicators(df)
        
        # # Debug: self.Print last 10 rows after creating DataFrame
        # self.print(f"\n=== DataFrame created (total: {len(df)}) ===")
        # self.print("Last 10 rows after creating DataFrame (oldest first):")
        # self.print(df.tail(3).to_string())
        # self.print("=" * 80)
        
        return df
    
    def _add_technical_indicators(self, df: pd.DataFrame):
        """Add various technical indicators to the DataFrame"""
        # Moving averages
        df['sma_short'] = df['close'].rolling(window=self.indicators_params['sma_short']).mean()   # Short-term
        df['sma_medium'] = df['close'].rolling(window=self.indicators_params['sma_medium']).mean()   # Medium-term
        df['sma_long'] = df['close'].rolling(window=self.indicators_params['sma_long']).mean() # Long-term
        df['ema_short'] = df['close'].ewm(span=self.indicators_params['ema_short']).mean()         # Short-term
        df['ema_medium'] = df['close'].ewm(span=self.indicators_params['ema_medium']).mean()         # Medium-term
        df['ema_long'] = df['close'].ewm(span=self.indicators_params['ema_long']).mean()       # Long-term
        
        # MACD (using short/long EMAs)
        df['macd'] = df['ema_short'] - df['ema_medium']
        df['macd_signal'] = df['macd'].ewm(span=self.indicators_params['macd_signal']).mean()
        df['macd_histogram'] = df['macd'] - df['macd_signal']
        
        # RSI (try both 10 and 20) - with better error handling
        delta = df['close'].diff()
        gain_short = (delta.where(delta > 0, 0)).rolling(window=self.indicators_params['rsi_short']).mean()
        loss_short = (-delta.where(delta < 0, 0)).rolling(window=self.indicators_params['rsi_short']).mean()
        rs_short = gain_short / loss_short.replace(0, np.nan)  # Avoid division by zero
        df['rsi_short'] = 100 - (100 / (1 + rs_short))
        
        gain_medium = (delta.where(delta > 0, 0)).rolling(window=self.indicators_params['rsi_medium']).mean()
        loss_medium = (-delta.where(delta < 0, 0)).rolling(window=self.indicators_params['rsi_medium']).mean()
        rs_medium = gain_medium / loss_medium.replace(0, np.nan)  # Avoid division by zero
        df['rsi_medium'] = 100 - (100 / (1 + rs_medium))
        
        gain_long = (delta.where(delta > 0, 0)).rolling(window=self.indicators_params['rsi_long']).mean()
        loss_long = (-delta.where(delta < 0, 0)).rolling(window=self.indicators_params['rsi_long']).mean()
        rs_long = gain_long / loss_long.replace(0, np.nan)  # Avoid division by zero
        df['rsi_long'] = 100 - (100 / (1 + rs_long))
        
        # Bollinger Bands (20 and 40)
        df['bb_middle_short'] = df['close'].rolling(window=self.indicators_params['bb_short']).mean()
        bb_std_short = df['close'].rolling(window=self.indicators_params['bb_short']).std()
        df['bb_upper_short'] = df['bb_middle_short'] + (bb_std_short * 2)
        df['bb_lower_short'] = df['bb_middle_short'] - (bb_std_short * 2)
        df['bb_width_short'] = (df['bb_upper_short'] - df['bb_lower_short']) / df['bb_middle_short']
        
        df['bb_middle_long'] = df['close'].rolling(window=self.indicators_params['bb_long']).mean()
        bb_std_long = df['close'].rolling(window=self.indicators_params['bb_long']).std()
        df['bb_upper_long'] = df['bb_middle_long'] + (bb_std_long * 2)
        df['bb_lower_long'] = df['bb_middle_long'] - (bb_std_long * 2)
        df['bb_width_long'] = (df['bb_upper_long'] - df['bb_lower_long']) / df['bb_middle_long']
        
        # ATR (window 30) - Fixed for oldest-first data
        high_low = df['high'] - df['low']
        # For oldest-first data, previous close is at index -1
        high_close = np.abs(df['high'] - df['close'].shift(1))  # Use shift(1) for oldest-first
        low_close = np.abs(df['low'] - df['close'].shift(1))    # Use shift(1) for oldest-first
        true_range = np.maximum(high_low, np.maximum(high_close, low_close))
        df['atr_short'] = true_range.rolling(window=self.indicators_params['atr_short']).mean()
        df['atr_long'] = true_range.rolling(window=self.indicators_params['atr_long']).mean()
        df['atr'] = df['atr_long']  # For compatibility
        
        # Volume indicators (use 20 for short-term context)
        df['volume_sma_short'] = df['volume_usd'].rolling(window=self.indicators_params['volume_short']).mean()
        df['volume_ratio_short'] = df['volume_usd'] / df['volume_sma_short']
        df['volume_sma_long'] = df['volume_usd'].rolling(window=self.indicators_params['volume_long']).mean()
        df['volume_ratio_long'] = df['volume_usd'] / df['volume_sma_long']
        df['volume_sma'] = df['volume_sma_short']
        df['volume_ratio'] = df['volume_ratio_short']
        
        roc_short_window = self.indicators_params['roc_short']
        roc_long_window = self.indicators_params['roc_long']
        # Price momentum - Fixed for oldest-first data
        # For oldest-first data, we need to get past price using shift(window)
        df['momentum'] = df['close'] - df['close'].shift(roc_short_window)  # Use shift(window) for oldest-first
        df['rate_of_change'] = (df['close'] - df['close'].shift(roc_short_window)) / df['close'].shift(roc_short_window).replace(0, np.nan) * 100
        
        # Support and Resistance levels (use 20 for short-term context)
        df['support_short'] = df['low'].rolling(window=self.indicators_params['support_short']).min()
        df['resistance_short'] = df['high'].rolling(window=self.indicators_params['resistance_short']).max()
        df['support_long'] = df['low'].rolling(window=self.indicators_params['support_long']).min()
        df['resistance_long'] = df['high'].rolling(window=self.indicators_params['resistance_long']).max()
        df['support'] = df['support_long']
        df['resistance'] = df['resistance_long']
        
        # Fill NaN values with reasonable defaults
        df = df.bfill()

    def extend_dataframe_with_candle(self, new_candle: Candle) -> pd.DataFrame:
        """Extend the DataFrame with a new candle and calculate indicators efficiently"""
        # Convert new candle to DataFrame row
        new_row = pd.DataFrame([{
            'timestamp': new_candle.timestamp,
            'open': float(new_candle.open),
            'high': float(new_candle.high),
            'low': float(new_candle.low),
            'close': float(new_candle.close),
            'volume': float(new_candle.volume) if hasattr(new_candle, 'volume') else 0,
            'volume_coin': float(new_candle.volume_coin) if hasattr(new_candle, 'volume_coin') else 0,
            'volume_usd': float(new_candle.volume_usd) if hasattr(new_candle, 'volume_usd') else 0
        }])
        
        # Convert timestamp
        new_row['timestamp'] = pd.to_datetime(pd.to_numeric(new_row['timestamp']), unit='ms')
        new_row.set_index('timestamp', inplace=True)
        
        
        # Create minimal slice for efficient indicator calculation
        # Get enough historical data for the longest indicator (sma_long = 120)
        historical_slice = self.candles_df.iloc[-self.lookback_size:]
        
        # Combine historical slice with new candle
        min_df_slice = pd.concat([historical_slice, new_row])
        min_df_slice = min_df_slice.sort_index()  # Ensure proper ordering
        
        # Calculate indicators on the minimal slice
        self._add_technical_indicators(min_df_slice)
        
        # Get the updated new candle with indicators
        updated_new_candle = min_df_slice.iloc[-1:]
        
        # Add the new candle to the main DataFrame
        self.candles_df = pd.concat([self.candles_df, updated_new_candle])
        self.candles_df = self.candles_df.sort_index()
        # Update the internal DataFrame

        # Remove any duplicates, keeping the last (newest) occurrence
        self.candles_df = self.candles_df[~self.candles_df.index.duplicated(keep='last')]
        # Debug: self.Print last 10 rows after extending DataFrame
        self.print(f"\n=== DataFrame extended with new candle (total: {len(self.candles_df)}) ===")
        self.print("Last 10 rows after extending DataFrame (oldest first):")
        self.print(self.candles_df.tail(3).to_string())
        self.print("=" * 80)
        return self.candles_df
    
    def predict(self, candle: Candle = None) -> PredictionResult:
        """
        Main prediction method with two modes:
        1. "latest" - makes prediction only for the last candle (efficient for real-time)
        2. "backtest" - makes predictions for each row (useful for backtesting)
        """
        # Use current DataFrame if no new candles provided
        if candle:
            self.extend_dataframe_with_candle(candle)
            result = self._predict_single_candle(len(self.candles_df) - 1)
            # Store the prediction
            self.last_prediction = result
            self.prediction_history.append(result)
            return result
        else:
            # Mode 2: Predict for each row (for backtesting)
            return self._predict_all_candles(self.candles_df)
  
    
    def _predict_all_candles(self, df: pd.DataFrame) -> List[PredictionResult]:
        """Make predictions for each historical candle (for backtesting)"""
        predictions = []
        min_candles_needed = self.lookback_size  # 120 candles
        
        # First, calculate indicators for the entire DataFrame
        self._add_technical_indicators(df)
        
        # Then iterate through each candle and make predictions
        # Start from min_candles_needed to have enough data for indicators
        # End at len(df)-1 to avoid predicting the last candle (which would use future data)
        for i in range(min_candles_needed, len(df)):
            # Make prediction for this candle using data up to this point
            prediction = self._predict_single_candle(i)
            predictions.append(prediction)
                
        return predictions
    
    def _predict_single_candle(self, candle_index: int) -> PredictionResult:
        """Make prediction for a specific candle using historical data up to that point"""
        # DEBUG: Check input data (disabled to prevent infinite loops)
        # self.print(f"DEBUG: _predict_single_candle called with DataFrame shape: {df.shape}, candle_index: {candle_index}")
        # self.print(f"DEBUG: DataFrame columns: {list(df.columns)}")
        if candle_index >= len(self.candles_df):
            self.print(f"DEBUG: ERROR: candle_index {candle_index} >= DataFrame length {len(df)}")
            raise ValueError(f"Invalid candle_index: {candle_index} >= {len(df)}")
        df = self.candles_df[:candle_index+1]
        # Get the candle we're predicting for
        # Calculate indicators using data up to this point
        volatility_score = self.calculate_volatility_score(df, candle_index)
        
        trend_strength = self.calculate_single_timeframe_trend_strength(df, candle_index)
        
        # Determine regime
        regime = self.determine_market_regime(df, volatility_score, trend_strength)
        confidence = self.calculate_confidence(df, regime, candle_index)
        recommended_action = self.get_recommended_action(regime)
        price_targets = self.calculate_price_targets(df, candle_index)
        
        # Get timestamp for this candle
        current_timestamp = df.index[candle_index]
        
        # Create prediction result
        result = PredictionResult(
            regime=regime,
            volatility_score=volatility_score,
            trend_strength=trend_strength,
            confidence=confidence,
            recommended_action=recommended_action,
            price_targets=price_targets,
            timestamp=current_timestamp
        )
        return result
    
    def predict_latest(self) -> PredictionResult:
        """Get prediction using the current DataFrame (for real-time updates)"""
        return self.predict()  # No candle parameter = latest prediction
    
    def get_latest_candle(self) -> pd.Series:
        """Get the most recent candle as a pandas Series"""
        if self.candles_df.empty:
            return pd.Series()
        return self.candles_df.iloc[-1]  # For oldest-first data, last candle is the latest
    
    def get_recent_candles(self, num_candles: int = 100) -> pd.DataFrame:
        """Get the most recent N candles"""
        if self.candles_df.empty:
            return pd.DataFrame()
        return self.candles_df.tail(num_candles)  # For oldest-first data, use tail() instead of head()
    
    def calculate_volatility_score(self, df: pd.DataFrame, candle_index: int = 0) -> float:
        """Calculate volatility score (0-1) based on ATR and price movements"""
        # DEBUG: Check if technical indicators are available
        if 'atr' not in df.columns:
            self.print(f"DEBUG: Volatility calculation failed: ATR column not found")
            self.print(f"DEBUG: DataFrame shape: {df.shape}")
            self.print(f"DEBUG: DataFrame columns: {list(df.columns)}")
            self.print(f"DEBUG: Close prices: {df['close'].tolist()}")
            raise ValueError("Insufficient data for volatility calculation - missing technical indicators")
        
        # Get values for the specific candle
        atr_long = self.indicators_params['atr_long']
        current_atr = df['atr'].iloc[candle_index]
        avg_atr = df['atr'].rolling(window=atr_long).mean().iloc[candle_index]
        
        # Normalize ATR
        atr_ratio = current_atr / avg_atr if avg_atr > 0 else 1
        
        # Price volatility (standard deviation of returns)
        # Use data up to this candle (no future data)
        # For oldest-first data, we look back from candle_index
        start_idx = max(0, candle_index - self.indicators_params['atr_long'])
        returns = df['close'].iloc[start_idx:candle_index+1].pct_change().dropna()
        
        price_volatility = returns.std()
        
        # Combine ATR and price volatility
        volatility_score = (atr_ratio * self.volatility_score_weights['atr'] + 
                            price_volatility * self.volatility_score_weights['price_volatility'])
        # self.print(f"DEBUG: Volatility score: {volatility_score}. Clipping to 0-1.")
        volatility_score = np.clip(volatility_score, 0, 1)
        return volatility_score

    def calculate_single_timeframe_trend_strength(self, df: pd.DataFrame, candle_index: int = 0) -> float:
        """Calculate trend strength using single timeframe (3min) analysis"""
            
        # Get values for the specific candle
        current_price = df['close'].iloc[candle_index]
        sma_short = df['sma_short'].iloc[candle_index]
        sma_medium = df['sma_medium'].iloc[candle_index]
        sma_long = df['sma_long'].iloc[candle_index]
        
        # Handle NaN values
        
        # 1. Multi-timeframe price analysis (30% weight)
        short_term_trend = self._calculate_short_term_trend(df, candle_index)
        medium_term_trend = self._calculate_medium_term_trend(df, candle_index)
        long_term_trend = self._calculate_long_term_trend(df, candle_index)
        
        # Weight multi-timeframe trends
        multi_timeframe_trend = (
            short_term_trend * self.timeframe_weights['short_term'] +
            medium_term_trend * self.timeframe_weights['medium_term'] +
            long_term_trend * self.timeframe_weights['long_term']
        )
        
        # 2. Enhanced momentum indicators
        momentum_trend = self._calculate_momentum_trend(df, candle_index)
        
        # 3. Price vs moving averages
        price_vs_sma_short = (current_price - sma_short) / sma_short if sma_short > 0 else 0
        price_vs_sma_medium = (current_price - sma_medium) / sma_medium if sma_medium > 0 else 0
        price_vs_sma_long = (current_price - sma_long) / sma_long if sma_long > 0 else 0
        ma_trend = (
            price_vs_sma_short * self.ma_weights['short'] + 
            price_vs_sma_medium * self.ma_weights['medium'] + 
            price_vs_sma_long * self.ma_weights['long']
        )
        
        # 4. MACD trend
        macd_trend = self._calculate_macd_trend(df, candle_index)
        
        # 5. RSI trend
        rsi_trend = self._calculate_rsi_trend(df, candle_index)
        
        # Combine all indicators with configurable weights
        trend_strength = (
            multi_timeframe_trend * self.indicator_weights['multi_timeframe'] +
            momentum_trend * self.indicator_weights['momentum'] +
            ma_trend * self.indicator_weights['moving_averages'] +
            macd_trend * self.indicator_weights['macd'] +
            rsi_trend * self.indicator_weights['rsi']
        )
        
        return np.clip(trend_strength, -1, 1)
    
    def _calculate_short_term_trend(self, df: pd.DataFrame, candle_index: int) -> float:
        """Calculate short-term trend (last 20-60 periods)"""
        min_candles_needed = self.lookback_size  # 60 candles
        
        # Use data from candle_index-min_candles_needed to candle_index for short-term trend (oldest-first data)
        start_idx = candle_index - min_candles_needed + 1
        recent_prices = df['close'].iloc[start_idx:candle_index+1]
        
        # Linear regression slope
        x = np.arange(len(recent_prices))
        y = recent_prices.values
        slope = np.polyfit(x, y, 1)[0]
        
        # Normalize slope to -1 to 1 range
        price_range = recent_prices.max() - recent_prices.min()
        if price_range > 0:
            normalized_slope = np.clip(slope / (price_range / len(recent_prices)) * 10, -1, 1)
        else:
            normalized_slope = 0
        
        return normalized_slope
    
    def _calculate_medium_term_trend(self, df: pd.DataFrame, candle_index: int) -> float:
        """Calculate medium-term trend (last 60-120 periods)"""
        min_candles_needed = self.lookback_size  # 120 candles
        if candle_index < min_candles_needed:
            return 0.0
        
        # Use data from candle_index-min_candles_needed to candle_index for medium-term trend (oldest-first data)
        start_idx = candle_index - min_candles_needed + 1
        recent_prices = df['close'].iloc[start_idx:candle_index+1]
        
        # Linear regression slope
        x = np.arange(len(recent_prices))
        y = recent_prices.values
        slope = np.polyfit(x, y, 1)[0]
        
        # Normalize slope
        price_range = recent_prices.max() - recent_prices.min()
        if price_range > 0:
            normalized_slope = np.clip(slope / (price_range / len(recent_prices)) * 10, -1, 1)
        else:
            normalized_slope = 0
        
        return normalized_slope
    
    def _calculate_long_term_trend(self, df: pd.DataFrame, candle_index: int) -> float:
        """Calculate long-term trend (last 120-240 periods)"""
        long_term_window = self.indicators_params['sma_long'] * 2  # 240 candles
        if candle_index < long_term_window:
            return 0.0
        
        # Use data from candle_index-long_term_window to candle_index for long-term trend (oldest-first data)
        start_idx = candle_index - long_term_window + 1
        recent_prices = df['close'].iloc[start_idx:candle_index+1]
        
        # Linear regression slope
        x = np.arange(len(recent_prices))
        y = recent_prices.values
        slope = np.polyfit(x, y, 1)[0]
        
        # Normalize slope
        price_range = recent_prices.max() - recent_prices.min()
        if price_range > 0:
            normalized_slope = np.clip(slope / (price_range / len(recent_prices)) * 10, -1, 1)
        else:
            normalized_slope = 0
        
        return normalized_slope
    
    def _calculate_momentum_trend(self, df: pd.DataFrame, candle_index: int) -> float:
        """Calculate momentum-based trend using multiple indicators"""
        momentum_factors = []
        len_df = len(df)
        roc_long_window = self.indicators_params['roc_long']
        
        # 1. Rate of Change (ROC)
        roc_short = df['rate_of_change'].iloc[candle_index] if not pd.isna(df['rate_of_change'].iloc[candle_index]) else 0
        roc_long = ((df['close'].iloc[candle_index] - df['close'].iloc[candle_index - roc_long_window]) / df['close'].iloc[candle_index - roc_long_window] * 100) if candle_index >= roc_long_window else 0
        
        # Normalize ROC to -1 to 1
        roc_trend = np.clip((roc_short + roc_long) / 200, -1, 1)
        momentum_factors.append(roc_trend)
        
        # 2. Momentum indicator
        momentum = df['momentum'].iloc[candle_index] if not pd.isna(df['momentum'].iloc[candle_index]) else 0
        price_range = df['close'].max() - df['close'].min()
        if price_range > 0:
            momentum_normalized = np.clip(momentum / price_range, -1, 1)
        else:
            momentum_normalized = 0
        momentum_factors.append(momentum_normalized)
        
        # 3. Price acceleration (second derivative)
        momentum_window = self.indicators_params['momentum_short'] * 3  # 30 candles for acceleration
        if candle_index >= momentum_window:
            start_idx = candle_index - momentum_window + 1
            recent_prices = df['close'].iloc[start_idx:candle_index+1]  # Get data up to this candle
            x = np.arange(len(recent_prices))
            y = recent_prices.values
            # Second derivative (acceleration)
            acceleration = np.polyfit(x, y, 2)[0] * 2
            acceleration_normalized = np.clip(acceleration / (price_range / 100), -1, 1)
            momentum_factors.append(acceleration_normalized)
        
        # 4. Volume-weighted momentum
        if 'volume_ratio' in df.columns:
            volume_ratio = df['volume_ratio'].iloc[candle_index] if not pd.isna(df['volume_ratio'].iloc[candle_index]) else 1
            volume_factor = np.clip((volume_ratio - 1) * 0.5, -1, 1)
            momentum_factors.append(volume_factor)
        
        # Combine momentum factors
        if momentum_factors:
            return np.mean(momentum_factors)
        else:
            return 0.0
                
    
    def _calculate_macd_trend(self, df: pd.DataFrame, candle_index: int) -> float:
        """Calculate enhanced MACD trend"""
        macd_current = df['macd'].iloc[candle_index]
        macd_signal = df['macd_signal'].iloc[candle_index]
        macd_histogram = df['macd_histogram'].iloc[candle_index]
        len_df = len(df)
        if pd.isna(macd_current) or pd.isna(macd_signal):
            return 0.0
        
        # MACD line vs signal line
        macd_cross = 1.0 if macd_current > macd_signal else -1.0
        
        # MACD histogram trend (last 5 periods)
        macd_hist_window = self.indicators_params['macd_signal']  # 9 periods
        if candle_index >= macd_hist_window:
            start_idx = candle_index - macd_hist_window + 1
            hist_trend = df['macd_histogram'].iloc[start_idx:candle_index+1].diff().mean()  # Get data up to this candle
            hist_normalized = np.clip(hist_trend * 100, -1, 1)
        else:
            hist_normalized = 0
        
        # MACD momentum (change over time)
        macd_momentum_window = self.indicators_params['macd_signal'] * 2  # 18 periods
        if candle_index >= macd_momentum_window:
            macd_momentum = (macd_current - df['macd'].iloc[candle_index - macd_momentum_window]) / abs(df['macd'].iloc[candle_index - macd_momentum_window]) if abs(df['macd'].iloc[candle_index - macd_momentum_window]) > 0 else 0
            macd_momentum = np.clip(macd_momentum, -1, 1)
        else:
            macd_momentum = 0
        
        # Combine MACD factors
        macd_trend = (macd_cross * 0.4 + hist_normalized * 0.3 + macd_momentum * 0.3)
        return np.clip(macd_trend, -1, 1)
    
    def _calculate_rsi_trend(self, df: pd.DataFrame, candle_index: int) -> float:
        """Calculate enhanced RSI trend"""
        rsi_current = df['rsi_long'].iloc[candle_index]
        len_df = len(df)
        if pd.isna(rsi_current):
            return 0.0
        
        # RSI level trend
        rsi_level = (rsi_current - 50) / 50  # Normalize to -1 to 1
        
        # RSI momentum (change over time)
        rsi_momentum_window = self.indicators_params['rsi_medium']  # 14 periods
        if candle_index >= rsi_momentum_window:
            rsi_momentum = (rsi_current - df['rsi_long'].iloc[candle_index - rsi_momentum_window]) / 100
            rsi_momentum = np.clip(rsi_momentum, -1, 1)
        else:
            rsi_momentum = 0
        
        # RSI divergence detection (simplified)
        rsi_divergence_window = self.indicators_params['rsi_medium'] * 2  # 28 periods
        if candle_index >= rsi_divergence_window:
            start_idx = candle_index - rsi_divergence_window + 1
            price_high = df['close'].iloc[start_idx:candle_index+1].max()  # Get data up to this candle
            rsi_high = df['rsi_long'].iloc[start_idx:candle_index+1].max()  # Get data up to this candle
            current_price = df['close'].iloc[candle_index]
            
            # Bearish divergence: price higher but RSI lower
            if current_price > price_high * 0.98 and rsi_current < rsi_high * 0.9:
                divergence_factor = -0.3
            # Bullish divergence: price lower but RSI higher
            elif current_price < df['close'].iloc[start_idx:candle_index+1].min() * 1.02 and rsi_current > df['rsi_long'].iloc[start_idx:candle_index+1].min() * 1.1:
                divergence_factor = 0.3
            else:
                divergence_factor = 0
        else:
            divergence_factor = 0
        
        # Combine RSI factors
        rsi_trend = (rsi_level * 0.5 + rsi_momentum * 0.3 + divergence_factor * 0.2)
        return np.clip(rsi_trend, -1, 1)
    
    def determine_market_regime(self, df: pd.DataFrame, volatility_score: float, trend_strength: float) -> MarketRegime:
        """Determine market regime using weighted probabilistic scoring"""
        min_candles_needed = self.lookback_size  # 30 candles
        if len(df) < min_candles_needed:
            return MarketRegime.FLAT
        
        # Calculate comprehensive confidence factors
        confidence_factors = self._calculate_comprehensive_confidence_factors(df, len(df) - 1)
        
        # Extract individual factors
        indicator_agreement = confidence_factors['indicator_agreement']
        volatility_stability = confidence_factors['volatility_stability']
        directional_bias = confidence_factors['directional_bias']
        volume_quality = confidence_factors['volume_quality']
        bb_quality = confidence_factors['bb_quality']
        
        # Calculate regime scores using weighted factors
        regime_scores = self._calculate_regime_scores(
            volatility_score=volatility_score,
            trend_strength=trend_strength,
            indicator_agreement=indicator_agreement,
            volatility_stability=volatility_stability,
            directional_bias=directional_bias,
            volume_quality=volume_quality,
            bb_quality=bb_quality
        )
        # self.print(f"Regime Scores: {regime_scores}")
        # Return the regime with highest score

        best_regime = max(regime_scores, key=regime_scores.get)
        best_score = regime_scores[best_regime]
        # self.print(f"Regime Scores: {regime_scores}")
        # self.print(f"Selected Regime: {best_regime}")
        # self.print(f"Last Regime: {self.last_regime[0] if self.last_regime else 'None'}\n")
        if hasattr(self, 'last_regime') and self.last_regime:
        # Require stronger signal to change regime
            if best_regime == self.last_regime[0]:
                return best_regime
            else:
                # Only change if confidence is significantly higher
                # self.print(f"Best Score: {best_score}, Last Regime Score: {self.last_regime[1] * 1.05}\n")
                if best_score > self.last_regime[1] * 1.05:  # 5% higher confidence required
                    self.last_regime = [best_regime, best_score]
                    return best_regime
                else:
                    self.last_regime = [self.last_regime[0], regime_scores[self.last_regime[0]]]
                    return self.last_regime[0]
        
        self.last_regime = [best_regime, regime_scores[best_regime]]
        
        return best_regime
        # self.last_regime = best_regime
        # # Debug logging
        # if self.tests:

        
        # # DEBUG: Always self.print regime scores for backtesting
        # # self.print(f"DEBUG: Input Factors - Volatility: {volatility_score:.3f}, Trend: {trend_strength:.3f}, Agreement: {indicator_agreement:.3f}, Stability: {volatility_stability:.3f}, Bias: {directional_bias:.3f}, Volume: {volume_quality:.3f}, BB: {bb_quality:.3f}")
        # # self.print(f"DEBUG: Regime Scores: {regime_scores}")
        # # self.print(f"DEBUG: Selected Regime: {best_regime}")
        
        # return best_regime
    
    def _calculate_regime_scores(self, volatility_score: float, trend_strength: float,
                               indicator_agreement: float, volatility_stability: float,
                               directional_bias: float, volume_quality: float, bb_quality: float) -> dict:
        """Calculate weighted scores for each market regime using context-aware scoring"""
        
        # Get market context for better classification
        market_context = self._get_market_context(volatility_score, trend_strength, directional_bias)
        
        # Define regime characteristics with context-aware weights
        regime_weights = {
            MarketRegime.BREAKOUT: {
                'volatility_score': 0.30,      # High volatility is key
                'trend_strength': 0.35,        # Strong trend direction is crucial
                'indicator_agreement': 0.20,   # Good consensus needed
                'volume_quality': 0.15,        # High volume confirms
                'volatility_stability': 0.00   # Not used for breakout
            },
            MarketRegime.VOLATILE: {
                'volatility_score': 0.40,      # High volatility is key
                'volatility_stability': 0.30,  # Low stability = volatile
                'indicator_agreement': 0.15,   # Low agreement = uncertain
                'trend_strength': 0.10,        # Weak trends
                'volume_quality': 0.05         # Erratic volume
            },
            MarketRegime.TRENDING_UP: {
                'trend_strength': 0.45,        # Strong trend is key
                'directional_bias': 0.30,      # Bullish bias is important
                'indicator_agreement': 0.15,   # Good consensus
                'volatility_stability': 0.10,  # Stable conditions
                'volatility_score': 0.00       # Not used for trending
            },
            MarketRegime.TRENDING_DOWN: {
                'trend_strength': 0.45,        # Strong trend is key
                'directional_bias': 0.30,      # Bearish bias is important
                'indicator_agreement': 0.15,   # Good consensus
                'volatility_stability': 0.10,  # Stable conditions
                'volatility_score': 0.00       # Not used for trending
            },
            MarketRegime.FLAT: {
                'volatility_stability': 0.45,  # High stability is key
                'volatility_score': 0.30,      # Low volatility
                'indicator_agreement': 0.15,   # Moderate agreement
                'trend_strength': 0.10,        # Weak trend
                'volume_quality': 0.00         # Not used for flat
            }
        }
        
        # Calculate context-aware scores for each regime
        regime_scores = {}
        
        for regime, weights in regime_weights.items():
            score = 0.0
            
            if regime == MarketRegime.BREAKOUT:
                # BREAKOUT: Requires significant price movement + high volatility + volume confirmation
                if not market_context['significant_price_movement']:
                    score = 0.0
                elif volatility_score < 0.6:
                    score = 0.0
                elif volume_quality < 0.5:
                    score = 0.0
                else:
                    score += weights['volatility_score'] * min(volatility_score, 0.9)
                    score += weights['trend_strength'] * min(abs(trend_strength), 0.9)
                    score += weights['indicator_agreement'] * indicator_agreement
                    score += weights['volume_quality'] * volume_quality
                
            elif regime == MarketRegime.VOLATILE:
                # VOLATILE: High volatility + low stability + uncertain direction
                if volatility_score < 0.6:
                    score = 0.0
                elif volatility_stability > 0.5:
                    score = 0.0
                elif market_context['clear_direction']:
                    score = 0.0  # If direction is clear, it's not volatile
                else:
                    score += weights['volatility_score'] * min(volatility_score, 0.9)
                    score += weights['volatility_stability'] * (1 - volatility_stability)
                    score += weights['indicator_agreement'] * (1 - indicator_agreement)
                    score += weights['trend_strength'] * (1 - abs(trend_strength))
                    score += weights['volume_quality'] * (1 - volume_quality)
                
            elif regime == MarketRegime.TRENDING_UP:
                # TRENDING_UP: Clear upward direction + momentum + stability
                if not market_context['clear_direction'] or directional_bias <= 0:
                    score = 0.0
                elif trend_strength < 0.15:
                    score = 0.0
                elif volatility_score > 0.7:
                    score = 0.0  # Too volatile for trending
                else:
                    score += weights['trend_strength'] * min(abs(trend_strength), 0.9)
                    score += weights['directional_bias'] * min(max(0, directional_bias), 0.9)
                    score += weights['indicator_agreement'] * indicator_agreement
                    score += weights['volatility_stability'] * volatility_stability
                
            elif regime == MarketRegime.TRENDING_DOWN:
                # TRENDING_DOWN: Clear downward direction + momentum + stability
                if not market_context['clear_direction'] or directional_bias >= 0:
                    score = 0.0
                elif trend_strength > -0.15:
                    score = 0.0
                elif volatility_score > 0.7:
                    score = 0.0  # Too volatile for trending
                else:
                    score += weights['trend_strength'] * min(abs(trend_strength), 0.9)
                    score += weights['directional_bias'] * min(max(0, -directional_bias), 0.9)
                    score += weights['indicator_agreement'] * indicator_agreement
                    score += weights['volatility_stability'] * volatility_stability
                
            elif regime == MarketRegime.FLAT:
                # FLAT: Low volatility + low trend + stability
                if market_context['significant_price_movement']:
                    score = 0.0
                elif volatility_score > 0.4:
                    score = 0.0
                elif abs(trend_strength) > 0.15:
                    score = 0.0
                else:
                    score += weights['volatility_stability'] * volatility_stability
                    score += weights['volatility_score'] * (1 - volatility_score)
                    score += weights['indicator_agreement'] * indicator_agreement
                    score += weights['trend_strength'] * (1 - abs(trend_strength))
            
            regime_scores[regime] = score
        
        # Ensure at least one regime gets a non-zero score
        if all(score == 0.0 for score in regime_scores.values()):
            # Smart fallback based on market context
            if market_context['significant_price_movement']:
                if volatility_score > 0.6:
                    regime_scores[MarketRegime.BREAKOUT] = 0.8
                else:
                    if directional_bias > 0.2:
                        regime_scores[MarketRegime.TRENDING_UP] = 0.8
                    elif directional_bias < -0.2:
                        regime_scores[MarketRegime.TRENDING_DOWN] = 0.8
                    else:
                        regime_scores[MarketRegime.VOLATILE] = 0.8
            else:
                if volatility_score > 0.5:
                    regime_scores[MarketRegime.VOLATILE] = 0.8
                else:
                    regime_scores[MarketRegime.FLAT] = 0.8
        
        # Apply balanced normalization
        max_score = max(regime_scores.values()) if regime_scores else 1.0
        
        if max_score > 0:
            temperature = 2.0  # Reduced for more decisive selection
            exp_scores = {regime: math.exp(score / temperature) for regime, score in regime_scores.items()}
            sum_exp_scores = sum(exp_scores.values())
            
            # Normalize to probabilities
            for regime in regime_scores:
                regime_scores[regime] = exp_scores[regime] / sum_exp_scores
        else:
            # If all scores are zero, give equal probability
            for regime in regime_scores:
                regime_scores[regime] = 1.0 / len(regime_scores)
        
        return regime_scores
    
    def _get_market_context(self, volatility_score: float, trend_strength: float, directional_bias: float) -> dict:
        """Get market context for better regime classification"""
        
        # Determine if there's significant price movement
        significant_price_movement = abs(trend_strength) > 0.2 or volatility_score > 0.6
        
        # Determine if direction is clear
        clear_direction = abs(directional_bias) > 0.3
        
        # Determine if market is stable
        stable_market = volatility_score < 0.4 and abs(trend_strength) < 0.15
        
        return {
            'significant_price_movement': significant_price_movement,
            'clear_direction': clear_direction,
            'stable_market': stable_market
        }
    
    def get_recommended_action(self, regime: MarketRegime) -> str:
        """Get recommended action based on market conditions"""
        if regime == MarketRegime.BREAKOUT:
            return "close_positions"
        elif regime == MarketRegime.VOLATILE:
            return "increase_profit_spread"
        elif regime == MarketRegime.TRENDING_UP:
            return 'increase_asks_spread'
        elif regime == MarketRegime.TRENDING_DOWN:
            return 'increase_bids_spread'
        else:  # FLAT
            return "continue_mm"
    
    def calculate_price_targets(self, df: pd.DataFrame, candle_index: int = 0) -> Dict[str, float]:
        """Calculate support and resistance levels"""
        lookback = self.indicators_params['support_resistance_lookback']
            
        # Get values for the specific candle
        current_price = df['close'].iloc[candle_index]
        
        # Support and resistance levels - look back from candle_index
        start_idx = max(0, candle_index - lookback)  # Look back up to 50 candles
        recent_support = df['support'].iloc[start_idx:candle_index+1].min()
        recent_resistance = df['resistance'].iloc[start_idx:candle_index+1].max()
        
        # Bollinger Bands
        bb_upper = df['bb_upper_short'].iloc[candle_index]
        bb_lower = df['bb_lower_short'].iloc[candle_index]
        
        # ATR-based targets
        atr = df['atr_short'].iloc[candle_index]
        atr_upper = current_price + (atr * 2)
        atr_lower = current_price - (atr * 2)
        
        return {
            'support': recent_support,
            'resistance': recent_resistance,
            'bb_upper': bb_upper,
            'bb_lower': bb_lower,
            'atr_upper': atr_upper,
            'atr_lower': atr_lower
        }
    
    def _calculate_comprehensive_confidence_factors(self, df: pd.DataFrame, candle_index: int = 0) -> dict:
        """Calculate comprehensive confidence factors for regime determination"""
        # Indicator agreement (how many indicators agree on direction)
        current_price = df['close'].iloc[candle_index]
        sma_medium = df['sma_medium'].iloc[candle_index]
        sma_long = df['sma_long'].iloc[candle_index]
        
        # Measure directional agreement across all indicators
        bullish_signals = 0
        bearish_signals = 0
        total_signals = 0
        
        # 1. SMA Directional Signal
        sma_medium_signal = current_price > sma_medium  # True if bullish
        sma_long_signal = current_price > sma_long      # True if bullish
        
        if sma_medium_signal == sma_long_signal:  # Both agree on direction
            if sma_medium_signal:  # Both bullish
                bullish_signals += 1
            else:  # Both bearish
                bearish_signals += 1
            total_signals += 1
        
        # 2. RSI Directional Signal
        rsi = df['rsi_long'].iloc[candle_index]
        rsi_short = df['rsi_short'].iloc[candle_index]
        
        # Handle all RSI ranges including extremes
        if 20 < rsi < 80:  # Normal range
            # Both RSIs above 50 (bullish) or both below 50 (bearish)
            if rsi > 50 and rsi_short > 50:  # Both bullish
                bullish_signals += 1
            elif rsi < 50 and rsi_short < 50:  # Both bearish
                bearish_signals += 1
            total_signals += 1
        elif rsi <= 20:  # Extreme oversold (potential bullish reversal)
            if rsi_short <= 30:  # Both oversold
                bullish_signals += 2  # Strong oversold signal (double weight)
            total_signals += 2
        elif rsi >= 80:  # Extreme overbought (potential bearish reversal)
            if rsi_short >= 70:  # Both overbought
                bearish_signals += 2  # Strong overbought signal (double weight)
            total_signals += 2
        
        # 3. MACD Directional Signal
        macd = df['macd'].iloc[candle_index]
        macd_signal = df['macd_signal'].iloc[candle_index]
        
        if macd > 0 and macd_signal > 0:  # Both positive (bullish)
            bullish_signals += 1
        elif macd < 0 and macd_signal < 0:  # Both negative (bearish)
            bearish_signals += 1
        total_signals += 1
        
        # 4. Volume Quality (neutral - doesn't have direction)
        volume_ratio = df['volume_ratio'].iloc[candle_index]
        volume_quality = 0
        if volume_ratio > 1.2:  # Very high volume (strong confirmation)
            volume_quality = 1.0
        elif volume_ratio > 0.8:  # Good volume
            volume_quality = 0.8
        elif volume_ratio > 0.5:  # Moderate volume
            volume_quality = 0.5
        elif volume_ratio > 0.3:  # Low volume (weak confirmation)
            volume_quality = 0.2
        else:  # Very low volume (unreliable)
            volume_quality = 0.0
        
        # 5. Bollinger Bands Directional Signal
        bb_upper = df['bb_upper_short'].iloc[candle_index]
        bb_lower = df['bb_lower_short'].iloc[candle_index]
        bb_middle = (bb_upper + bb_lower) / 2
        bb_width = bb_upper - bb_lower
        
        # Directional signal based on price position relative to middle band
        if current_price > bb_middle:  # Price above middle (bullish)
            # Check if it's a strong bullish signal (near upper band)
            if current_price > bb_middle + bb_width * 0.3:  # Strong bullish
                bullish_signals += 2  # Double weight for strong signal
                total_signals += 2
            else:  # Moderate bullish
                bullish_signals += 1
                total_signals += 1
        elif current_price < bb_middle:  # Price below middle (bearish)
            # Check if it's a strong bearish signal (near lower band)
            if current_price < bb_middle - bb_width * 0.3:  # Strong bearish
                bearish_signals += 2  # Double weight for strong signal
                total_signals += 2
            else:  # Moderate bearish
                bearish_signals += 1
                total_signals += 1
        else:  # Price at middle (neutral)
            total_signals += 1  # Count as signal but no directional bias
        
        # BB Quality (separate from directional signal)
        bb_quality = 0
        if abs(current_price - bb_middle) < bb_width * 0.3:  # Price near middle
            bb_quality = 1
        elif abs(current_price - bb_middle) < bb_width * 0.5:  # Price within reasonable range
            bb_quality = 0.5
        
        # Calculate directional agreement - ELIMINATE ARBITRARY FALLBACK
        if total_signals > 0:
            # Check if majority of signals agree on direction
            if bullish_signals > bearish_signals:
                # Bullish majority
                directional_agreement = bullish_signals / total_signals
            elif bearish_signals > bullish_signals:
                # Bearish majority
                directional_agreement = bearish_signals / total_signals
            else:
                # Equal signals (mixed) - use actual ratio instead of arbitrary 0.5
                directional_agreement = max(bullish_signals, bearish_signals) / total_signals
        else:
            # No signals available - calculate from price action instead of arbitrary 0.3
            # Use recent price momentum as fallback
            if candle_index >= 5:
                recent_prices = df['close'].iloc[candle_index-5:candle_index+1]
                price_momentum = (recent_prices.iloc[-1] - recent_prices.iloc[0]) / recent_prices.iloc[0]
                directional_agreement = min(abs(price_momentum) * 2, 0.8)  # Scale momentum to 0-0.8
            else:
                directional_agreement = 0.4  # Conservative neutral value when no data available
        
        # Combine directional agreement with quality factors
        indicator_agreement = (directional_agreement * 0.7 + 
                             volume_quality * 0.15 + 
                             bb_quality * 0.15)
        
        # Volatility stability (lower volatility = higher confidence)
        volatility_score = self.calculate_volatility_score(df, candle_index)
        volatility_stability = 1 - volatility_score
        
        # Calculate directional bias for regime determination
        directional_bias = 0
        if total_signals > 0:
            directional_bias = (bullish_signals - bearish_signals) / total_signals
        
        return {
            'indicator_agreement': indicator_agreement,
            'volatility_stability': volatility_stability,
            'directional_bias': directional_bias,
            'volume_quality': volume_quality,
            'bb_quality': bb_quality,
            'bullish_signals': bullish_signals,
            'bearish_signals': bearish_signals,
            'total_signals': total_signals
        }
    
    def calculate_confidence(self, df: pd.DataFrame, regime: MarketRegime, candle_index: int = 0) -> float:
        """Calculate confidence in the prediction (0-1) using comprehensive factors"""
        # Get comprehensive confidence factors
        confidence_factors = self._calculate_comprehensive_confidence_factors(df, candle_index)
        
        # Extract factors
        indicator_agreement = confidence_factors['indicator_agreement']
        volatility_stability = confidence_factors['volatility_stability']
        
        # Regime confidence (some regimes are more predictable)
        regime_confidence = {
            MarketRegime.FLAT: 0.8,
            MarketRegime.TRENDING_UP: 0.7,
            MarketRegime.TRENDING_DOWN: 0.7,
            MarketRegime.VOLATILE: 0.5,
            MarketRegime.BREAKOUT: 0.6
        }.get(regime, 0.6)
        
        # Combine all factors with weights
        total_confidence = (
            indicator_agreement * 0.4 +
            volatility_stability * 0.3 +
            regime_confidence * 0.3
        )
        
        # Cap confidence at realistic maximum
        total_confidence = min(total_confidence, 0.95)
        
        return total_confidence
    
    def calculate_volatility_thresholds(self, df: pd.DataFrame) -> Dict[str, float]:
        """Calculate real volatility thresholds from historical data"""
        # Calculate rolling volatility over different periods
        returns = df['close'].pct_change().dropna()
        
        # 20-period (1 hour) volatility
        vol_short = returns.rolling(window=self.indicators_params['vol_short']).std() * 100  # Convert to percentage
        # 60-period (3 hours) volatility  
        vol_medium = returns.rolling(window=self.indicators_params['vol_medium']).std() * 100
        # 120-period (6 hours) volatility
        vol_long = returns.rolling(window=self.indicators_params['vol_long']).std() * 100
        
        # Calculate percentiles for normalization
        vol_short_percentiles = vol_short.dropna().quantile([0.1, 0.25, 0.5, 0.75, 0.9, 0.95, 0.99])
        vol_medium_percentiles = vol_medium.dropna().quantile([0.1, 0.25, 0.5, 0.75, 0.9, 0.95, 0.99])
        vol_long_percentiles = vol_long.dropna().quantile([0.1, 0.25, 0.5, 0.75, 0.9, 0.95, 0.99])
        
        # Use 95th percentile as "high volatility" threshold
        # This means 5% of the time, volatility is higher than this
        high_vol_threshold = vol_short_percentiles[0.95]
        
        # Use 25th percentile as "low volatility" threshold
        # This means 25% of the time, volatility is lower than this
        low_vol_threshold = vol_short_percentiles[0.25]
        
        # Use 75th percentile as "medium-high" threshold
        medium_high_threshold = vol_short_percentiles[0.75]
        
        thresholds = {
            'low_volatility': low_vol_threshold,
            'medium_volatility': medium_high_threshold,
            'high_volatility': high_vol_threshold,
            'max_volatility': vol_short_percentiles[0.99],  # 99th percentile
            'vol_short_percentiles': vol_short_percentiles.to_dict(),
            'vol_medium_percentiles': vol_medium_percentiles.to_dict(),
            'vol_long_percentiles': vol_long_percentiles.to_dict(),
            'mean_volatility': vol_short.dropna().mean(),
            'std_volatility': vol_short.dropna().std()
        }
        
        self.print(f"Calculated volatility thresholds from {len(vol_short.dropna())} data points:")
        self.print(f"  Low volatility (<25th percentile): {low_vol_threshold:.3f}%")
        self.print(f"  Medium volatility (<75th percentile): {medium_high_threshold:.3f}%")
        self.print(f"  High volatility (<95th percentile): {high_vol_threshold:.3f}%")
        self.print(f"  Extreme volatility (<99th percentile): {vol_short_percentiles[0.99]:.3f}%")
        self.print(f"  Mean volatility: {vol_short.dropna().mean():.3f}%")
        
        return thresholds
    
    def get_prediction_summary(self) -> str:
        """Get a summary of the latest prediction"""
        if not self.last_prediction:
            return "No prediction available"
        
        return f"""
        Prediction Summary:
        - Regime: {self.last_prediction.regime}
        - Volatility Score: {self.last_prediction.volatility_score:.4f}
        - Trend Strength: {self.last_prediction.trend_strength:.4f}
        - Confidence: {self.last_prediction.confidence:.4f}
        - Recommended Action: {self.last_prediction.recommended_action}
        - Timestamp: {self.last_prediction.timestamp}
        """.strip()

    def evaluate_prediction(self, prediction: PredictionResult, future_df: pd.DataFrame) -> PredictionEvaluation:
        """Evaluate how accurate a prediction was by comparing it to actual future data"""
        if len(future_df) < 5:  # Need at least some future data
            return None
            
        try:
            # Get actual future data
            future_prices = future_df['close'].values
            current_price = future_prices[0]
            future_price = future_prices[-1]
            
            # Calculate actual metrics
            actual_price_change = (future_price - current_price) / current_price
            actual_volatility = future_df['close'].pct_change().std()
            
            # 1. Regime Accuracy (0-1)
            regime_accuracy = self._evaluate_regime_accuracy(prediction, future_df)
            
            # 2. Trend Accuracy (0-1)
            trend_accuracy = self._evaluate_trend_accuracy(prediction, actual_price_change)
            
            # 3. Price Target Accuracy (0-1)
            price_target_accuracy = self._evaluate_price_target_accuracy(prediction, future_df)
            
            # 4. Overall Accuracy (weighted average)
            overall_accuracy = (
                regime_accuracy * 0.4 +
                trend_accuracy * 0.4 +
                price_target_accuracy * 0.2
            )
            
            return PredictionEvaluation(
                prediction=prediction,
                actual_price_change=actual_price_change,
                actual_volatility=actual_volatility,
                regime_accuracy=regime_accuracy,
                trend_accuracy=trend_accuracy,
                price_target_accuracy=price_target_accuracy,
                overall_accuracy=overall_accuracy,
                evaluation_period=len(future_df)
            )
            
        except Exception as e:
            self.print(f"Error evaluating prediction: {e}")
            return None
    
    def _evaluate_regime_accuracy(self, prediction: PredictionResult, future_df: pd.DataFrame) -> float:
        """Evaluate how well we predicted the market regime"""
        try:
            # Calculate actual regime from future data
            future_volatility = future_df['close'].pct_change().std() * 100  # Convert to percentage
            future_trend = (future_df['close'].iloc[-1] - future_df['close'].iloc[0]) / future_df['close'].iloc[0]
            
            # Use real volatility thresholds if available, otherwise calculate them
            if self.volatility_thresholds is None:
                # Calculate thresholds from the full dataset if available
                if hasattr(self.client, 'df') and self.client.df is not None:
                    self.volatility_thresholds = self.calculate_volatility_thresholds(self.client.df)
                else:
                    # Calculate from the future data itself instead of arbitrary defaults
                    future_returns = future_df['close'].pct_change().dropna()
                    future_vol_std = future_returns.std() * 100
                    self.volatility_thresholds = {
                        'low_volatility': future_vol_std * 0.5,
                        'medium_volatility': future_vol_std * 1.0,
                        'high_volatility': future_vol_std * 2.0,
                        'max_volatility': future_vol_std * 3.0
                    }
            
            # Normalize volatility using real thresholds
            max_vol = self.volatility_thresholds['max_volatility']
            normalized_volatility = min(1.0, future_volatility / max_vol) if max_vol > 0 else 0.5
            normalized_trend = np.clip(future_trend * 10, -1, 1)  # Scale trend
            
            # Determine actual regime using real thresholds
            if normalized_volatility > 0.7:  # High volatility
                if abs(normalized_trend) > 0.5:
                    actual_regime = MarketRegime.BREAKOUT
                else:
                    actual_regime = MarketRegime.VOLATILE
            elif normalized_volatility < 0.3 and abs(normalized_trend) > 0.6:  # Low volatility with strong trend
                if normalized_trend > 0:
                    actual_regime = MarketRegime.TRENDING_UP
                else:
                    actual_regime = MarketRegime.TRENDING_DOWN
            else:
                actual_regime = MarketRegime.FLAT
            
            # Compare predicted vs actual regime
            if prediction.regime == actual_regime:
                return 1.0
            else:
                return 0.0
                
        except Exception as e:
            self.print(f"Error evaluating regime accuracy: {e}")
            # Calculate from data instead of arbitrary 0.5
            try:
                if len(future_df) >= 3:
                    future_volatility = future_df['close'].pct_change().std() * 100
                    future_trend = (future_df['close'].iloc[-1] - future_df['close'].iloc[0]) / future_df['close'].iloc[0]
                    # Use actual data characteristics to estimate accuracy
                    return min(abs(future_volatility) * 0.1 + abs(future_trend) * 0.5, 0.8)
            except:
                pass
            return 0.4  # Conservative neutral value when no data available
    
    def _evaluate_trend_accuracy(self, prediction: PredictionResult, actual_price_change: float) -> float:
        """Evaluate how well we predicted the trend direction"""
        try:
            # Normalize actual price change to -1 to 1 scale
            normalized_change = np.clip(actual_price_change * 100, -1, 1)  # Scale by 100
            
            # Compare predicted trend direction with actual
            predicted_trend = prediction.trend_strength
            actual_trend = normalized_change
            
            # Calculate accuracy based on direction agreement
            if (predicted_trend > 0.1 and actual_trend > 0.1) or (predicted_trend < -0.1 and actual_trend < -0.1):
                # Correct direction
                direction_accuracy = 1.0
            elif (predicted_trend > 0.1 and actual_trend < -0.1) or (predicted_trend < -0.1 and actual_trend > 0.1):
                # Wrong direction
                direction_accuracy = 0.0
            else:
                # Neutral prediction or small movements - calculate from actual movement size
                movement_size = abs(actual_trend)
                direction_accuracy = min(movement_size * 2, 0.8)  # Scale by actual movement
            
            # Calculate magnitude accuracy (how close the predicted magnitude was)
            magnitude_accuracy = 1.0 - min(1.0, abs(abs(predicted_trend) - abs(actual_trend)))
            
            # Combine direction and magnitude accuracy
            return (direction_accuracy * 0.7 + magnitude_accuracy * 0.3)
            
        except Exception as e:
            self.print(f"Error evaluating trend accuracy: {e}")
            # Calculate from data instead of arbitrary 0.5
            try:
                movement_size = abs(actual_price_change)
                return min(movement_size * 10, 0.6)  # Scale by actual movement
            except:
                pass
            return 0.4  # Conservative neutral value when no data available
    
    def _evaluate_price_target_accuracy(self, prediction: PredictionResult, future_df: pd.DataFrame) -> float:
        """Evaluate how well our support/resistance levels held"""
        try:
            if not prediction.price_targets:
                # Calculate from price action instead of arbitrary 0.5
                if len(future_df) >= 3:
                    future_volatility = future_df['close'].pct_change().std() * 100
                    return min(future_volatility * 0.1, 0.6)  # Scale by volatility
                return 0.4  # Conservative neutral value when no data available
            
            support = prediction.price_targets.get('support')
            resistance = prediction.price_targets.get('resistance')
            
            if support is None or resistance is None:
                # Calculate from price action instead of arbitrary 0.5
                if len(future_df) >= 3:
                    future_volatility = future_df['close'].pct_change().std() * 100
                    return min(future_volatility * 0.1, 0.6)  # Scale by volatility
                return 0.4  # Conservative neutral value when no data available
            
            future_prices = future_df['close'].values
            current_price = future_prices[0]
            
            # Check if price broke through support or resistance
            min_price = future_prices.min()
            max_price = future_prices.max()
            
            # Calculate accuracy based on how well levels held
            support_held = min_price >= support  # NO tolerance
            resistance_held = max_price <= resistance  # NO tolerance
            
            if support_held and resistance_held:
                return 1.0  # Both levels held perfectly
            elif support_held or resistance_held:
                return 0.7  # One level held
            else:
                # Calculate how far price moved beyond levels
                support_break = max(0, (support - min_price) / support) if support > 0 else 0
                resistance_break = max(0, (max_price - resistance) / resistance) if resistance > 0 else 0
                max_break = max(support_break, resistance_break)
                
                return max(0.0, 1.0 - max_break * 2)  # Penalize based on break magnitude
                
        except Exception as e:
            self.print(f"Error evaluating price target accuracy: {e}")
            # Calculate from data instead of arbitrary 0.5
            try:
                if len(future_df) >= 3:
                    future_volatility = future_df['close'].pct_change().std() * 100
                    return min(future_volatility * 0.1, 0.6)  # Scale by volatility
            except:
                pass
            return 0.4  # Conservative neutral value when no data available
    
    def get_evaluation_summary(self) -> str:
        """Get a summary of prediction accuracy"""
        if not self.evaluation_history:
            return "No evaluations available"
        
        evaluations = [e for e in self.evaluation_history if e is not None]
        if not evaluations:
            return "No valid evaluations available"
        
        # Calculate averages
        avg_overall = np.mean([e.overall_accuracy for e in evaluations])
        avg_regime = np.mean([e.regime_accuracy for e in evaluations])
        avg_trend = np.mean([e.trend_accuracy for e in evaluations])
        avg_price_target = np.mean([e.price_target_accuracy for e in evaluations])
        
        # Calculate success rates
        high_accuracy_count = sum(1 for e in evaluations if e.overall_accuracy > 0.7)
        success_rate = high_accuracy_count / len(evaluations)
        summary = f"Prediction Accuracy Summary:\n"
        summary += f"- Total Predictions Evaluated: {len(evaluations)}\n"
        summary += f"- Overall Accuracy: {avg_overall:.3f}\n"
        summary += f"- Regime Accuracy: {avg_regime:.3f}\n"
        summary += f"- Trend Accuracy: {avg_trend:.3f}\n"
        summary += f"- Price Target Accuracy: {avg_price_target:.3f}\n"
        summary += f"- Success Rate (>70% accuracy): {success_rate:.1%}\n"
        summary += f"\nRecent Evaluations (Last 10):\n"
        # Show recent evaluations
        for i, eval_result in enumerate(evaluations[-10:]):
            summary += f"  {i+1:2d}. Overall: {eval_result.overall_accuracy:.3f} | "
            summary += f"Regime: {eval_result.regime_accuracy:.3f} | "
            summary += f"Trend: {eval_result.trend_accuracy:.3f} | "
            summary += f"Price: {eval_result.price_target_accuracy:.3f}\n"
        
        return summary
    
    
    def evaluate_historical_predictions(self, full_df: pd.DataFrame, evaluation_period: int = 20) -> List[PredictionEvaluation]:
        """Evaluate all historical predictions against actual future data"""
        evaluations = []
        
        # Need enough data for evaluation
        if len(full_df) < evaluation_period + self.lookback_size:  # 120 for initial indicators
            self.print("Not enough data for evaluation")
            return evaluations
        
        start_idx = self.lookback_size  # Start after we have enough data for indicators
        end_idx = len(full_df) - evaluation_period  # Leave enough future data for evaluation
        
        self.print(f"Evaluating predictions from index {start_idx} to {end_idx}")
        
        for i in range(start_idx, end_idx):
            if i % 100 == 0:  # Progress indicator
                self.print(f"Evaluating prediction {i-start_idx+1}/{end_idx-start_idx}")
            
            try:
                # Get historical data up to this point
                historical_df = full_df.iloc[:i+1]
                
                # Update client to provide only historical data
                if hasattr(self.client, 'df'):
                    self.client.df = historical_df
                
                # Make prediction
                prediction = self.predict()
                
                # Get future data for evaluation
                future_df = full_df.iloc[i+1:i+1+evaluation_period]
                
                # Evaluate prediction
                evaluation = self.evaluate_prediction(prediction, future_df)
                
                if evaluation:
                    evaluations.append(evaluation)
                    
            except Exception as e:
                self.print(f"Error evaluating prediction at index {i}: {e}")
                continue
        
        # Store evaluations
        self.evaluation_history.extend(evaluations)
        
        return evaluations
    