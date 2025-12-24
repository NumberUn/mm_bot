import numpy as np
import pandas as pd
from typing import Dict, List
import configparser
import sys
from core.enums import Candle, timeframes
import inspect
import traceback
import json
import os
from datetime import datetime, timedelta

from core.enums import timeframe_weights, indicators_params 

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']

class MarketExtremesCalculator:
    """
    Calculates long-term market extremes for proper indicator normalization.
    Fetches 1 year of historical data and calculates percentiles for all indicators.
    """
    data_timespan = {'1s': 14,
                    '1m': 365,
                    '3m': 365,
                    '5m': 365,
                    '15m': 365,
                    '30m': 365,
                    '1H': 365,
                    '2H': 365,
                    '4H': 365,
                    '8H': 365,
                    '12H': 365,
                    '1D': 365}
    def __init__(self, client):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.fetch_historical_data = client.data_fetcher.fetch_historical_data
        self.extremes = {}
        self.coin = settings['COIN']
        self.timeframe = int(config['SETTINGS']['TIMEFRAME'])
        self.lookback_days = self.data_timespan[timeframes[self.timeframe]]  # 1 year
        self.sec_candle_multiplier = int(settings['SEC_CANDLE_MULTIPLIER'])
        # Initialize counters for tracking normalization calls
        self.normalized_values = {}
        self.normalized_values_splashes = {}
        
        # Indicator parameters (same as prediction module)
        self.indicators_params = indicators_params.copy()
        if self.timeframe == 0:
            self.indicators_params['short'] *= self.sec_candle_multiplier
            self.indicators_params['medium'] *= self.sec_candle_multiplier
            self.indicators_params['long'] *= self.sec_candle_multiplier
            self.indicators_params['macd_signal'] *= self.sec_candle_multiplier
        
        # Timeframe weights (same as prediction module)
        self.timeframe_weights = timeframe_weights

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.now()).split('2025-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    def fetch_and_calculate_extremes(self, dataframe: pd.DataFrame = pd.DataFrame()) -> Dict:
        """
        Fetch 1 year of historical data and calculate extremes for all indicators
        """
        # # Check if historical data file already exists
        # filename = f"historical_{timeframe}_{symbol}_{self.lookback_days}d.csv"
        
        # if os.path.exists(filename):
        #     # Check file size first (empty or very small files indicate corruption)
        #     file_size = os.path.getsize(filename)
        #     self.print(f"Found existing historical data file: {filename} ({file_size/1024/1024:.1f} MB)")
            
        #     if file_size < 1024:  # Less than 1KB indicates empty/corrupt file
        #         self.print(f"File is too small ({file_size} bytes), likely corrupt. Fetching fresh data...")
        #         df = self._fetch_fresh_data(symbol)
        #     else:
        #         try:
        #             # Load from CSV file
        #             df = pd.read_csv(filename)
                    
        #             # Validate data quality before proceeding
        #             if len(df) == 0:
        #                 raise ValueError("CSV file is empty")
                    
        #             if 'timestamp' not in df.columns:
        #                 raise ValueError("CSV file missing timestamp column")
                    
        #             df['timestamp'] = pd.to_datetime(df['timestamp'])
        #             df.set_index('timestamp', inplace=True)
        #             df = df.sort_index()  # Ensure oldest-first order
                    
        #             self.print(f"Loaded {len(df)} candles from {filename}")
        #             self.print(f"Date range: {df.index[0]} to {df.index[-1]}")
                    
        #             # Validate we have enough data (at least 300 days worth)
        #             data_span_days = (df.index[-1] - df.index[0]).days
        #             if data_span_days < self.lookback_days:
        #                 raise ValueError(f"Insufficient data span: {data_span_days} days (need at least 300)")
                    
        #             # Check if data is fresh (last candle should be within 2 weeks)
        #             last_candle_time = df.index[-1]
        #             lookback = datetime.now() - timedelta(days=30)
                    
        #             # if last_candle_time.replace(tzinfo=None) < lookback:
        #             #     self.print(f"Data is stale (last candle: {last_candle_time}). Fetching fresh data...")
        #             #     df = self._fetch_fresh_data(symbol)
        #             # else:
        #                 # self.print(f"Data is fresh (last candle: {last_candle_time})")
        #                 # self.print(f"Data validation passed: {len(df)} candles, {data_span_days} days span")
        #                 #TODO: Uncomment this when we have a way to refresh the data
        #         except Exception as e:
        #             traceback.print_exc()
        #             self.print(f"Error loading or validating {filename}: {e}")
        #             self.print("Falling back to fetching fresh data...")
        #             df = self._fetch_fresh_data(symbol)
                

        # else:
        #     self.print(f"No existing data file found. Fetching fresh data for {symbol}...")
        #     df = self._fetch_fresh_data(symbol)
        
        # if df is None or len(df) < 1000:
        #     self.print("ERROR: Insufficient historical data")
        #     return {}
        
        # # Store metadata about the data for validation
        # self.data_start_date = df.index[0].isoformat()
        # self.data_end_date = df.index[-1].isoformat()
        # self.data_timespan_days = (df.index[-1] - df.index[0]).days
        
        # self.print(f"Data metadata: {self.data_timespan_days} days span, from {self.data_start_date} to {self.data_end_date}")
        
        # # Optional downsampling for 1s timeframe to speed up extremes calculation
        # # Use stride from config if provided
        # # if self.timeframe == 0:
        # #     try:
        # #         stride = int(settings.get('EXTREMES_STRIDE', 10))
        # #     except Exception:
        # #         stride = 10
        # #     df_work = df.iloc[::stride].copy()
        # # else:
        # df_work = df

        # # Downcast numeric columns to float32 to reduce memory and improve speed
        # for col in ['open', 'high', 'low', 'close', 'volume', 'volume_coin', 'volume_usd']:
        #     if col in df_work.columns:
        #         try:
        #             df_work[col] = df_work[col].astype('float32')
        #         except Exception:
        #             pass

        # Adjust indicator windows if 1s timeframe with stride to keep time horizons consistent
        original_params = dict(self.indicators_params)
        # if self.timeframe == 0:
        #     # 1s base multiplier is 180 (to emulate 3m). With stride > 1, scale down windows.
        #     try:
        #         stride = int(settings.get('EXTREMES_STRIDE', 10))
        #     except Exception:
        #         stride = 10
        #     effective_mult = max(1, int(round(180 / max(1, stride))))
        #     self.indicators_params = {
        #         'short': 20 * effective_mult,
        #         'medium': 60 * effective_mult,
        #         'long': 120 * effective_mult,
        #         'macd_signal': 9 * effective_mult
        #     }

        # Add technical indicators on the working frame
        # self._add_technical_indicators(df_work)
        # self.print(f"Added technical indicators")
        sec_needed = self.data_timespan[timeframes[self.timeframe]] * 86400
        if len(dataframe) < sec_needed:
            self.print(f"Not enough data to calculate extremes. Need {sec_needed} seconds, got {len(dataframe)}")
            return None
        # Calculate extremes for all indicators
        extremes = self._calculate_all_extremes(dataframe)
        self.print(f"Calculated extremes for {len(extremes)} indicator groups")
        
        self.extremes = extremes
        self.print(f"Calculated extremes for {len(extremes)} indicator groups")
        
        # Restore original params for any subsequent usage
        self.indicators_params = original_params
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
                self.print(f"Received {len(df)} {timeframes[self.timeframe]} candles (DataFrame)")
            elif isinstance(historical_candles, dict):
                # Mapping timeframe -> DataFrame; pick the first (we requested a single timeframe)
                if len(historical_candles) == 0:
                    self.print("ERROR: Empty data mapping received")
                    return None
                first_df = next(iter(historical_candles.values()))
                df = self._candles_to_dataframe_flexible(first_df)
                self.print(f"Received {len(df)} {timeframes[self.timeframe]} candles (from mapping)")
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
            filename = f"historical_{timeframes[self.timeframe]}_{symbol}_{self.lookback_days}d.csv"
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
        if isinstance(df['timestamp'].iloc[0], (pd.Timestamp, datetime)):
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
        
        # 4. Price Acceleration Extremes (vectorized second derivative of smoothed price)
        def _vec_acc(series: pd.Series, window: int) -> pd.Series:
            if window < 3:
                window = 3
            smoothed = series.rolling(window, min_periods=window).mean()
            g1 = np.gradient(smoothed.to_numpy(), edge_order=1)
            g2 = np.gradient(g1, edge_order=1)
            return pd.Series(g2, index=series.index)

        short_window = self.indicators_params['short'] * 3
        medium_window = self.indicators_params['medium'] * 3
        long_window = self.indicators_params['long'] * 3

        acc_short = _vec_acc(valid_df['close'], short_window)
        acc_medium = _vec_acc(valid_df['close'], medium_window)
        acc_long = _vec_acc(valid_df['close'], long_window)

        extremes['acceleration'] = {
            'short': self._get_percentiles(acc_short.dropna()),
            'medium': self._get_percentiles(acc_medium.dropna()),
            'long': self._get_percentiles(acc_long.dropna()),
        }
        weighted_acc = (
            acc_short.fillna(0) * self.timeframe_weights['short'] +
            acc_medium.fillna(0) * self.timeframe_weights['medium'] +
            acc_long.fillna(0) * self.timeframe_weights['long']
        )
        extremes['acceleration']['weighted'] = self._get_percentiles(weighted_acc.dropna())
        
        # 5. MACD Components Extremes (vectorized)
        macd_signal_window = self.indicators_params['macd_signal']
        mwin = macd_signal_window * 2
        valid_df['macd_hist_trend'] = valid_df['macd_histogram'].diff().rolling(macd_signal_window).mean()
        shifted = valid_df['macd'].shift(mwin)
        macd_momentum = (valid_df['macd'] - shifted).div(shifted.abs())
        macd_momentum = macd_momentum.replace([np.inf, -np.inf], np.nan).fillna(0)

        extremes['macd'] = {
            'histogram_trend': self._get_percentiles(valid_df['macd_hist_trend'].dropna()),
            'momentum': self._get_percentiles(macd_momentum.dropna())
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
        # price_vs_sma_short = ((valid_df['close'] - valid_df['sma_short']) / valid_df['sma_short']).fillna(0)
        # price_vs_sma_medium = ((valid_df['close'] - valid_df['sma_medium']) / valid_df['sma_medium']).fillna(0)
        # price_vs_sma_long = ((valid_df['close'] - valid_df['sma_long']) / valid_df['sma_long']).fillna(0)
        
        extremes['price_vs_sma'] = self._calculate_indicator_extremes(valid_df, [
            'sma_short', 'sma_medium', 'sma_long'
        ], price_vs=True)
        
        extremes['extreme_high'] = valid_df['close'].max()
        extremes['extreme_low'] = valid_df['close'].min()
        extremes['start_price'] = valid_df['close'].iloc[0]

        # Global trend (based on latest row vs long-term extremes)
        trend = self.get_global_trend(extremes)
        extremes['global_trend'] = trend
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

    def _directional_normalize_from_extremes(self, value: float, ex: Dict) -> float:
        """Map value to an (unclipped) directional score using p5/p95."""
        try:
            p5 = float(ex.get('p5', 0.0))
            p95 = float(ex.get('p95', 0.0))
            if p95 <= p5:
                return 0.0
            return 2.0 * (float(value) - p5) / (p95 - p5) - 1.0
        except Exception:
            return 0.0

    def get_global_trend(self, extremes: Dict = None) -> float:
        """
        Return a single global trend score in **[-1, 1]** computed from `extremes` only.

        This is a *long-horizon bias* score, not a "what's happening right now" score:
        - It does NOT look at the latest candle/row.
        - It uses ONLY the `weighted` distribution summary stats inside `extremes`.

        How it's computed (method):
        - For each directional indicator group with a `weighted` entry, take:
            - μ = weighted mean
            - σ = weighted std
          (Both are already precomputed inside `extremes[group]['weighted']`.)
        - Convert to a dimensionless bias: z = μ / (σ + eps)
        - Squash into [-1, 1]: s = tanh(z / k)
            - k controls saturation (roughly: how many σ until "strong trend")
        - Combine component scores via weighted average; clip to [-1, 1].

        Intuition:
        - If ROC/momentum/price-vs-SMA/etc have negative means relative to their variability,
          the score trends toward -1 (bearish bias).
        - If they have positive means, it trends toward +1 (bullish bias).
        """
        ex_all = extremes if extremes is not None else self.extremes
        if not isinstance(ex_all, dict) or len(ex_all) == 0:
            return 0.0

        def _safe_float(v, default=0.0) -> float:
            try:
                if v is None or (isinstance(v, float) and np.isnan(v)):
                    return float(default)
                return float(v)
            except Exception:
                return float(default)

        def _get_mu_sigma(group: str):
            g = ex_all.get(group)
            if not isinstance(g, dict):
                return None
            w = g.get('weighted')
            if not isinstance(w, dict):
                return None
            # Per your requirement: only use weighted distribution summaries (mean/std)
            mu = _safe_float(w.get('mean'), 0.0)
            sigma = _safe_float(w.get('std'), 0.0)
            return mu, sigma

        # Which groups define "global trend" (and why):
        # - roc: persistent drift in returns
        # - momentum: persistent drift in absolute price change over windows
        # - price_vs_sma: persistent regime relative to MA baselines
        # - rsi_level: persistent strength/weakness bias around 50
        # - acceleration: persistent convexity / trend "ramping"

        eps = 1e-12
        k = 2.0  # saturation scale in σ (smaller => more aggressive saturation)

        indicator_weights = {
            'roc': 0.2,
            'momentum': 0.2,
            'price_vs_sma': 0.2,
            'rsi_level': 0.2,
            'acceleration': 0.2,
        }
        weighted_sum = 0.0
        weight_total = 0.0
        for group, wgt in indicator_weights.items():
            stats = _get_mu_sigma(group)
            if stats is None:
                continue
            mu, sigma = stats
            z = mu / (sigma + eps)
            s = float(np.tanh(z / k))  # already in [-1, 1]
            weighted_sum += wgt * s
            weight_total += wgt

        if weight_total <= 0.0:
            return 0.0
        out = weighted_sum / weight_total
        if out > 1.0:
            return 1.0
        if out < -1.0:
            return -1.0
        return float(out)
    
    def _print_extremes_summary(self, extremes: Dict):
        """Print summary of calculated extremes"""
        self.print("=== MARKET EXTREMES SUMMARY ===")
        
        for indicator_group, data in extremes.items():
            self.print(f"\n{indicator_group.upper()}:")
            
            # Special: global trend is a single [-1,1] float
            if indicator_group == 'global_trend':
                try:
                    self.print(f"  global_trend: {float(data):.6f}")
                except Exception:
                    self.print(f"  global_trend: {data}")
                continue

            # Scalar values (prices)
            if not isinstance(data, dict):
                if indicator_group in ['extreme_low', 'extreme_high', 'start_price']:
                    try:
                        self.print(f"  {indicator_group}: {float(data):.6f}")
                    except Exception:
                        self.print(f"  {indicator_group}: {data}")
                continue

            # Dict-shaped indicators:
            # Print weighted summary if available
            if 'weighted' in data and isinstance(data.get('weighted'), dict) and 'p1' in data['weighted']:
                weighted = data['weighted']
                self.print(f"  Weighted Range: [{weighted['p1']:.6f}, {weighted['p99']:.6f}]")
                self.print(f"  Weighted Mean±Std: {weighted['mean']:.6f} ± {weighted['std']:.6f}")

            # Print any sub-keys that look like percentile dicts (covers MACD, acceleration, etc.)
            for k, v in data.items():
                if k == 'weighted':
                    continue
                if isinstance(v, dict) and 'p5' in v and 'p95' in v:
                    try:
                        self.print(f"  {k}: [{v['p5']:.6f}, {v['p95']:.6f}]")
                    except Exception:
                        pass
    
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
    
    def save_extremes_to_file(self, filepath: str = "market_extremes.json", timeframe: str = "3m"):
        """Save calculated extremes to JSON file for persistence"""
        import json
        filepath = f"market_extremes_{self.coin}_{timeframe}.json"
        # Add metadata about the data used for extremes calculation
        extremes_with_metadata = {
            'metadata': {
                'calculation_date': datetime.now().isoformat(),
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
    
    def load_extremes_from_file(self, timeframe: str = "3m") -> bool:
        """Load extremes from JSON file and validate data quality"""
        filepath = f"market_extremes_{self.coin}_{timeframe}.json"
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
                if data_timespan_days is None or data_timespan_days < self.data_timespan[timeframe]:
                    self.print(f"WARNING: Extremes data timespan ({data_timespan_days} days) is less than 1 year")
                    return False
                
                # Validate data recency (last record must be < 1 week old)
                # data_end_date_str = metadata.get('data_end_date')
                # if data_end_date_str:
                    # try:
                    #     data_end_date = datetime.fromisoformat(data_end_date_str.replace('Z', '+00:00'))
                    #     days_old = (datetime.now() - data_end_date.replace(tzinfo=None)).days
                    #     if days_old > 30:
                    #         self.print(f"WARNING: Extremes data is {days_old} days old (last record: {data_end_date_str})")
                    #         return False
                    # except (ValueError, TypeError) as e:
                    #     self.print(f"WARNING: Could not parse data end date: {e}")
                    #     return False
                #TODO: Uncomment this when we have a way to refresh the data
                self.extremes = extremes_data
                # self.print(f"Valid extremes loaded: {data_timespan_days} days span, {days_old} days old")
                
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

if __name__ == "__main__":
    import configparser
    import sys
    from clients.okx import OKXClient
    config = configparser.ConfigParser()
    config.read(sys.argv[1], "utf-8")
    settings = config['SETTINGS']
    client = OKXClient(config['OKX'], config['SETTINGS'])
    extremes_calculator = MarketExtremesCalculator(client)
    extremes = extremes_calculator.fetch_and_calculate_extremes(symbol="BTC", timeframe="1s")
    if extremes:
        print("Market extremes calculated successfully")
        # Save for future use
        extremes_calculator.save_extremes_to_file(timeframe="1s")
    else:
        print("WARNING: Could not calculate market extremes. Using raw values.")