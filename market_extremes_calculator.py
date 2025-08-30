import numpy as np
import pandas as pd
from typing import Dict, List
import configparser
import sys
from core.enums import Candle
import datetime
import inspect
import traceback
import json
import os
from datetime import timedelta

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']

class MarketExtremesCalculator:
    """
    Calculates long-term market extremes for proper indicator normalization.
    Fetches 1 year of historical data and calculates percentiles for all indicators.
    """
    
    def __init__(self, client):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.fetch_historical_data = client.data_fetcher.fetch_historical_data
        self.extremes = {}
        self.lookback_days = 365  # 1 year
        self.timeframe = 3
        # Initialize counters for tracking normalization calls
        self.normalized_values = {}
        self.normalized_values_splashes = {}
        
        # Indicator parameters (same as prediction module)
        self.indicators_params = {
            'short': 20,
            'medium': 60,
            'long': 120,
            'macd_signal': 9
        }
        
        # Timeframe weights (same as prediction module)
        self.timeframe_weights = {
            'short': 0.5,
            'medium': 0.3,
            'long': 0.2
        }

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2025-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    def fetch_and_calculate_extremes(self, symbol: str = "BTC") -> Dict:
        """
        Fetch 1 year of historical data and calculate extremes for all indicators
        """
        import os
        import pandas as pd
        
        # Check if historical data file already exists
        filename = f"historical_3m_{symbol}_{self.lookback_days}d.csv"
        
        if os.path.exists(filename):
            # Check file size first (empty or very small files indicate corruption)
            file_size = os.path.getsize(filename)
            self.print(f"Found existing historical data file: {filename} ({file_size/1024/1024:.1f} MB)")
            
            if file_size < 1024:  # Less than 1KB indicates empty/corrupt file
                self.print(f"File is too small ({file_size} bytes), likely corrupt. Fetching fresh data...")
                df = self._fetch_fresh_data(symbol)
            else:
                try:
                    # Load from CSV file
                    df = pd.read_csv(filename)
                    
                    # Validate data quality before proceeding
                    if len(df) == 0:
                        raise ValueError("CSV file is empty")
                    
                    if 'timestamp' not in df.columns:
                        raise ValueError("CSV file missing timestamp column")
                    
                    df['timestamp'] = pd.to_datetime(df['timestamp'])
                    df.set_index('timestamp', inplace=True)
                    df = df.sort_index()  # Ensure oldest-first order
                    
                    self.print(f"Loaded {len(df)} candles from {filename}")
                    self.print(f"Date range: {df.index[0]} to {df.index[-1]}")
                    
                    # Validate we have enough data (at least 300 days worth)
                    data_span_days = (df.index[-1] - df.index[0]).days
                    if data_span_days < 300:
                        raise ValueError(f"Insufficient data span: {data_span_days} days (need at least 300)")
                    
                    # Check if data is fresh (last candle should be within 2 weeks)
                    from datetime import datetime, timedelta
                    last_candle_time = df.index[-1]
                    week_ago = datetime.now() - timedelta(weeks=1)
                    
                    if last_candle_time.replace(tzinfo=None) < week_ago:
                        self.print(f"Data is stale (last candle: {last_candle_time}). Fetching fresh data...")
                        df = self._fetch_fresh_data(symbol)
                    else:
                        self.print(f"Data is fresh (last candle: {last_candle_time})")
                        self.print(f"Data validation passed: {len(df)} candles, {data_span_days} days span")
                        
                except Exception as e:
                    traceback.print_exc()
                    self.print(f"Error loading or validating {filename}: {e}")
                    self.print("Falling back to fetching fresh data...")
                    df = self._fetch_fresh_data(symbol)
                

        else:
            self.print(f"No existing data file found. Fetching fresh data for {symbol}...")
            df = self._fetch_fresh_data(symbol)
        
        if df is None or len(df) < 1000:
            self.print("ERROR: Insufficient historical data")
            return {}
        
        # Store metadata about the data for validation
        self.data_start_date = df.index[0].isoformat()
        self.data_end_date = df.index[-1].isoformat()
        self.data_timespan_days = (df.index[-1] - df.index[0]).days
        
        self.print(f"Data metadata: {self.data_timespan_days} days span, from {self.data_start_date} to {self.data_end_date}")
        
        # Add technical indicators
        self._add_technical_indicators(df)
        self.print(f"Added technical indicators")
        
        # Calculate extremes for all indicators
        extremes = self._calculate_all_extremes(df)
        self.print(f"Calculated extremes for {len(extremes)} indicator groups")
        
        self.extremes = extremes
        self.print(f"Calculated extremes for {len(extremes)} indicator groups")
        
        return extremes
    
    def _fetch_fresh_data(self, symbol: str) -> pd.DataFrame:
        """Fetch fresh historical data and save to CSV"""
        self.print(f"Fetching 1 year of historical data for {symbol}...")
        
        # Fetch 1 year of 3-minute candles
        historical_candles = self.fetch_historical_data(
            symbol=symbol, 
            timeframe=self.timeframe, 
            days=self.lookback_days
        )
        
        if historical_candles is None:
            self.print("ERROR: No historical data received")
            return None
        
        # Handle different return types from data fetcher
        df = None
        try:
            import pandas as pd
            if isinstance(historical_candles, pd.DataFrame):
                # Direct DataFrame
                df = self._candles_to_dataframe_flexible(historical_candles)
                self.print(f"Received {len(df)} {self.timeframe}m candles (DataFrame)")
            elif isinstance(historical_candles, dict):
                # Mapping timeframe -> DataFrame; pick the first (we requested a single timeframe)
                if len(historical_candles) == 0:
                    self.print("ERROR: Empty data mapping received")
                    return None
                first_df = next(iter(historical_candles.values()))
                df = self._candles_to_dataframe_flexible(first_df)
                self.print(f"Received {len(df)} {self.timeframe}m candles (from mapping)")
            else:
                # Assume list-like of candles
                self.print(f"Received {len(historical_candles)} historical candles (list-like)")
                df = self._candles_to_dataframe_flexible(historical_candles)
        except Exception as e:
            traceback.print_exc()
            self.print(f"ERROR: Failed to process fetched historical data: {e}")
            return None
        
        if df is not None and len(df) > 0:
            # Save to CSV for future use
            filename = f"historical_3m_{symbol}_{self.lookback_days}d.csv"
            df.to_csv(filename)
            self.print(f"Saved {len(df)} candles to {filename}")
        
        return df
    
    def _candles_to_dataframe_flexible(self, candles) -> pd.DataFrame:
        """Convert candles to DataFrame - handles different input formats"""
        import pandas as pd
        
        if candles is None:
            return None
            
        # Directly handle DataFrame input
        if isinstance(candles, pd.DataFrame):
            df = candles.copy()
            # Ensure datetime index and proper sorting
            if not isinstance(df.index, pd.DatetimeIndex):
                if 'timestamp' in df.columns:
                    # Attempt to parse timestamps (in ms if numeric)
                    df['timestamp'] = pd.to_datetime(pd.to_numeric(df['timestamp'], errors='ignore'), unit='ms', errors='ignore')
                    df.set_index('timestamp', inplace=True)
            df = df.sort_index()
            return df
        
        # If we received a mapping (e.g., timeframe -> DataFrame), pick first and recurse
        if isinstance(candles, dict):
            if len(candles) == 0:
                return None
            first_value = next(iter(candles.values()))
            return self._candles_to_dataframe_flexible(first_value)
        
        # Sequence-like inputs
        if hasattr(candles, '__len__') and len(candles) == 0:
            return None
        
        # Check what type of data we received
        first_item = candles[0]
        
        if hasattr(first_item, 'timestamp'):
            # It's a Candle object
            return self._candles_to_dataframe(candles)
        elif isinstance(first_item, dict):
            # It's dictionary data
            df = pd.DataFrame(candles)
            if 'timestamp' in df.columns:
                df['timestamp'] = pd.to_datetime(pd.to_numeric(df['timestamp']), unit='ms')
                df.set_index('timestamp', inplace=True)
                df = df.sort_index()
            return df
        elif isinstance(first_item, (list, tuple)):
            # It's array/list data - assume format: [timestamp, open, high, low, close, volume]
            data = []
            for item in candles:
                if len(item) >= 6:
                    data.append({
                        'timestamp': item[0],
                        'open': float(item[1]),
                        'high': float(item[2]),
                        'low': float(item[3]),
                        'close': float(item[4]),
                        'volume': float(item[5]) if len(item) > 5 else 0,
                        'volume_coin': float(item[6]) if len(item) > 6 else 0,
                        'volume_usd': float(item[7]) if len(item) > 7 else 0
                    })
            
            df = pd.DataFrame(data)
            if 'timestamp' in df.columns:
                df['timestamp'] = pd.to_datetime(pd.to_numeric(df['timestamp']), unit='ms')
                df.set_index('timestamp', inplace=True)
                df = df.sort_index()
            return df
        else:
            self.print(f"ERROR: Unknown data format. First item type: {type(first_item)}")
            self.print(f"First item: {first_item}")
            return None
    
    def _candles_to_dataframe(self, candles: List[Candle]) -> pd.DataFrame:
        """Convert candles to DataFrame (same logic as prediction module)"""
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
        
        # Handle timestamp conversion
        if isinstance(df['timestamp'].iloc[0], (pd.Timestamp, datetime.datetime)):
            df['timestamp'] = pd.to_datetime(df['timestamp'])
        else:
            df['timestamp'] = pd.to_datetime(pd.to_numeric(df['timestamp']), unit='ms')
        
        df.set_index('timestamp', inplace=True)
        df = df.sort_index()  # Ensure oldest-first order
        
        return df
    
    def _add_technical_indicators(self, df: pd.DataFrame):
        """Add technical indicators (same logic as prediction module)"""
        short_window = self.indicators_params['short']
        medium_window = self.indicators_params['medium']
        long_window = self.indicators_params['long']
        macd_signal_window = self.indicators_params['macd_signal']

        # Simple moving averages
        df['sma_short'] = df['close'].rolling(window=short_window).mean()
        df['sma_medium'] = df['close'].rolling(window=medium_window).mean()
        df['sma_long'] = df['close'].rolling(window=long_window).mean()
        
        # Exponential moving averages
        df['ema_short'] = df['close'].ewm(span=short_window).mean()
        df['ema_medium'] = df['close'].ewm(span=medium_window).mean()
        df['ema_long'] = df['close'].ewm(span=long_window).mean()
        
        # MACD
        df['macd'] = df['ema_medium'] - df['ema_long']
        df['macd_signal'] = df['macd'].ewm(span=macd_signal_window).mean()
        df['macd_histogram'] = df['macd'] - df['macd_signal']
        
        # RSI for all timeframes
        delta = df['close'].diff()
        gain_short = (delta.where(delta > 0, 0)).rolling(window=short_window).mean()
        loss_short = (-delta.where(delta < 0, 0)).rolling(window=short_window).mean()
        rs_short = gain_short / loss_short
        df['rsi_short'] = 100 - (100 / (1 + rs_short))
        
        gain_medium = (delta.where(delta > 0, 0)).rolling(window=medium_window).mean()
        loss_medium = (-delta.where(delta < 0, 0)).rolling(window=medium_window).mean()
        rs_medium = gain_medium / loss_medium
        df['rsi_medium'] = 100 - (100 / (1 + rs_medium))
        
        gain_long = (delta.where(delta > 0, 0)).rolling(window=long_window).mean()
        loss_long = (-delta.where(delta < 0, 0)).rolling(window=long_window).mean()
        rs_long = gain_long / loss_long
        df['rsi_long'] = 100 - (100 / (1 + rs_long))
        
        # ATR for all timeframes
        high_low = df['high'] - df['low']
        high_close = np.abs(df['high'] - df['close'].shift(1))
        low_close = np.abs(df['low'] - df['close'].shift(1))
        true_range = np.maximum(high_low, np.maximum(high_close, low_close))
        df['atr_short'] = true_range.rolling(window=short_window).mean()
        df['atr_medium'] = true_range.rolling(window=medium_window).mean()
        df['atr_long'] = true_range.rolling(window=long_window).mean()
        
        # Volume ratios
        df['volume_sma_short'] = df['volume_usd'].rolling(window=short_window).mean()
        df['volume_sma_medium'] = df['volume_usd'].rolling(window=medium_window).mean()
        df['volume_sma_long'] = df['volume_usd'].rolling(window=long_window).mean()
        df['volume_ratio_short'] = df['volume_usd'] / df['volume_sma_short']
        df['volume_ratio_medium'] = df['volume_usd'] / df['volume_sma_medium']
        df['volume_ratio_long'] = df['volume_usd'] / df['volume_sma_long']
        
        # Momentum and ROC
        df['momentum_short'] = df['close'] - df['close'].shift(short_window)
        df['momentum_medium'] = df['close'] - df['close'].shift(medium_window)
        df['momentum_long'] = df['close'] - df['close'].shift(long_window)
        df['roc_short'] = (df['close'] - df['close'].shift(short_window)) / df['close'].shift(short_window)
        df['roc_medium'] = (df['close'] - df['close'].shift(medium_window)) / df['close'].shift(medium_window)
        df['roc_long'] = (df['close'] - df['close'].shift(long_window)) / df['close'].shift(long_window)
        
        # Fill NaN values
        df = df.bfill()
    
    def _calculate_all_extremes(self, df: pd.DataFrame) -> Dict:
        """Calculate extremes for all indicators used in normalization"""
        extremes = {}
        
        # Skip initial rows that don't have all indicators calculated
        valid_df = df.iloc[self.indicators_params['long']:].copy()
        
        if len(valid_df) < 1000:  # Need substantial data
            self.print(f"WARNING: Only {len(valid_df)} valid rows for extremes calculation")
        
        # 1. ROC Extremes (Rate of Change)
        extremes['roc'] = self._calculate_indicator_extremes(valid_df, [
            'roc_short', 'roc_medium', 'roc_long'
        ])
        
        # 2. Momentum Extremes
        extremes['momentum'] = self._calculate_indicator_extremes(valid_df, [
            'momentum_short', 'momentum_medium', 'momentum_long'
        ])
        
        # 3. Volume Factor Extremes (volume_ratio - 1)
        volume_factor_short = (valid_df['volume_ratio_short'] - 1).fillna(0)
        volume_factor_medium = (valid_df['volume_ratio_medium'] - 1).fillna(0)
        volume_factor_long = (valid_df['volume_ratio_long'] - 1).fillna(0)
        
        extremes['volume_factor'] = {
            'short': self._get_percentiles(volume_factor_short),
            'medium': self._get_percentiles(volume_factor_medium),
            'long': self._get_percentiles(volume_factor_long),
            'weighted': self._get_percentiles(
                volume_factor_short * self.timeframe_weights['short'] +
                volume_factor_medium * self.timeframe_weights['medium'] +
                volume_factor_long * self.timeframe_weights['long']
            )
        }
        
        # 4. Price Acceleration Extremes (calculated on the fly)
        accelerations_short = []
        accelerations_medium = []
        accelerations_long = []
        
        for i in range(self.indicators_params['long'] * 3, len(valid_df)):
            # Calculate accelerations for this point
            short_window = self.indicators_params['short'] * 3
            medium_window = self.indicators_params['medium'] * 3
            long_window = self.indicators_params['long'] * 3
            
            # Short acceleration
            start_idx = max(0, i - short_window + 1)
            prices = valid_df['close'].iloc[start_idx:i+1]
            if len(prices) >= 3:
                x = np.arange(len(prices))
                acc = np.polyfit(x, prices.values, 2)[0] * 2
                accelerations_short.append(acc)
            
            # Medium acceleration
            start_idx = max(0, i - medium_window + 1)
            prices = valid_df['close'].iloc[start_idx:i+1]
            if len(prices) >= 3:
                x = np.arange(len(prices))
                acc = np.polyfit(x, prices.values, 2)[0] * 2
                accelerations_medium.append(acc)
            
            # Long acceleration
            start_idx = max(0, i - long_window + 1)
            prices = valid_df['close'].iloc[start_idx:i+1]
            if len(prices) >= 3:
                x = np.arange(len(prices))
                acc = np.polyfit(x, prices.values, 2)[0] * 2
                accelerations_long.append(acc)
        
        extremes['acceleration'] = {
            'short': self._get_percentiles(pd.Series(accelerations_short)),
            'medium': self._get_percentiles(pd.Series(accelerations_medium)),
            'long': self._get_percentiles(pd.Series(accelerations_long)),
        }
        
        # Calculate weighted acceleration extremes
        if accelerations_short and accelerations_medium and accelerations_long:
            min_len = min(len(accelerations_short), len(accelerations_medium), len(accelerations_long))
            weighted_acc = (
                pd.Series(accelerations_short[:min_len]) * self.timeframe_weights['short'] +
                pd.Series(accelerations_medium[:min_len]) * self.timeframe_weights['medium'] +
                pd.Series(accelerations_long[:min_len]) * self.timeframe_weights['long']
            )
            extremes['acceleration']['weighted'] = self._get_percentiles(weighted_acc)
        
        # 5. MACD Components Extremes
        macd_hist_trends = []
        macd_momentums = []
        
        for i in range(self.indicators_params['macd_signal'] * 2, len(valid_df)):
            # MACD histogram trend
            start_idx = i - self.indicators_params['macd_signal'] + 1
            hist_trend = valid_df['macd_histogram'].iloc[start_idx:i+1].diff().mean()
            if not pd.isna(hist_trend):
                macd_hist_trends.append(hist_trend)
            
            # MACD momentum
            momentum_window = self.indicators_params['macd_signal'] * 2
            if i >= momentum_window:
                macd_current = valid_df['macd'].iloc[i]
                macd_shifted = valid_df['macd'].iloc[i - momentum_window]
                if abs(macd_shifted) > 0:
                    momentum = (macd_current - macd_shifted) / abs(macd_shifted)
                    macd_momentums.append(momentum)
        
        extremes['macd'] = {
            'histogram_trend': self._get_percentiles(pd.Series(macd_hist_trends)),
            'momentum': self._get_percentiles(pd.Series(macd_momentums))
        }
        
        # 6. RSI Level Extremes (RSI - 50)
        rsi_levels_short = (valid_df['rsi_short'] - 50).fillna(0)
        rsi_levels_medium = (valid_df['rsi_medium'] - 50).fillna(0)
        rsi_levels_long = (valid_df['rsi_long'] - 50).fillna(0)
        
        weighted_rsi_levels = (
            rsi_levels_short * self.timeframe_weights['short'] +
            rsi_levels_medium * self.timeframe_weights['medium'] +
            rsi_levels_long * self.timeframe_weights['long']
        )
        
        extremes['rsi_level'] = {
            'short': self._get_percentiles(rsi_levels_short),
            'medium': self._get_percentiles(rsi_levels_medium),
            'long': self._get_percentiles(rsi_levels_long),
            'weighted': self._get_percentiles(weighted_rsi_levels)
        }
        
        # 7. Price vs SMA Extremes
        price_vs_sma_short = ((valid_df['close'] - valid_df['sma_short']) / valid_df['sma_short']).fillna(0)
        price_vs_sma_medium = ((valid_df['close'] - valid_df['sma_medium']) / valid_df['sma_medium']).fillna(0)
        price_vs_sma_long = ((valid_df['close'] - valid_df['sma_long']) / valid_df['sma_long']).fillna(0)
        
        extremes['price_vs_sma'] = self._calculate_indicator_extremes(valid_df, [
            'sma_short', 'sma_medium', 'sma_long'
        ], price_vs=True)
        
        # Print summary
        self._print_extremes_summary(extremes)
        
        return extremes
    
    def _calculate_indicator_extremes(self, df: pd.DataFrame, columns: List[str], price_vs: bool = False) -> Dict:
        """Calculate extremes for a group of related indicators"""
        extremes = {}
        
        for col in columns:
            if col in df.columns:
                if price_vs:
                    # Special case for price vs SMA
                    timeframe = col.split('_')[-1]  # Extract timeframe (short/medium/long)
                    values = (df['close'] - df[col]) / df[col]
                    extremes[timeframe] = self._get_percentiles(values.fillna(0))
                else:
                    timeframe = col.split('_')[-1]  # Extract timeframe (short/medium/long)
                    extremes[timeframe] = self._get_percentiles(df[col].fillna(0))
        
        # Calculate weighted extremes if we have all timeframes
        if 'short' in extremes and 'medium' in extremes and 'long' in extremes:
            if price_vs:
                weighted_values = (
                    ((df['close'] - df[columns[0]]) / df[columns[0]]) * self.timeframe_weights['short'] +
                    ((df['close'] - df[columns[1]]) / df[columns[1]]) * self.timeframe_weights['medium'] +
                    ((df['close'] - df[columns[2]]) / df[columns[2]]) * self.timeframe_weights['long']
                ).fillna(0)
            else:
                weighted_values = (
                    df[columns[0]] * self.timeframe_weights['short'] +
                    df[columns[1]] * self.timeframe_weights['medium'] +
                    df[columns[2]] * self.timeframe_weights['long']
                ).fillna(0)
            
            extremes['weighted'] = self._get_percentiles(weighted_values)
        
        return extremes
    
    def _get_percentiles(self, series: pd.Series) -> Dict:
        """Calculate key percentiles for normalization"""
        clean_series = series.dropna()
        if len(clean_series) == 0:
            return {'min': 0, 'max': 0, 'p1': 0, 'p5': 0, 'p25': 0, 'p50': 0, 'p75': 0, 'p95': 0, 'p99': 0, 'mean': 0, 'std': 0}
        
        percentiles = clean_series.quantile([0.01, 0.05, 0.25, 0.5, 0.75, 0.95, 0.99])
        
        return {
            'min': float(clean_series.min()),
            'max': float(clean_series.max()),
            'p1': float(percentiles[0.01]),
            'p5': float(percentiles[0.05]),
            'p25': float(percentiles[0.25]),
            'p50': float(percentiles[0.5]),
            'p75': float(percentiles[0.75]),
            'p95': float(percentiles[0.95]),
            'p99': float(percentiles[0.99]),
            'mean': float(clean_series.mean()),
            'std': float(clean_series.std())
        }
    
    def _print_extremes_summary(self, extremes: Dict):
        """Print summary of calculated extremes"""
        self.print("=== MARKET EXTREMES SUMMARY ===")
        
        for indicator_group, data in extremes.items():
            self.print(f"\n{indicator_group.upper()}:")
            
            if isinstance(data, dict) and 'weighted' in data:
                weighted = data['weighted']
                self.print(f"  Weighted Range: [{weighted['p1']:.6f}, {weighted['p99']:.6f}]")
                self.print(f"  Weighted Mean±Std: {weighted['mean']:.6f} ± {weighted['std']:.6f}")
            
            # Show individual timeframe ranges for key indicators
            if indicator_group in ['roc', 'momentum', 'volume_factor']:
                for timeframe in ['short', 'medium', 'long']:
                    if timeframe in data:
                        tf_data = data[timeframe]
                        self.print(f"  {timeframe}: [{tf_data['p5']:.6f}, {tf_data['p95']:.6f}]")
    
    def normalize_value(self, value: float, indicator_group: str, timeframe: str = 'weighted', method: str = 'directional') -> float:
        """
        Normalize a value using long-term extremes to meaningful ranges
        
        Args:
            value: Value to normalize
            indicator_group: Group name (roc, momentum, volume_factor, etc.)
            timeframe: Timeframe (short, medium, long, weighted)
            method: Normalization method:
                - 'directional': Maps to -1:1 for trend indicators (ROC, momentum, acceleration, price_vs_sma, rsi_level)
                - 'strength': Maps to 0:1 for strength indicators (volume_factor)
                - 'tanh_scaled': Uses tanh for smooth -1:1 mapping
        """
        # Initialize counters if not exists
        if indicator_group not in self.normalized_values:
            self.normalized_values[indicator_group] = 0
        if indicator_group not in self.normalized_values_splashes:
            self.normalized_values_splashes[indicator_group] = 0
            
        self.normalized_values[indicator_group] += 1
        if indicator_group not in self.extremes:
            return value
        
        if timeframe not in self.extremes[indicator_group]:
            timeframe = 'weighted'  # Fallback to weighted
        
        if timeframe not in self.extremes[indicator_group]:
            return value  # No normalization data available
        
        extremes = self.extremes[indicator_group][timeframe]
        
        # Determine if this is a directional or strength indicator
        directional_indicators = ['roc', 'momentum', 'acceleration', 'price_vs_sma', 'rsi_level']
        strength_indicators = ['volume_factor']
        
        if method == 'directional' or indicator_group in directional_indicators:
            # Map to -1:1 range using 5th-95th percentiles to avoid outliers
            p5 = extremes['p5']
            p95 = extremes['p95']
            
            if p95 > p5:
                # Normalize to -1:1 range but DON'T clip - preserve full strength
                normalized = 2 * (value - p5) / (p95 - p5) - 1
                # Log extreme values but don't clip them
                # if abs(normalized) > 1.5:
                #     self.normalized_values_splashes[indicator_group] += 1
                #     self.print(f"STRONG {indicator_group}: value {value:.6f} -> {normalized:.3f} (exceeds normal range)")
                #     self.print(f"Splashes: {self.normalized_values_splashes[indicator_group]} of  total{self.normalized_values[indicator_group]}")
                #     # Debug super extreme values
                #     if abs(normalized) > 10.0:
                #         self.print(f"🚨 SUPER EXTREME {indicator_group}: {value:.6f} -> {normalized:.3f}")
                #         self.print(f"   p5={extremes['p5']:.6f}, p95={extremes['p95']:.6f}, range={extremes['p95']-extremes['p5']:.6f}")
                #         self.print(f"   This may indicate corrupted data or flash crash events")
                return normalized  # Return unclamped value to preserve real strength
            else:
                return 0.0
                
        elif method == 'strength' or indicator_group in strength_indicators:
            # Map to 0:1 range for strength indicators
            p1 = extremes['p1']
            p99 = extremes['p99']
            
            if p99 > p1:
                # Normalize to 0:1 range but DON'T clip - preserve full strength
                normalized = (value - p1) / (p99 - p1)
                # Log extreme values but don't clip them
                # if normalized > 1.5 or normalized < -0.5:
                #     self.print(f"STRONG {indicator_group}: value {value:.6f} -> {normalized:.3f} (exceeds normal range)")
                #     self.print(f"Splashes: {self.normalized_values_splashes[indicator_group]} of  total{self.normalized_values[indicator_group]}")
                #     # Debug super extreme values
                #     if normalized > 5.0 or normalized < -2.0:
                #         self.print(f"🚨 SUPER EXTREME {indicator_group}: {value:.6f} -> {normalized:.3f}")
                #         self.print(f"   p1={extremes['p1']:.6f}, p99={extremes['p99']:.6f}, range={extremes['p99']-extremes['p1']:.6f}")
                #         self.print(f"   This may indicate corrupted data or massive volume events")
                return normalized  # Return unclamped value to preserve real strength
            else:
                return 0.5
                
        elif method == 'tanh_scaled':
            # Use tanh for smooth sigmoid-like mapping to -1:1
            import math
            # Scale by standard deviation to get reasonable tanh input
            if extremes['std'] > 0:
                scaled_value = (value - extremes['mean']) / (extremes['std'] * 2)  # Divide by 2*std for gentler curve
                return math.tanh(scaled_value)
            else:
                return 0.0
                
        elif method == 'percentile_rank':
            # Map to 0-1 based on percentile ranking
            if value <= extremes['p1']:
                return 0.0
            elif value >= extremes['p99']:
                return 1.0
            else:
                # Linear interpolation between percentiles
                total_range = extremes['p99'] - extremes['p1']
                if total_range > 0:
                    return (value - extremes['p1']) / total_range
                else:
                    return 0.5
        
        return value
    
    def get_extremes_for_indicator(self, indicator_group: str, timeframe: str = 'weighted') -> Dict:
        """Get extremes data for a specific indicator and timeframe"""
        if indicator_group in self.extremes and timeframe in self.extremes[indicator_group]:
            return self.extremes[indicator_group][timeframe]
        return {}
    
    def save_extremes_to_file(self, filepath: str = "market_extremes.json"):
        """Save calculated extremes to JSON file for persistence"""
        import json
        
        # Add metadata about the data used for extremes calculation
        extremes_with_metadata = {
            'metadata': {
                'calculation_date': datetime.datetime.now().isoformat(),
                'data_start_date': getattr(self, 'data_start_date', None),
                'data_end_date': getattr(self, 'data_end_date', None),
                'data_timespan_days': getattr(self, 'data_timespan_days', None),
                'lookback_days': self.lookback_days
            },
            'extremes': self.extremes
        }
        
        with open(filepath, 'w') as f:
            json.dump(extremes_with_metadata, f, indent=2)
        self.print(f"Extremes with metadata saved to {filepath}")
    
    def load_extremes_from_file(self, filepath: str = "market_extremes.json") -> bool:
        """Load extremes from JSON file and validate data quality"""
        
        try:
            if not os.path.exists(filepath):
                self.print(f"No extremes file found at {filepath}")
                return False
                
            with open(filepath, 'r') as f:
                data = json.load(f)
            
            # Handle both old format (direct extremes) and new format (with metadata)
            if 'metadata' in data and 'extremes' in data:
                metadata = data['metadata']
                extremes_data = data['extremes']
                
                # Validate data timespan (must be > 1 year)
                data_timespan_days = metadata.get('data_timespan_days')
                if data_timespan_days is None or data_timespan_days < 365:
                    self.print(f"WARNING: Extremes data timespan ({data_timespan_days} days) is less than 1 year")
                    return False
                
                # Validate data recency (last record must be < 1 week old)
                data_end_date_str = metadata.get('data_end_date')
                if data_end_date_str:
                    try:
                        data_end_date = datetime.datetime.fromisoformat(data_end_date_str.replace('Z', '+00:00'))
                        days_old = (datetime.datetime.now() - data_end_date.replace(tzinfo=None)).days
                        if days_old > 7:
                            self.print(f"WARNING: Extremes data is {days_old} days old (last record: {data_end_date_str})")
                            return False
                    except (ValueError, TypeError) as e:
                        self.print(f"WARNING: Could not parse data end date: {e}")
                        return False
                
                self.extremes = extremes_data
                self.print(f"Valid extremes loaded: {data_timespan_days} days span, {days_old} days old")
                
            else:
                # Old format - assume invalid since we can't verify timespan/recency
                self.print(f"WARNING: Old extremes format detected, cannot verify data quality")
                return False
            
            # Validate that we have the required extremes
            required_groups = ['roc', 'momentum', 'volume_factor', 'acceleration', 'rsi_level', 'price_vs_sma']
            missing_groups = [group for group in required_groups if group not in self.extremes]
            
            if missing_groups:
                self.print(f"WARNING: Missing extremes for: {missing_groups}")
                return False
                
            return True
            
        except FileNotFoundError:
            traceback.print_exc()
            self.print(f"No extremes file found at {filepath}")
            return False
        except Exception as e:
            traceback.print_exc()
            self.print(f"Error loading extremes: {e}")
            return False