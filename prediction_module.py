import numpy as np
import pandas as pd
from typing import List, Dict
import configparser
import sys
from core.enums import PredictionResult, MarketRegime, indicators_params, Candle, timeframes, timeframe_weights
import datetime
import inspect
import math
import time
import traceback

try:
    from numba import njit  # type: ignore
    _NUMBA_AVAILABLE = True
except ImportError:  # pragma: no cover - fallback when numba missing
    _NUMBA_AVAILABLE = False

    def njit(*args, **kwargs):
        if args and callable(args[0]) and not kwargs:
            return args[0]

        def decorator(func):
            return func

        return decorator


_INDICATOR_KEYS = [
    'sma_short', 'sma_medium', 'sma_long',
    'ema_short', 'ema_medium', 'ema_long',
    'macd', 'macd_signal', 'macd_histogram',
    'rsi_short', 'rsi_medium', 'rsi_long',
    'bb_middle_short', 'bb_upper_short', 'bb_lower_short', 'bb_width_short',
    'bb_middle_medium', 'bb_upper_medium', 'bb_lower_medium', 'bb_width_medium',
    'bb_middle_long', 'bb_upper_long', 'bb_lower_long', 'bb_width_long',
    'atr_short', 'atr_medium', 'atr_long',
    'volume_sma_short', 'volume_sma_medium', 'volume_sma_long',
    'volume_ratio_short', 'volume_ratio_medium', 'volume_ratio_long',
    'momentum_short', 'momentum_medium', 'momentum_long',
    'roc_short', 'roc_medium', 'roc_long',
    'support_short', 'support_medium', 'support_long',
    'resistance_short', 'resistance_medium', 'resistance_long',
]


@njit(cache=True)
def _nanmean_last(arr: np.ndarray, count: int) -> float:
    n = arr.shape[0]
    if n == 0 or count <= 0:
        return np.nan
    if count > n:
        count = n
    start = n - count
    total = 0.0
    valid = 0
    for i in range(start, n):
        value = arr[i]
        if not np.isnan(value):
            total += value
            valid += 1
    if valid == 0:
        return np.nan
    return total / valid


@njit(cache=True)
def _nanmin_last(arr: np.ndarray, count: int) -> float:
    n = arr.shape[0]
    if n == 0 or count <= 0:
        return np.nan
    if count > n:
        count = n
    start = n - count
    found = False
    min_value = 0.0
    for i in range(start, n):
        value = arr[i]
        if not np.isnan(value):
            if not found or value < min_value:
                min_value = value
                found = True
    if not found:
        return np.nan
    return min_value


@njit(cache=True)
def _nanmax_last(arr: np.ndarray, count: int) -> float:
    n = arr.shape[0]
    if n == 0 or count <= 0:
        return np.nan
    if count > n:
        count = n
    start = n - count
    found = False
    max_value = 0.0
    for i in range(start, n):
        value = arr[i]
        if not np.isnan(value):
            if not found or value > max_value:
                max_value = value
                found = True
    if not found:
        return np.nan
    return max_value


@njit(cache=True)
def _nanstd_last(arr: np.ndarray, count: int) -> float:
    n = arr.shape[0]
    if n == 0 or count <= 0:
        return np.nan
    if count > n:
        count = n
    start = n - count
    total = 0.0
    valid = 0
    for i in range(start, n):
        value = arr[i]
        if not np.isnan(value):
            total += value
            valid += 1
    if valid == 0:
        return np.nan
    mean = total / valid
    if valid <= 1:
        return 0.0
    var = 0.0
    for i in range(start, n):
        value = arr[i]
        if not np.isnan(value):
            diff = value - mean
            var += diff * diff
    var /= (valid - 1)
    return math.sqrt(var)


@njit(cache=True)
def _ema_update(last_value: float, span: int, prev_ema: float, fallback_mean: float) -> float:
    if span <= 0 or np.isnan(last_value):
        return np.nan
    alpha = 2.0 / (span + 1.0)
    base = prev_ema
    if np.isnan(base):
        base = fallback_mean
    if np.isnan(base):
        base = last_value
    return alpha * last_value + (1.0 - alpha) * base


@njit(cache=True)
def _macd_signal_update(macd_value: float, signal_window: int, prev_signal: float) -> float:
    if signal_window <= 0 or np.isnan(macd_value):
        return np.nan
    alpha = 2.0 / (signal_window + 1.0)
    base = prev_signal
    if np.isnan(base):
        base = macd_value
    return alpha * macd_value + (1.0 - alpha) * base


@njit(cache=True)
def _compute_rsi_value(close: np.ndarray, window: int) -> float:
    n = close.shape[0]
    if n < 2 or window <= 0:
        return np.nan
    window_plus_one = window + 1
    if window_plus_one > n:
        window_plus_one = n
    start = n - window_plus_one
    prev = close[start]
    gains_sum = 0.0
    losses_sum = 0.0
    valid = 0
    for i in range(start + 1, n):
        current = close[i]
        if np.isnan(current) or np.isnan(prev):
            prev = current
            continue
        delta = current - prev
        if delta > 0.0:
            gains_sum += delta
        elif delta < 0.0:
            losses_sum += -delta
        valid += 1
        prev = current
    if valid == 0:
        return 50.0
    avg_gain = gains_sum / valid
    avg_loss = losses_sum / valid
    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0.0 else 50.0
    if avg_gain == 0.0:
        return 0.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


@njit(cache=True)
def _compute_bollinger_values(close: np.ndarray, window: int):
    middle = _nanmean_last(close, window)
    if np.isnan(middle):
        return middle, middle, middle, np.nan
    std = _nanstd_last(close, window)
    if np.isnan(std):
        return middle, middle, middle, np.nan
    upper = middle + (std * 2.0)
    lower = middle - (std * 2.0)
    width = np.nan
    if middle != 0.0:
        width = (upper - lower) / middle
    return middle, upper, lower, width


@njit(cache=True)
def _compute_atr_value(high: np.ndarray, low: np.ndarray, close: np.ndarray, window: int) -> float:
    n = close.shape[0]
    if n < 2 or window <= 0:
        return np.nan
    slice_len = window + 1
    if slice_len > n:
        slice_len = n
    start = n - slice_len
    tr_sum = 0.0
    count = 0
    for i in range(start + 1, n):
        hi = high[i]
        lo = low[i]
        prev_close = close[i - 1]
        if np.isnan(hi) or np.isnan(lo) or np.isnan(prev_close):
            continue
        high_low = hi - lo
        high_prev = abs(hi - prev_close)
        low_prev = abs(lo - prev_close)
        tr = high_low
        if high_prev > tr:
            tr = high_prev
        if low_prev > tr:
            tr = low_prev
        tr_sum += tr
        count += 1
    if count == 0:
        return np.nan
    return tr_sum / count


@njit(cache=True)
def _compute_momentum_values(close: np.ndarray, window: int):
    n = close.shape[0]
    if window <= 0 or n <= window:
        return np.nan, np.nan
    current = close[n - 1]
    past = close[n - window - 1]
    if np.isnan(current) or np.isnan(past):
        return np.nan, np.nan
    momentum = current - past
    roc = np.nan
    if past != 0.0:
        roc = momentum / past
    return momentum, roc


@njit(cache=True)
def _compute_indicator_values(
    close: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    volume: np.ndarray,
    short_window: int,
    medium_window: int,
    long_window: int,
    macd_signal_window: int,
    prev_ema_short: float,
    prev_ema_medium: float,
    prev_ema_long: float,
    prev_macd_signal: float,
) -> np.ndarray:
    result = np.empty(42, dtype=np.float64)
    for i in range(result.shape[0]):
        result[i] = np.nan

    if close.shape[0] == 0:
        return result

    last_close = close[close.shape[0] - 1]

    sma_short = _nanmean_last(close, short_window)
    sma_medium = _nanmean_last(close, medium_window)
    sma_long = _nanmean_last(close, long_window)

    ema_short = _ema_update(last_close, short_window, prev_ema_short, sma_short)
    ema_medium = _ema_update(last_close, medium_window, prev_ema_medium, sma_medium)
    ema_long = _ema_update(last_close, long_window, prev_ema_long, sma_long)

    macd_value = np.nan
    if not np.isnan(ema_medium) and not np.isnan(ema_long):
        macd_value = ema_medium - ema_long
    macd_signal = _macd_signal_update(macd_value, macd_signal_window, prev_macd_signal)
    macd_hist = np.nan
    if not np.isnan(macd_value) and not np.isnan(macd_signal):
        macd_hist = macd_value - macd_signal

    rsi_short = _compute_rsi_value(close, short_window)
    rsi_medium = _compute_rsi_value(close, medium_window)
    rsi_long = _compute_rsi_value(close, long_window)

    bb_middle_short, bb_upper_short, bb_lower_short, bb_width_short = _compute_bollinger_values(close, short_window)
    bb_middle_medium, bb_upper_medium, bb_lower_medium, bb_width_medium = _compute_bollinger_values(close, medium_window)
    bb_middle_long, bb_upper_long, bb_lower_long, bb_width_long = _compute_bollinger_values(close, long_window)

    atr_short = _compute_atr_value(high, low, close, short_window)
    atr_medium = _compute_atr_value(high, low, close, medium_window)
    atr_long = _compute_atr_value(high, low, close, long_window)

    volume_sma_short = _nanmean_last(volume, short_window)
    volume_sma_medium = _nanmean_last(volume, medium_window)
    volume_sma_long = _nanmean_last(volume, long_window)

    latest_volume = np.nan
    if volume.shape[0] > 0:
        latest_volume = volume[volume.shape[0] - 1]

    volume_ratio_short = np.nan
    if not np.isnan(latest_volume) and not np.isnan(volume_sma_short) and volume_sma_short != 0.0:
        volume_ratio_short = latest_volume / volume_sma_short

    volume_ratio_medium = np.nan
    if not np.isnan(latest_volume) and not np.isnan(volume_sma_medium) and volume_sma_medium != 0.0:
        volume_ratio_medium = latest_volume / volume_sma_medium

    volume_ratio_long = np.nan
    if not np.isnan(latest_volume) and not np.isnan(volume_sma_long) and volume_sma_long != 0.0:
        volume_ratio_long = latest_volume / volume_sma_long

    momentum_short, roc_short = _compute_momentum_values(close, short_window)
    momentum_medium, roc_medium = _compute_momentum_values(close, medium_window)
    momentum_long, roc_long = _compute_momentum_values(close, long_window)

    support_short = _nanmin_last(low, short_window)
    support_medium = _nanmin_last(low, medium_window)
    support_long = _nanmin_last(low, long_window)

    resistance_short = _nanmax_last(high, short_window)
    resistance_medium = _nanmax_last(high, medium_window)
    resistance_long = _nanmax_last(high, long_window)

    values = (
        sma_short, sma_medium, sma_long,
        ema_short, ema_medium, ema_long,
        macd_value, macd_signal, macd_hist,
        rsi_short, rsi_medium, rsi_long,
        bb_middle_short, bb_upper_short, bb_lower_short, bb_width_short,
        bb_middle_medium, bb_upper_medium, bb_lower_medium, bb_width_medium,
        bb_middle_long, bb_upper_long, bb_lower_long, bb_width_long,
        atr_short, atr_medium, atr_long,
        volume_sma_short, volume_sma_medium, volume_sma_long,
        volume_ratio_short, volume_ratio_medium, volume_ratio_long,
        momentum_short, momentum_medium, momentum_long,
        roc_short, roc_medium, roc_long,
        support_short, support_medium, support_long,
        resistance_short, resistance_medium, resistance_long,
    )

    for i in range(result.shape[0]):
        result[i] = values[i]

    return result

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']

class PredictionModule:
 
    
    def __init__(self, candles: list[Candle], tests: bool = False, extremes_calculator=None):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.timeframe = int(settings['TIMEFRAME'])  # 3-minute candles
        self.sec_candle_multiplier = int(settings['SEC_CANDLE_MULTIPLIER'])
        self.coin = settings['COIN']
        self.indicators_params = indicators_params.copy()
        # self.print(f"PREDICTION MODULE: indicators_params: {self.indicators_params}")
        if self.timeframe == 0:
            self.indicators_params['short'] *= self.sec_candle_multiplier
            self.indicators_params['medium'] *= self.sec_candle_multiplier
            self.indicators_params['long'] *= self.sec_candle_multiplier
            self.indicators_params['macd_signal'] *= self.sec_candle_multiplier
        # self.print(f"PREDICTION MODULE: indicators_params after multiplier: {self.indicators_params}")
        self.candles_df = self.get_start_candles_dataframe(candles)
        self.last_prediction = None
        self.prediction_history = []
        self.evaluation_history = []  # Store evaluation results
        self.volatility_thresholds = None  # Will be calculated from real data
        self.tests = tests
        # Calculate minimum candles needed for all indicators
        # Acceleration calculation needs long * 3 = 360 candles
        # RSI divergence needs medium * 2 = 120 candles  
        # MACD momentum needs macd_signal * 2 = 18 candles
        max_acceleration_window = self.indicators_params['long'] * 3  # 360
        max_rsi_divergence_window = self.indicators_params['medium'] * 2  # 120
        max_macd_momentum_window = self.indicators_params['macd_signal'] * 2  # 18
        self.print(f"PREDICTION MODULE: max_acceleration_window: {max_acceleration_window}")
        self.print(f"PREDICTION MODULE: max_rsi_divergence_window: {max_rsi_divergence_window}")
        self.print(f"PREDICTION MODULE: max_macd_momentum_window: {max_macd_momentum_window}")
        self.lookback_size = max(
            max(self.indicators_params.values()),  # Basic indicators: 120
            max_acceleration_window,  # 360
            max_rsi_divergence_window,  # 120
            max_macd_momentum_window  # 18
        )
        self.print(f"lookback_size: {self.lookback_size}")
        # Single timeframe configuration - 3min candles only
        self.debug = False
        
        # Market extremes for proper normalization
        self.extremes_calculator = extremes_calculator
        if self.extremes_calculator:
            self._initialize_extremes(self.timeframe)

        # Default indicator weights (can be optimized)
        self.indicator_weights = {
            'multi_timeframe': 0.2,
            'momentum': 0.35,
            'moving_averages': 0.2,
            'macd': 0.15,
            'rsi': 0.1
        }
        
        # Multi-timeframe sub-weights - using correct keys
        self.timeframe_weights = timeframe_weights

        # Volatility score weights
        self.volatility_score_weights = {
            'atr': 0.5,
            'price_volatility': 0.5
        }
        self.updates_num = 0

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
        short_window = self.indicators_params['short']
        medium_window = self.indicators_params['medium']
        long_window = self.indicators_params['long']
        macd_signal_window = self.indicators_params['macd_signal']

        # Simple moving averages
        df['sma_short'] = df['close'].rolling(window=short_window).mean()   # Short-term
        df['sma_medium'] = df['close'].rolling(window=medium_window).mean()   # Medium-term
        df['sma_long'] = df['close'].rolling(window=long_window).mean() # Long-term
        
        # Exponential moving averages
        df['ema_short'] = df['close'].ewm(span=short_window).mean()         # Short-term
        df['ema_medium'] = df['close'].ewm(span=medium_window).mean()         # Medium-term
        df['ema_long'] = df['close'].ewm(span=long_window).mean()       # Long-term
        
        # MACD (using short/long EMAs) (Moving Average Convergence Divergence)
        df['macd'] = df['ema_medium'] - df['ema_long']
        df['macd_signal'] = df['macd'].ewm(span=macd_signal_window).mean()
        df['macd_histogram'] = df['macd'] - df['macd_signal']
        
        # RSI (try both 10 and 20) - with better error handling
        delta = df['close'].diff()
        gain_short = (delta.where(delta > 0, 0)).rolling(window=short_window).mean()
        loss_short = (-delta.where(delta < 0, 0)).rolling(window=short_window).mean()
        rs_short = gain_short / loss_short  # Avoid division by zero
        df['rsi_short'] = 100 - (100 / (1 + rs_short))
        
        gain_medium = (delta.where(delta > 0, 0)).rolling(window=medium_window).mean()
        loss_medium = (-delta.where(delta < 0, 0)).rolling(window=medium_window).mean()
        rs_medium = gain_medium / loss_medium  # Avoid division by zero
        df['rsi_medium'] = 100 - (100 / (1 + rs_medium))
        
        gain_long = (delta.where(delta > 0, 0)).rolling(window=long_window).mean()
        loss_long = (-delta.where(delta < 0, 0)).rolling(window=long_window).mean()
        rs_long = gain_long / loss_long  # Avoid division by zero
        df['rsi_long'] = 100 - (100 / (1 + rs_long))
        
        # Bollinger Bands
        df['bb_middle_short'] = df['close'].rolling(window=short_window).mean()
        bb_std_short = df['close'].rolling(window=short_window).std()
        df['bb_upper_short'] = df['bb_middle_short'] + (bb_std_short * 2)
        df['bb_lower_short'] = df['bb_middle_short'] - (bb_std_short * 2)
        df['bb_width_short'] = (df['bb_upper_short'] - df['bb_lower_short']) / df['bb_middle_short']
        
        df['bb_middle_medium'] = df['close'].rolling(window=medium_window).mean()
        bb_std_medium = df['close'].rolling(window=medium_window).std()
        df['bb_upper_medium'] = df['bb_middle_medium'] + (bb_std_medium * 2)
        df['bb_lower_medium'] = df['bb_middle_medium'] - (bb_std_medium * 2)
        df['bb_width_medium'] = (df['bb_upper_medium'] - df['bb_lower_medium']) / df['bb_middle_medium']

        df['bb_middle_long'] = df['close'].rolling(window=long_window).mean()
        bb_std_long = df['close'].rolling(window=long_window).std()
        df['bb_upper_long'] = df['bb_middle_long'] + (bb_std_long * 2)
        df['bb_lower_long'] = df['bb_middle_long'] - (bb_std_long * 2)
        df['bb_width_long'] = (df['bb_upper_long'] - df['bb_lower_long']) / df['bb_middle_long']
        
        # ATR (window 30) - Fixed for oldest-first data
        high_low = df['high'] - df['low']
        # For oldest-first data, previous close is at index -1
        high_close = np.abs(df['high'] - df['close'].shift(1))  # Use shift(1) for oldest-first
        low_close = np.abs(df['low'] - df['close'].shift(1))    # Use shift(1) for oldest-first
        true_range = np.maximum(high_low, np.maximum(high_close, low_close))
        df['atr_short'] = true_range.rolling(window=short_window).mean()
        df['atr_medium'] = true_range.rolling(window=medium_window).mean()
        df['atr_long'] = true_range.rolling(window=long_window).mean()
        
        # Volume simple moving averages
        df['volume_sma_short'] = df['volume_usd'].rolling(window=short_window).mean()
        df['volume_sma_medium'] = df['volume_usd'].rolling(window=medium_window).mean()
        df['volume_sma_long'] = df['volume_usd'].rolling(window=long_window).mean()

        # Volume ratio (volume / sma)
        df['volume_ratio_short'] = df['volume_usd'] / df['volume_sma_short']
        df['volume_ratio_medium'] = df['volume_usd'] / df['volume_sma_medium']
        df['volume_ratio_long'] = df['volume_usd'] / df['volume_sma_long']
        

        # Price momentum - Fixed for oldest-first data
        # For oldest-first data, we need to get past price using shift(window)
        df['momentum_short'] = df['close'] - df['close'].shift(short_window)  # Use shift(window) for oldest-first
        df['momentum_medium'] = df['close'] - df['close'].shift(medium_window)  # Use shift(window) for oldest-first
        df['momentum_long'] = df['close'] - df['close'].shift(long_window)  # Use shift(window) for oldest-first
        df['roc_short'] = (df['close'] - df['close'].shift(short_window)) / df['close'].shift(short_window)
        df['roc_medium'] = (df['close'] - df['close'].shift(medium_window)) / df['close'].shift(medium_window)
        df['roc_long'] = (df['close'] - df['close'].shift(long_window)) / df['close'].shift(long_window)
        
        # Support and Resistance levels (use 20 for short-term context)
        df['support_short'] = df['low'].rolling(window=short_window).min()
        df['support_medium'] = df['low'].rolling(window=medium_window).min()
        df['support_long'] = df['low'].rolling(window=long_window).min()
        df['resistance_short'] = df['high'].rolling(window=short_window).max()
        df['resistance_medium'] = df['high'].rolling(window=medium_window).max()
        df['resistance_long'] = df['high'].rolling(window=long_window).max()
        
        # Fill NaN values with reasonable defaults
        df = df.bfill()
    
    def _update_indicators_for_last_row_pandas(self, df: pd.DataFrame | None = None):
        """Legacy pandas-based indicator update for benchmarking/debugging."""
        if df is None:
            df = self.candles_df
        if df is None or df.empty:
            return

        last_idx = df.index[-1]

        short_window = self.indicators_params['short']
        medium_window = self.indicators_params['medium']
        long_window = self.indicators_params['long']
        macd_signal_window = self.indicators_params['macd_signal']

        close_series = df['close']
        high_series = df['high']
        low_series = df['low']
        volume_usd_series = df['volume_usd'] if 'volume_usd' in df.columns else pd.Series(dtype=float)

        def tail(series: pd.Series, window: int) -> pd.Series:
            window = min(window, len(series))
            return series.iloc[-window:]

        def compute_sma(window: int) -> float:
            return tail(close_series, window).mean()

        def compute_ema(column: str, span: int) -> float:
            alpha = 2.0 / (span + 1.0)
            current_close = close_series.iloc[-1]
            prev_ema = df[column].iloc[-2] if len(df) > 1 and column in df else np.nan
            if pd.isna(prev_ema):
                prev_ema = tail(close_series, span).mean()
            return alpha * current_close + (1 - alpha) * prev_ema

        def compute_rsi(window: int) -> float:
            if len(close_series) < 2:
                return np.nan
            recent_prices = close_series.iloc[-(window + 1):]
            deltas = recent_prices.diff().dropna()
            if deltas.empty:
                return 50.0
            gains = deltas.clip(lower=0)
            losses = -deltas.clip(upper=0)
            avg_gain = gains.tail(window).mean()
            avg_loss = losses.tail(window).mean()
            if avg_loss == 0:
                return 100.0 if avg_gain > 0 else 50.0
            if avg_gain == 0:
                return 0.0
            rs = avg_gain / avg_loss
            return 100 - (100 / (1 + rs))

        def compute_bb(window: int):
            window_series = tail(close_series, window)
            middle = window_series.mean()
            std = window_series.std(ddof=0 if len(window_series) <= 1 else 1)
            upper = middle + (std * 2)
            lower = middle - (std * 2)
            width = np.nan
            if pd.notna(middle) and middle != 0:
                width = (upper - lower) / middle
            return middle, upper, lower, width

        def compute_atr(window: int) -> float:
            if len(df) < 2:
                return np.nan
            slice_len = min(len(df), window + 1)
            recent = df[['high', 'low', 'close']].iloc[-slice_len:]
            high_low = recent['high'] - recent['low']
            prev_close = recent['close'].shift(1)
            high_close = (recent['high'] - prev_close).abs()
            low_close = (recent['low'] - prev_close).abs()
            true_range = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
            return true_range.tail(window).mean()

        def compute_volume_sma(window: int) -> float:
            if volume_usd_series.empty:
                return np.nan
            return tail(volume_usd_series, window).mean()

        def compute_momentum(window: int):
            if len(close_series) > window:
                past_price = close_series.iloc[-(window + 1)]
                if pd.isna(past_price):
                    return np.nan, np.nan
                momentum = close_series.iloc[-1] - past_price
                roc = (momentum / past_price) if past_price != 0 else np.nan
                return momentum, roc
            return np.nan, np.nan

        indicators = {}

        # Simple moving averages
        indicators['sma_short'] = compute_sma(short_window)
        indicators['sma_medium'] = compute_sma(medium_window)
        indicators['sma_long'] = compute_sma(long_window)

        # Exponential moving averages
        indicators['ema_short'] = compute_ema('ema_short', short_window)
        indicators['ema_medium'] = compute_ema('ema_medium', medium_window)
        indicators['ema_long'] = compute_ema('ema_long', long_window)

        # MACD and signal
        macd_value = indicators['ema_medium'] - indicators['ema_long']
        prev_macd_signal = df['macd_signal'].iloc[-2] if len(df) > 1 and 'macd_signal' in df else np.nan
        if pd.isna(prev_macd_signal):
            prev_macd_signal = macd_value
        alpha_signal = 2.0 / (macd_signal_window + 1.0)
        macd_signal = alpha_signal * macd_value + (1 - alpha_signal) * prev_macd_signal
        indicators['macd'] = macd_value
        indicators['macd_signal'] = macd_signal
        indicators['macd_histogram'] = macd_value - macd_signal

        # RSI values
        indicators['rsi_short'] = compute_rsi(short_window)
        indicators['rsi_medium'] = compute_rsi(medium_window)
        indicators['rsi_long'] = compute_rsi(long_window)

        # Bollinger Bands
        bb_middle_short, bb_upper_short, bb_lower_short, bb_width_short = compute_bb(short_window)
        bb_middle_medium, bb_upper_medium, bb_lower_medium, bb_width_medium = compute_bb(medium_window)
        bb_middle_long, bb_upper_long, bb_lower_long, bb_width_long = compute_bb(long_window)
        indicators.update({
            'bb_middle_short': bb_middle_short,
            'bb_upper_short': bb_upper_short,
            'bb_lower_short': bb_lower_short,
            'bb_width_short': bb_width_short,
            'bb_middle_medium': bb_middle_medium,
            'bb_upper_medium': bb_upper_medium,
            'bb_lower_medium': bb_lower_medium,
            'bb_width_medium': bb_width_medium,
            'bb_middle_long': bb_middle_long,
            'bb_upper_long': bb_upper_long,
            'bb_lower_long': bb_lower_long,
            'bb_width_long': bb_width_long,
        })

        # ATR values
        indicators['atr_short'] = compute_atr(short_window)
        indicators['atr_medium'] = compute_atr(medium_window)
        indicators['atr_long'] = compute_atr(long_window)

        # Volume averages and ratios
        volume_sma_short = compute_volume_sma(short_window)
        volume_sma_medium = compute_volume_sma(medium_window)
        volume_sma_long = compute_volume_sma(long_window)
        indicators['volume_sma_short'] = volume_sma_short
        indicators['volume_sma_medium'] = volume_sma_medium
        indicators['volume_sma_long'] = volume_sma_long

        latest_volume = volume_usd_series.iloc[-1] if not volume_usd_series.empty else np.nan
        indicators['volume_ratio_short'] = (latest_volume / volume_sma_short) if pd.notna(volume_sma_short) and volume_sma_short != 0 else np.nan
        indicators['volume_ratio_medium'] = (latest_volume / volume_sma_medium) if pd.notna(volume_sma_medium) and volume_sma_medium != 0 else np.nan
        indicators['volume_ratio_long'] = (latest_volume / volume_sma_long) if pd.notna(volume_sma_long) and volume_sma_long != 0 else np.nan

        # Momentum and rate of change
        momentum_short, roc_short = compute_momentum(short_window)
        momentum_medium, roc_medium = compute_momentum(medium_window)
        momentum_long, roc_long = compute_momentum(long_window)
        indicators['momentum_short'] = momentum_short
        indicators['momentum_medium'] = momentum_medium
        indicators['momentum_long'] = momentum_long
        indicators['roc_short'] = roc_short
        indicators['roc_medium'] = roc_medium
        indicators['roc_long'] = roc_long

        # Support and resistance
        indicators['support_short'] = tail(low_series, short_window).min()
        indicators['support_medium'] = tail(low_series, medium_window).min()
        indicators['support_long'] = tail(low_series, long_window).min()
        indicators['resistance_short'] = tail(high_series, short_window).max()
        indicators['resistance_medium'] = tail(high_series, medium_window).max()
        indicators['resistance_long'] = tail(high_series, long_window).max()

        for column, value in indicators.items():
            df.at[last_idx, column] = value

    def _update_indicators_for_last_row_numba(self, df: pd.DataFrame | None = None):
        """Optimised indicator update using numba-accelerated helpers."""
        if df is None:
            df = self.candles_df
        if df is None or df.empty:
            return

        last_idx = df.index[-1]

        short_window = int(self.indicators_params['short'])
        medium_window = int(self.indicators_params['medium'])
        long_window = int(self.indicators_params['long'])
        macd_signal_window = int(self.indicators_params['macd_signal'])

        close_np = np.ascontiguousarray(df['close'].to_numpy(dtype=np.float64, copy=False))
        high_np = np.ascontiguousarray(df['high'].to_numpy(dtype=np.float64, copy=False))
        low_np = np.ascontiguousarray(df['low'].to_numpy(dtype=np.float64, copy=False))

        if 'volume_usd' in df.columns:
            volume_values = df['volume_usd'].to_numpy(dtype=np.float64, copy=False)
        else:
            volume_values = np.full_like(close_np, np.nan)
        volume_np = np.ascontiguousarray(volume_values)

        def _prev_value(column: str) -> float:
            if column in df.columns and len(df) > 1:
                prev_raw = df[column].iloc[-2]
                if pd.notna(prev_raw):
                    try:
                        return float(prev_raw)
                    except (TypeError, ValueError):
                        return np.nan
            return np.nan

        prev_ema_short = _prev_value('ema_short')
        prev_ema_medium = _prev_value('ema_medium')
        prev_ema_long = _prev_value('ema_long')
        prev_macd_signal = _prev_value('macd_signal')

        indicator_values = _compute_indicator_values(
            close_np,
            high_np,
            low_np,
            volume_np,
            short_window,
            medium_window,
            long_window,
            macd_signal_window,
            prev_ema_short,
            prev_ema_medium,
            prev_ema_long,
            prev_macd_signal,
        )

        for column, value in zip(_INDICATOR_KEYS, indicator_values):
            df.at[last_idx, column] = value

    def _update_indicators_for_last_row(self, df: pd.DataFrame | None = None):
        """Dispatch to the best available indicator updater."""
        # if _NUMBA_AVAILABLE:
        #     self._update_indicators_for_last_row_numba(df)
        # else:
        self._update_indicators_for_last_row_pandas(df)
    
    def _initialize_extremes(self, timeframe: int):
        """Initialize market extremes for normalization"""
        try:
            # Try to load existing extremes and validate their quality
            if self.extremes_calculator.load_extremes_from_file(timeframe=timeframes[timeframe]):
                self.print("Loaded existing valid market extremes from file")
                return
            
            # If no valid existing extremes, calculate new ones
            self.print("No valid extremes found. Calculating fresh market extremes (this may take a moment)...")
            self.print("Requirements: >1 year data span, <1 week old data")
            
            extremes = self.extremes_calculator.fetch_and_calculate_extremes(self.coin, timeframes[timeframe])
            
            if extremes:
                self.print("Market extremes calculated successfully")
                # Save for future use
                self.extremes_calculator.save_extremes_to_file(timeframe=timeframes[timeframe])
            else:
                self.print("WARNING: Could not calculate market extremes. Using raw values.")
                self.extremes_calculator = None
                
        except Exception as e:
            traceback.print_exc()
            self.print(f"ERROR: Failed to initialize market extremes: {e}")
            self.print("Continuing without normalization...")
            self.extremes_calculator = None

    def extend_dataframe_with_candle(self, new_candle: Candle) -> pd.DataFrame:
        """Extend the DataFrame with a new candle and calculate indicators efficiently"""
        # Convert new candle to DataFrame row
        new_row = pd.DataFrame([{
            'timestamp': new_candle.timestamp,
            'open': float(new_candle.open),
            'high': float(new_candle.high),
            'low': float(new_candle.low),
            'close': float(new_candle.close),
            'volume': float(new_candle.volume),
            'volume_coin': float(new_candle.volume_coin),
            'volume_usd': float(new_candle.volume_usd)
        }])
        # self.print(f"New row: {new_row}")
        # Convert timestamp safely (detect datetime vs numeric and infer units)
        ts_val = new_row['timestamp'].iloc[0]
        try:
            if isinstance(ts_val, (pd.Timestamp, datetime.datetime)):
                new_row['timestamp'] = pd.to_datetime(new_row['timestamp'], errors='coerce')
            else:
                ts_num = pd.to_numeric(new_row['timestamp'], errors='coerce')
                probe = float(ts_num.iloc[0]) if hasattr(ts_num, 'iloc') else float(ts_num)
                # Infer unit by magnitude: ns ~1e18, ms ~1e12, s ~1e9
                if probe > 1e16:
                    unit = 'ns'
                elif probe > 1e11:
                    unit = 'ms'
                else:
                    unit = 's'
                new_row['timestamp'] = pd.to_datetime(ts_num, unit=unit, errors='coerce')
        except Exception:
            # Fallback to robust conversion without forcing unit
            new_row['timestamp'] = pd.to_datetime(new_row['timestamp'], errors='coerce')
        new_row.set_index('timestamp', inplace=True)
        # Align columns with existing dataframe so indicator columns are present
        # if not self.candles_df.empty:
        #     new_row = new_row.reindex(columns=self.candles_df.columns, fill_value=np.nan)
        
        # # Add the new candle to the main DataFrame
        # self.candles_df = pd.concat([self.candles_df, new_row])
        # self.candles_df = self.candles_df.sort_index()
        # Add the new candle to the main DataFrame without resorting
        # time_start = time.time()
        if self.candles_df.empty:
            self.candles_df = pd.concat([self.candles_df, new_row], copy=False)
        else:
            # new_index = new_row.index[0]
            # if new_index <= self.candles_df.index[-1]:
            #     self.print(f"WARNING: Received non-monotonic candle timestamp {new_index} (last index {self.dataframe.index[-1]}). Appending without resort.")
            self.candles_df = pd.concat([self.candles_df, new_row], copy=False)
        # self.print(f"Extend self.dataframe with candle time: {time.time() - time_start}")
        # Keep only the required lookback window plus the latest candle
        self.updates_num += 1
        if self.updates_num >= 300:
            self.updates_num = 0
            max_rows = self.lookback_size + 1
            self.candles_df = self.candles_df.iloc[-max_rows:]

        # Print last few rows for visibility
        # tail_size = min(5, len(self.candles_df))
        # columns_to_print = [col for col in ['open', 'high', 'low', 'close', 'volume', 'volume_coin', 'volume_usd'] if col in self.candles_df.columns]
        # snapshot = self.candles_df[columns_to_print].tail(tail_size) if columns_to_print else self.candles_df.tail(tail_size)
        # self.print("Latest candles (oldest first in window):")
        # self.print(snapshot.to_string())
        
        # Calculate indicators only for the latest candle
        # time_start = time.time()
        # self._add_technical_indicators(self.dataframe)
        # self.print(f"Recalculate all technical indicators time: {time.time() - time_start}")
        # self.print(self.dataframe.tail(1).to_string())
        # self.print("=" * 80)
        # time_start = time.time()
        self._update_indicators_for_last_row_pandas(self.candles_df)
        # self.print(f"Update indicators for last row time: {time.time() - time_start}")
        self.print(self.candles_df.tail(3).to_string())
        # self.print("=" * 80)
        # time_start = time.time()
        # self._update_indicators_for_last_row_numba(self.candles_df)
        # self.print(f"Update indicators for last row numba time: {time.time() - time_start}")
        # self.print(self.candles_df.tail(1).to_string())
        # self.print("=" * 80)
        # Remove any duplicates, keeping the last (newest) occurrence
        # self.candles_df = self.candles_df[~self.candles_df.index.duplicated(keep='last')]
        # Debug: self.Print last 10 rows after extending DataFrame
        # self.print(f"\n=== DataFrame extended with new candle (total: {len(self.candles_df)}) ===")
        # self.print("Last 10 rows after extending DataFrame (oldest first):")
        # self.print(self.candles_df.tail(3).to_string())
        # self.print("=" * 80)
        # return self.dataframe

    def benchmark_indicator_update_methods(
        self,
        repeats: int = 10,
        warmup: int = 1,
        log_results: bool = True,
    ) -> Dict[str, float]:
        """
        Compare pandas vs numba-based indicator updates on a copy of the dataframe.

        Returns a mapping of method name -> average execution time in seconds.
        """
        if self.candles_df.empty:
            raise ValueError("Cannot benchmark indicator updates on an empty dataframe.")

        baseline_df = self.candles_df.copy(deep=True)
        missing_columns = [col for col in _INDICATOR_KEYS if col not in baseline_df.columns]
        if missing_columns:
            self._add_technical_indicators(baseline_df)

        timings: Dict[str, float] = {}
        methods = {
            'pandas': self._update_indicators_for_last_row_pandas,
        }
        if _NUMBA_AVAILABLE:
            methods['numba'] = self._update_indicators_for_last_row_numba

        for name, method in methods.items():
            df_under_test = baseline_df.copy(deep=True)
            for _ in range(max(0, warmup)):
                method(df_under_test)

            if repeats <= 0:
                timings[name] = float('nan')
                continue

            start = time.perf_counter()
            for _ in range(repeats):
                method(df_under_test)
            elapsed = time.perf_counter() - start
            average = elapsed / repeats
            timings[name] = average

            if log_results:
                self.print(
                    f"Benchmark [{name}]: {average * 1_000:.3f} ms "
                    f"(repeats={repeats}, warmup={warmup})"
                )

        return timings
    
    def predict(self, candle: Candle = None) -> PredictionResult:
        """
        Main prediction method with two modes:
        1. "latest" - makes prediction only for the last candle (efficient for real-time)
        2. "backtest" - makes predictions for each row (useful for backtesting)
        """
        # Use current DataFrame if no new candles provided
        if candle:
            # time_start = time.time()
            # self.print(f"volume: {candle.volume}")
            # self.print(f"volume_coin: {candle.volume_coin}")
            # self.print(f"volume_usd: {candle.volume_usd}")
            self.extend_dataframe_with_candle(candle)
            # self.print(f"Extend dataframe with candle time: {time.time() - time_start}")
            # time_start = time.time()
            result = self._predict_single_candle(len(self.candles_df) - 1)
            # self.print(f"Predict single candle time: {time.time() - time_start}")
            # Store the prediction
            # self.last_prediction = result
            return result
        else:
            # Mode 2: Predict for each row (for backtesting)
            return self._predict_all_candles(self.candles_df)
  
    
    def _predict_all_candles(self, df: pd.DataFrame) -> List[PredictionResult]:
        """Make predictions for each historical candle (for backtesting)"""
        predictions = []
        min_candles_needed = self.lookback_size  # 360 candles (includes acceleration calculation)
        
        # First, calculate indicators for the entire DataFrame
        self._add_technical_indicators(df)
        
        # Then iterate through each candle and make predictions
        # Start from min_candles_needed to have enough data for indicators
        # End at len(df)-1 to avoid predicting the last candle (which would use future data)
        if len(df) < min_candles_needed:
            if self.debug:
                self.print(f"Not enough data for predictions: {len(df)} < {min_candles_needed}")
            return predictions
            
        if self.debug:
            self.print(f"Making predictions from candle {min_candles_needed} to {len(df)-1} (skipping first {min_candles_needed} candles)")
            
        for i in range(min_candles_needed, len(df)):
            # Make prediction for this candle using data up to this point
            prediction = self._predict_single_candle(i)
            predictions.append(prediction)
                
        return predictions
    
    def _predict_single_candle(self, candle_index: int) -> PredictionResult:
        """Make prediction for a specific candle using historical data up to that point"""
        if candle_index >= len(self.candles_df):
            raise ValueError(f"Invalid candle_index: {candle_index} >= {len(self.candles_df)}")
        
        if candle_index < self.lookback_size:
            raise ValueError(f"Not enough historical data: candle_index {candle_index} < required {self.lookback_size}")
            
        df = self.candles_df[:candle_index+1]
        # Get the candle we're predicting for
        # Calculate indicators using data up to this point
        volatility_score = self.calculate_volatility_score(df, candle_index)
        
        trend_strength = self.calculate_trend_strength(df, candle_index)
        
        # Determine regime
        # regime = self.determine_market_regime(df, volatility_score, trend_strength)
        # confidence = self.calculate_confidence(df, regime, candle_index)
        # recommended_action = self.get_recommended_action(regime)
        
        # Debug regime decision
        # if self.debug:
            # self.print(f"REGIME: {regime}, Confidence: {confidence:.3f}, Volatility: {volatility_score:.3f}, Trend: {trend_strength:.3f}")
        price_targets = self.calculate_price_targets(df, candle_index)
        
        # Get timestamp for this candle
        current_timestamp = df.index[candle_index]
        
        # Create prediction result
        result = PredictionResult(
            # regime=regime,
            volatility_score=volatility_score,
            trend_strength=trend_strength,
            # confidence=confidence,
            # recommended_action=recommended_action,
            timestamp=current_timestamp,
            resistance=price_targets['resistance'],
            support=price_targets['support'],
            bb_upper=price_targets.get('bb_upper'),
            bb_lower=price_targets.get('bb_lower'),
            atr_upper=price_targets.get('atr_upper'),
            atr_lower=price_targets.get('atr_lower')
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
        """Calculate volatility score based on ATR and price movements - no clipping to preserve full information"""
        # Get values for the specific candle
        short_window = self.indicators_params['short']
        medium_window = self.indicators_params['medium']
        long_window = self.indicators_params['long']

        current_atr_short = df['atr_short'].iloc[candle_index]
        avg_atr_short = df['atr_short'].rolling(window=short_window).mean().iloc[candle_index]
        atr_ratio_short = current_atr_short / avg_atr_short if avg_atr_short > 0 else 1.0

        current_atr_medium = df['atr_medium'].iloc[candle_index]
        avg_atr_medium = df['atr_medium'].rolling(window=medium_window).mean().iloc[candle_index]
        atr_ratio_medium = current_atr_medium / avg_atr_medium if avg_atr_medium > 0 else 1.0

        current_atr_long = df['atr_long'].iloc[candle_index]
        avg_atr_long = df['atr_long'].rolling(window=long_window).mean().iloc[candle_index]
        atr_ratio_long = current_atr_long / avg_atr_long if avg_atr_long > 0 else 1.0
        
        # Weighted ATR ratio using 50/30/20 weights
        atr_ratio = (atr_ratio_short * self.timeframe_weights['short'] +
                     atr_ratio_medium * self.timeframe_weights['medium'] +
                     atr_ratio_long * self.timeframe_weights['long'])
        
        # Price volatility (standard deviation of returns) - using all 3 timeframes
        start_idx_short = max(0, candle_index - short_window + 1)
        returns_short = df['close'].iloc[start_idx_short:candle_index+1].pct_change().dropna()
        
        start_idx_medium = max(0, candle_index - medium_window + 1)
        returns_medium = df['close'].iloc[start_idx_medium:candle_index+1].pct_change().dropna()
        
        start_idx_long = max(0, candle_index - long_window + 1)
        returns_long = df['close'].iloc[start_idx_long:candle_index+1].pct_change().dropna()
        
        price_volatility_short = returns_short.std() if len(returns_short) > 0 else 0.0
        price_volatility_medium = returns_medium.std() if len(returns_medium) > 0 else 0.0
        price_volatility_long = returns_long.std() if len(returns_long) > 0 else 0.0

        # Weighted price volatility using 50/30/20 weights
        price_volatility = (price_volatility_short * self.timeframe_weights['short'] +
                            price_volatility_medium * self.timeframe_weights['medium'] +
                            price_volatility_long * self.timeframe_weights['long'])
        
        # Combine ATR and price volatility - no clipping to preserve full information
        volatility_score = (atr_ratio * self.volatility_score_weights['atr'] + 
                            price_volatility * self.volatility_score_weights['price_volatility'])
        # self.calculate_volatility_thresholds(df)
        # self.print(f"Tresholds we dont use\n\n")
        return volatility_score

    def calculate_trend_strength(self, df: pd.DataFrame, candle_index: int = 0) -> float:
        """Calculate trend strength using multi-timeframe analysis - no clipping to preserve full information"""
            
        # Get values for the specific candle
        current_price = df['close'].iloc[candle_index]
        
        sma_short = df['sma_short'].iloc[candle_index]
        sma_medium = df['sma_medium'].iloc[candle_index]
        sma_long = df['sma_long'].iloc[candle_index]
        
        # 1. Multi-timeframe price analysis using all 3 periods
        short_lookback_window = self.indicators_params['short']
        short_term_trend = self._calculate_trend(df, candle_index, short_lookback_window)
        medium_lookback_window = self.indicators_params['medium']
        medium_term_trend = self._calculate_trend(df, candle_index, medium_lookback_window)
        long_lookback_window = self.indicators_params['long']
        long_term_trend = self._calculate_trend(df, candle_index, long_lookback_window)
        if self.debug:
            self.print(f"DEBUG: Short term trend: {short_term_trend}")
            self.print(f"DEBUG: Medium term trend: {medium_term_trend}")
            self.print(f"DEBUG: Long term trend: {long_term_trend}")
        
        # Weight multi-timeframe trends using 50/30/20 weights
        multi_timeframe_trend = (
            short_term_trend * self.timeframe_weights['short'] +
            medium_term_trend * self.timeframe_weights['medium'] +
            long_term_trend * self.timeframe_weights['long']
        )
        
        # 2. Enhanced momentum indicators
        momentum_trend = self._calculate_momentum_trend(df, candle_index)
        
        # 3. Price vs moving averages using all 3 timeframes
        price_vs_sma_short = (current_price - sma_short) / sma_short if sma_short > 0 else 0.0
        price_vs_sma_medium = (current_price - sma_medium) / sma_medium if sma_medium > 0 else 0.0
        price_vs_sma_long = (current_price - sma_long) / sma_long if sma_long > 0 else 0.0
        
        ma_trend = (
            price_vs_sma_short * self.timeframe_weights['short'] + 
            price_vs_sma_medium * self.timeframe_weights['medium'] + 
            price_vs_sma_long * self.timeframe_weights['long']
        )
        
        # Normalize using long-term market extremes if available
        if self.extremes_calculator and hasattr(self.extremes_calculator, 'extremes'):
            ma_trend = self.extremes_calculator.normalize_value(ma_trend, 'price_vs_sma', 'weighted', 'directional')
        
        # 4. MACD trend
        macd_trend = self._calculate_macd_trend(df, candle_index)
        
        # 5. RSI trend
        rsi_trend = self._calculate_rsi_trend(df, candle_index)
        
        # Debug: Check for NaN values in components
        if self.debug:
            self.print(f"DEBUG Trend Components:")
            self.print(f"  multi_timeframe_trend: {multi_timeframe_trend}")
            self.print(f"  momentum_trend: {momentum_trend}")
            self.print(f"  ma_trend: {ma_trend}")
            self.print(f"  macd_trend: {macd_trend}")
            self.print(f"  rsi_trend: {rsi_trend}")
        
        # All components should be valid since we ensure enough historical data
        
        # Combine all indicators with configurable weights - no clipping to preserve full information
        trend_strength = (
            multi_timeframe_trend * self.indicator_weights['multi_timeframe'] +
            momentum_trend * self.indicator_weights['momentum'] +
            ma_trend * self.indicator_weights['moving_averages'] +
            macd_trend * self.indicator_weights['macd'] +
            rsi_trend * self.indicator_weights['rsi']
        )
        
        return trend_strength
    
    def _calculate_trend(self, df: pd.DataFrame, candle_index: int, lookback_window: int) -> float:
        # Use data from candle_index-min_candles_needed to candle_index for short-term trend (oldest-first data)
        start_idx = candle_index - lookback_window + 1
        recent_prices = df['close'].iloc[start_idx:candle_index+1]
        
        # Linear regression slope
        x = np.arange(len(recent_prices))
        y = recent_prices.values
        if len(x) > 1:
            slope = np.polyfit(x, y, 1)[0]
        else:
            slope = 0.0
        
        # Normalize slope to -1 to 1 range with guards
        price_range = recent_prices.max() - recent_prices.min()
        if price_range <= 1e-12 or len(recent_prices) <= 1:
            return 0.0
        denom = max(price_range / len(recent_prices), 1e-12)
        normalized_slope = slope / denom
        return float(normalized_slope) if np.isfinite(normalized_slope) else 0.0
    
    def _normalize_indicator(self, value: float, historical_values: pd.Series, method: str = 'zscore') -> float:
        """Normalize an indicator value to a standard scale without clipping"""
        if len(historical_values) < 10:  # Need minimum data for normalization
            return value
            
        if method == 'zscore':
            # Z-score normalization: (value - mean) / std
            mean_val = historical_values.mean()
            std_val = historical_values.std()
            if std_val > 0:
                return (value - mean_val) / std_val
            else:
                return 0.0
        
        elif method == 'percentile':
            # Percentile ranking: 0-1 scale
            return historical_values.rank(pct=True).iloc[-1] if value in historical_values else 0.5
            
        elif method == 'minmax':
            # Min-max normalization: (value - min) / (max - min)
            min_val = historical_values.min()
            max_val = historical_values.max()
            if max_val > min_val:
                return (value - min_val) / (max_val - min_val)
            else:
                return 0.5
                
        else:
            return value

    def _calculate_momentum_trend(self, df: pd.DataFrame, candle_index: int) -> float:
        """Calculate momentum-based trend using multiple indicators - no clipping to preserve full information"""
        momentum_factors = []
        
        # 1. Rate of Change (ROC) using all 3 timeframes
        roc_short = df['roc_short'].iloc[candle_index]
        roc_medium = df['roc_medium'].iloc[candle_index]
        roc_long = df['roc_long'].iloc[candle_index]
        
        # Weighted ROC using 50/30/20 weights - normalize using long-term extremes
        roc_trend = (roc_short * self.timeframe_weights['short'] +
                     roc_medium * self.timeframe_weights['medium'] +
                     roc_long * self.timeframe_weights['long'])
        
        # Normalize using long-term market extremes if available
        if self.extremes_calculator and hasattr(self.extremes_calculator, 'extremes'):
            roc_trend = self.extremes_calculator.normalize_value(roc_trend, 'roc', 'weighted', 'directional')
            if self.debug:
                self.print(f"ROC Trend (normalized -1:1): {roc_trend}")
        else:
            if self.debug:
                self.print(f"ROC Trend (raw): {roc_trend}")
        momentum_factors.append(roc_trend)
        
        # 2. Momentum indicator using all 3 timeframes
        momentum_short = df['momentum_short'].iloc[candle_index]
        momentum_medium = df['momentum_medium'].iloc[candle_index]
        momentum_long = df['momentum_long'].iloc[candle_index]
        
        # Weighted momentum using 50/30/20 weights - normalize using long-term extremes
        momentum = (momentum_short * self.timeframe_weights['short'] +
                    momentum_medium * self.timeframe_weights['medium'] +
                    momentum_long * self.timeframe_weights['long'])
        
        # Normalize using long-term market extremes if available
        if self.extremes_calculator and hasattr(self.extremes_calculator, 'extremes'):
            momentum = self.extremes_calculator.normalize_value(momentum, 'momentum', 'weighted', 'directional')
            if self.debug:
                self.print(f"Momentum (normalized -1:1): {momentum}")
        else:
            if self.debug:
                self.print(f"Momentum (raw): {momentum}")
        momentum_factors.append(momentum)
        
        # 3. Price acceleration (second derivative) using all 3 timeframes
        short_window = self.indicators_params['short'] * 3  # 60 candles for acceleration
        medium_window = self.indicators_params['medium'] * 3  # 180 candles for acceleration
        long_window = self.indicators_params['long'] * 3  # 360 candles for acceleration

        start_idx_short = max(0, candle_index - short_window + 1)
        start_idx_medium = max(0, candle_index - medium_window + 1)
        start_idx_long = max(0, candle_index - long_window + 1)

        recent_prices_short = df['close'].iloc[start_idx_short:candle_index+1]
        recent_prices_medium = df['close'].iloc[start_idx_medium:candle_index+1]
        recent_prices_long = df['close'].iloc[start_idx_long:candle_index+1]
        
        # Calculate acceleration for each timeframe
        acceleration_short = 0.0
        acceleration_medium = 0.0
        acceleration_long = 0.0
        
        if len(recent_prices_short) >= 3:
            x_short = np.arange(len(recent_prices_short))
            y_short = recent_prices_short.values
            acceleration_short = np.polyfit(x_short, y_short, 2)[0] * 2
            
        if len(recent_prices_medium) >= 3:
            x_medium = np.arange(len(recent_prices_medium))
            y_medium = recent_prices_medium.values
            acceleration_medium = np.polyfit(x_medium, y_medium, 2)[0] * 2
            
        if len(recent_prices_long) >= 3:
            x_long = np.arange(len(recent_prices_long))
            y_long = recent_prices_long.values
            acceleration_long = np.polyfit(x_long, y_long, 2)[0] * 2
        
        # Weighted acceleration using 50/30/20 weights - normalize using long-term extremes
        acceleration = (acceleration_short * self.timeframe_weights['short'] +
                        acceleration_medium * self.timeframe_weights['medium'] +
                        acceleration_long * self.timeframe_weights['long'])
        
        # Normalize using long-term market extremes if available
        if self.extremes_calculator and hasattr(self.extremes_calculator, 'extremes'):
            acceleration = self.extremes_calculator.normalize_value(acceleration, 'acceleration', 'weighted', 'directional')
            if self.debug:
                self.print(f"Acceleration (normalized -1:1): {acceleration}")
        else:
            if self.debug:
                self.print(f"Acceleration (raw): {acceleration}")
        momentum_factors.append(acceleration)
        
        # 4. Volume-weighted momentum using all 3 timeframes
        volume_ratio_short = df['volume_ratio_short'].iloc[candle_index]
        volume_ratio_medium = df['volume_ratio_medium'].iloc[candle_index]
        volume_ratio_long = df['volume_ratio_long'].iloc[candle_index]
        
        # Calculate volume factors - no clipping to preserve full information
        volume_factor_short = (volume_ratio_short - 1) if not pd.isna(volume_ratio_short) else 0.0
        volume_factor_medium = (volume_ratio_medium - 1) if not pd.isna(volume_ratio_medium) else 0.0
        volume_factor_long = (volume_ratio_long - 1) if not pd.isna(volume_ratio_long) else 0.0
        
        # Weighted volume factor using 50/30/20 weights - normalize using long-term extremes
        volume_factor = (volume_factor_short * self.timeframe_weights['short'] +
                         volume_factor_medium * self.timeframe_weights['medium'] +
                         volume_factor_long * self.timeframe_weights['long'])
        
        # Normalize using long-term market extremes if available
        if self.extremes_calculator and hasattr(self.extremes_calculator, 'extremes'):
            volume_factor = self.extremes_calculator.normalize_value(volume_factor, 'volume_factor', 'weighted', 'strength')
            if self.debug:
                self.print(f"Volume Factor (normalized 0:1): {volume_factor}")
        else:
            if self.debug:
                self.print(f"Volume Factor (raw): {volume_factor}")
        momentum_factors.append(volume_factor)
        
        # Combine momentum factors - no clipping to preserve full information
        if momentum_factors:
            return np.mean(momentum_factors)
        else:
            return 0.0
                
    
    def _calculate_macd_trend(self, df: pd.DataFrame, candle_index: int) -> float:
        """Calculate enhanced MACD trend"""
        macd_current = df['macd'].iloc[candle_index]
        macd_signal = df['macd_signal'].iloc[candle_index]
        
        # MACD line vs signal line
        macd_cross = 1.0 if macd_current > macd_signal else -1.0
        
        # MACD histogram trend (last 5 periods)
        macd_hist_window = self.indicators_params['macd_signal']  # 9 periods
        start_idx = candle_index - macd_hist_window + 1
        
        hist_trend = df['macd_histogram'].iloc[start_idx:candle_index+1].diff().mean()  # Get data up to this candle
        
        # MACD momentum (change over time)
        macd_momentum_window = self.indicators_params['macd_signal'] * 2  # 18 periods
        macd_shifted = df['macd'].iloc[candle_index - macd_momentum_window]
        macd_momentum = 0.0 if abs(macd_shifted) <= 1e-12 else (macd_current - macd_shifted) / abs(macd_shifted)
        
        # Normalize using long-term market extremes if available
        if self.extremes_calculator and hasattr(self.extremes_calculator, 'extremes'):
            hist_trend = self.extremes_calculator.normalize_value(hist_trend, 'macd', 'histogram_trend', 'directional')
            macd_momentum = self.extremes_calculator.normalize_value(macd_momentum, 'macd', 'momentum', 'directional')
            if self.debug:
                self.print(f"MACD Histogram Trend (normalized -1:1): {hist_trend}")
                self.print(f"MACD Momentum (normalized -1:1): {macd_momentum}")
        else:
            if self.debug:
                self.print(f"MACD Histogram Trend (raw): {hist_trend}")
                self.print(f"MACD Momentum (raw): {macd_momentum}")
        # Combine MACD factors
        macd_trend = (macd_cross * 0.4 + 
                      hist_trend * 0.3 + 
                      macd_momentum * 0.3)
        return macd_trend
    
    def _calculate_rsi_trend(self, df: pd.DataFrame, candle_index: int) -> float:
        """Calculate enhanced RSI trend using all 3 timeframes - no clipping to preserve full information"""
        rsi_short = df['rsi_short'].iloc[candle_index]
        rsi_medium = df['rsi_medium'].iloc[candle_index]
        rsi_long = df['rsi_long'].iloc[candle_index]
        
        # Check for NaN values in RSI components
        if np.isnan(rsi_short) or np.isnan(rsi_medium) or np.isnan(rsi_long):
            if self.debug:
                self.print(f"WARNING: NaN in RSI components: short={rsi_short}, medium={rsi_medium}, long={rsi_long}")
            return 0.0  # Return neutral value instead of NaN
        
        # Weighted RSI using 50/30/20 weights
        rsi_current = (rsi_short * self.timeframe_weights['short'] +
                       rsi_medium * self.timeframe_weights['medium'] +
                       rsi_long * self.timeframe_weights['long'])
        
        # Final NaN check
        if np.isnan(rsi_current):
            if self.debug:
                self.print(f"WARNING: NaN in weighted RSI current: {rsi_current}")
            return 0.0
        
        # RSI level trend (distance from neutral 50)
        rsi_level = (rsi_current - 50)  # Keep full range, don't divide by 50
        
        # Normalize RSI level using long-term market extremes if available
        if self.extremes_calculator and hasattr(self.extremes_calculator, 'extremes'):
            rsi_level = self.extremes_calculator.normalize_value(rsi_level, 'rsi_level', 'weighted', 'directional')
            if self.debug:
                self.print(f"RSI Level (normalized -1:1): {rsi_level}")
        else:
            if self.debug:
                self.print(f"RSI Level (raw): {rsi_level}")
        
        # RSI momentum (change over time) using long-term RSI for stability
        rsi_momentum_window = self.indicators_params['long']  # Use long timeframe for momentum
        if candle_index >= rsi_momentum_window:
            rsi_momentum = rsi_current - df['rsi_long'].iloc[candle_index - rsi_momentum_window]
        else:
            rsi_momentum = 0
        
        # RSI divergence detection (simplified) using all 3 timeframes
        rsi_divergence_window = self.indicators_params['medium'] * 2  # 120 periods
        if candle_index >= rsi_divergence_window:
            start_idx = candle_index - rsi_divergence_window + 1
            price_high = df['close'].iloc[start_idx:candle_index+1].max()
            rsi_high = df['rsi_long'].iloc[start_idx:candle_index+1].max()
            current_price = df['close'].iloc[candle_index]
            
            # Bearish divergence: price higher but RSI lower - no arbitrary thresholds
            if current_price > price_high * 0.98 and rsi_current < rsi_high * 0.9:
                divergence_factor = -0.3
            # Bullish divergence: price lower but RSI higher - no arbitrary thresholds
            elif current_price < df['close'].iloc[start_idx:candle_index+1].min() * 1.02 and rsi_current > df['rsi_long'].iloc[start_idx:candle_index+1].min() * 1.1:
                divergence_factor = 0.3
            else:
                divergence_factor = 0
        else:
            divergence_factor = 0
        
        # Combine RSI factors - no clipping to preserve full information
        rsi_trend = (rsi_level * 0.5 + rsi_momentum * 0.3 + divergence_factor * 0.2)
        return rsi_trend
    
    def determine_market_regime(self, df: pd.DataFrame, volatility_score: float, trend_strength: float) -> MarketRegime:
        """Determine market regime using weighted probabilistic scoring"""
        min_candles_needed = self.lookback_size  # 360 candles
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
        if self.debug:
            self.print(f"Regime Scores: {regime_scores}")
            self.print(f"Selected Regime: {best_regime}")
            self.print(f"Last Regime: {self.last_regime[0] if self.last_regime else 'None'}")
            self.print(f"Last Regime Score: {self.last_regime[1] if self.last_regime else 'None'}")
            self.print(f"Best Score: {best_score}")
            self.print(f"Best Regime: {best_regime}")
            self.print(f"Last Regime: {self.last_regime[0] if self.last_regime else 'None'}")
            self.print(f"Last Regime Score: {self.last_regime[1] if self.last_regime else 'None'}")
            self.print(f"Best Score: {best_score}")
        # self.print(f"Regime Scores: {regime_scores}")
        # self.print(f"Selected Regime: {best_regime}")
        # self.print(f"Last Regime: {self.last_regime[0] if self.last_regime else 'None'}\n")
        if hasattr(self, 'last_regime') and self.last_regime:
        # Require stronger signal to change regime
            if best_regime == self.last_regime[0]:
                return best_regime
            else:
                # Only change if confidence is significantly higher
                # self.print(f"Best Score: {best_score}, Last Regime Score: {self.last_regime[1] * 1.20}\n")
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
        """Calculate weighted scores for each market regime using full information - no clipping"""
        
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
        
        # Calculate context-aware scores for each regime - no clipping to preserve full information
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
                    # Use full values - no clipping
                    score += weights['volatility_score'] * volatility_score
                    score += weights['trend_strength'] * abs(trend_strength)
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
                    # Use full values - no clipping
                    score += weights['volatility_score'] * volatility_score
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
                    # Use full values - no clipping
                    score += weights['trend_strength'] * abs(trend_strength)
                    score += weights['directional_bias'] * max(0, directional_bias)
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
                    # Use full values - no clipping
                    score += weights['trend_strength'] * abs(trend_strength)
                    score += weights['directional_bias'] * max(0, -directional_bias)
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
                    # Use full values - no clipping
                    score += weights['volatility_stability'] * volatility_stability
                    score += weights['volatility_score'] * (1 - volatility_score)
                    score += weights['indicator_agreement'] * indicator_agreement
                    score += weights['trend_strength'] * (1 - abs(trend_strength))
            
            regime_scores[regime] = score
        
        # Ensure at least one regime gets a non-zero score
        if all(score == 0.0 for score in regime_scores.values()):
            # Smart fallback based on market context - no arbitrary thresholds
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
        
        # Apply balanced normalization - preserve relative differences
        max_score = max(regime_scores.values()) if regime_scores else 1.0
        
        if max_score > 0:
            # Numerically stable softmax: shift by max, clamp exponent argument, and guard temperature
            temperature = max(1e-6, 2.0)
            shift = max_score
            exp_scores = {}
            for regime, score in regime_scores.items():
                x = (score - shift) / temperature
                # Clamp to avoid overflow/underflow in exp
                x = max(-60.0, min(60.0, x))
                try:
                    exp_scores[regime] = math.exp(x)
                except OverflowError:
                    exp_scores[regime] = 0.0 if x < 0 else float('inf')
            sum_exp_scores = sum(v for v in exp_scores.values() if np.isfinite(v))
            # Normalize to probabilities
            if sum_exp_scores <= 0 or not np.isfinite(sum_exp_scores):
                n = len(regime_scores) if regime_scores else 1
                for regime in regime_scores:
                    regime_scores[regime] = 1.0 / n
            else:
                for regime in regime_scores:
                    val = exp_scores.get(regime, 0.0) / sum_exp_scores
                    regime_scores[regime] = float(val) if np.isfinite(val) else 0.0
        else:
            # If all scores are zero, give equal probability
            for regime in regime_scores:
                regime_scores[regime] = 1.0 / len(regime_scores)
        
        return regime_scores
    
    def _get_market_context(self, volatility_score: float, trend_strength: float, directional_bias: float) -> dict:
        """Get market context for better regime classification - no arbitrary thresholds"""
        
        # Determine if there's significant price movement - use full trend strength
        significant_price_movement = abs(trend_strength) > 0.1 or volatility_score > 0.5
        
        # Determine if direction is clear - use full directional bias
        clear_direction = abs(directional_bias) > 0.2
        
        # Determine if market is stable - use full volatility information
        stable_market = volatility_score < 0.3 and abs(trend_strength) < 0.1
        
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
            
        # Get values for the specific candle
        current_price = df['close'].iloc[candle_index]
        
        # Support and resistance levels - look back from candle_index
        start_idx = max(0, candle_index - self.indicators_params['long'])  # Look back up to 50 candles
        recent_support = df['support_long'].iloc[start_idx:candle_index+1].min()
        recent_resistance = df['resistance_long'].iloc[start_idx:candle_index+1].max()
        
        # Bollinger Bands
        bb_upper = df['bb_upper_long'].iloc[candle_index]
        bb_lower = df['bb_lower_long'].iloc[candle_index]
        
        # ATR-based targets
        atr = df['atr_long'].iloc[candle_index]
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
        """Calculate comprehensive confidence factors for regime determination using all 3 timeframes"""
        # Indicator agreement (how many indicators agree on direction)
        current_price = df['close'].iloc[candle_index]
        sma_short = df['sma_short'].iloc[candle_index]
        sma_medium = df['sma_medium'].iloc[candle_index]
        sma_long = df['sma_long'].iloc[candle_index]
        
        # Measure directional agreement across all indicators using all 3 timeframes
        bullish_signals = 0
        bearish_signals = 0
        total_signals = 0
        
        # 1. SMA Directional Signal using all 3 timeframes
        sma_short_signal = current_price > sma_short
        sma_medium_signal = current_price > sma_medium
        sma_long_signal = current_price > sma_long
        
        # Count signals with timeframe weights
        if sma_short_signal:
            bullish_signals += self.timeframe_weights['short']
        else:
            bearish_signals += self.timeframe_weights['short']
        total_signals += self.timeframe_weights['short']
        
        if sma_medium_signal:
            bullish_signals += self.timeframe_weights['medium']
        else:
            bearish_signals += self.timeframe_weights['medium']
        total_signals += self.timeframe_weights['medium']
        
        if sma_long_signal:
            bullish_signals += self.timeframe_weights['long']
        else:
            bearish_signals += self.timeframe_weights['long']
        total_signals += self.timeframe_weights['long']
        
        # 2. RSI Directional Signal using all 3 timeframes
        rsi_short = df['rsi_short'].iloc[candle_index]
        rsi_medium = df['rsi_medium'].iloc[candle_index]
        rsi_long = df['rsi_long'].iloc[candle_index]
        
        # Weighted RSI signals using 50/30/20 weights
        if rsi_short > 50:  # Bullish
            bullish_signals += self.timeframe_weights['short']
        else:  # Bearish
            bearish_signals += self.timeframe_weights['short']
        total_signals += self.timeframe_weights['short']
            
        if rsi_medium > 50:  # Bullish
            bullish_signals += self.timeframe_weights['medium']
        else:  # Bearish
            bearish_signals += self.timeframe_weights['medium']
        total_signals += self.timeframe_weights['medium']
            
        if rsi_long > 50:  # Bullish
            bullish_signals += self.timeframe_weights['long']
        else:  # Bearish
            bearish_signals += self.timeframe_weights['long']
        total_signals += self.timeframe_weights['long']
        
        # 3. MACD Directional Signal
        macd = df['macd'].iloc[candle_index]
        macd_signal = df['macd_signal'].iloc[candle_index]
        
        if macd > 0 and macd_signal > 0:  # Both positive (bullish)
            bullish_signals += 1
        elif macd < 0 and macd_signal < 0:  # Both negative (bearish)
            bearish_signals += 1
        total_signals += 1
        
        # 4. Volume Quality using all 3 timeframes
        volume_ratio_short = df['volume_ratio_short'].iloc[candle_index]
        volume_ratio_medium = df['volume_ratio_medium'].iloc[candle_index]
        volume_ratio_long = df['volume_ratio_long'].iloc[candle_index]
        
        if volume_ratio_short > 1.2:
            volume_quality_short = 1.0
        elif volume_ratio_short > 0.8:
            volume_quality_short = 0.8
        elif volume_ratio_short > 0.5:
            volume_quality_short = 0.5
        elif volume_ratio_short > 0.3:
            volume_quality_short = 0.2
        else:
            volume_quality_short = 0.0
            
        if volume_ratio_medium > 1.2:
            volume_quality_medium = 1.0
        elif volume_ratio_medium > 0.8:
            volume_quality_medium = 0.8
        elif volume_ratio_medium > 0.5:
            volume_quality_medium = 0.5
        elif volume_ratio_medium > 0.3:
            volume_quality_medium = 0.2
        else:
            volume_quality_medium = 0.0
                
        if volume_ratio_long > 1.2:
            volume_quality_long = 1.0
        elif volume_ratio_long > 0.8:
            volume_quality_long = 0.8
        elif volume_ratio_long > 0.5:
            volume_quality_long = 0.5
        elif volume_ratio_long > 0.3:
            volume_quality_long = 0.2
        else:
            volume_quality_long = 0.0
        
        volume_quality = (volume_quality_short * self.timeframe_weights['short'] +
                         volume_quality_medium * self.timeframe_weights['medium'] +
                         volume_quality_long * self.timeframe_weights['long'])
        
        # 5. Bollinger Bands Directional Signal using all 3 timeframes
        bb_upper_short = df['bb_upper_short'].iloc[candle_index]
        bb_lower_short = df['bb_lower_short'].iloc[candle_index]
        bb_middle_short = (bb_upper_short + bb_lower_short) / 2
        bb_width_short = bb_upper_short - bb_lower_short
        
        bb_upper_medium = df['bb_upper_medium'].iloc[candle_index]
        bb_lower_medium = df['bb_lower_medium'].iloc[candle_index]
        bb_middle_medium = (bb_upper_medium + bb_lower_medium) / 2
        bb_width_medium = bb_upper_medium - bb_lower_medium
        
        bb_upper_long = df['bb_upper_long'].iloc[candle_index]
        bb_lower_long = df['bb_lower_long'].iloc[candle_index]
        bb_middle_long = (bb_upper_long + bb_lower_long) / 2
        bb_width_long = bb_upper_long - bb_lower_long
        
        # Weighted BB signals using 50/30/20 weights
        if current_price > bb_middle_short:
            if current_price > bb_middle_short + bb_width_short * 0.3:  # Strong bullish
                bullish_signals += self.timeframe_weights['short'] * 2
            else:  # Moderate bullish
                bullish_signals += self.timeframe_weights['short']
        else:
            if current_price < bb_middle_short - bb_width_short * 0.3:  # Strong bearish
                bearish_signals += self.timeframe_weights['short'] * 2
            else:  # Moderate bearish
                bearish_signals += self.timeframe_weights['short']
        total_signals += self.timeframe_weights['short']
        
        if current_price > bb_middle_medium:
            if current_price > bb_middle_medium + bb_width_medium * 0.3:  # Strong bullish
                bullish_signals += self.timeframe_weights['medium'] * 2
            else:  # Moderate bullish
                bullish_signals += self.timeframe_weights['medium']
        else:
            if current_price < bb_middle_medium - bb_width_medium * 0.3:  # Strong bearish
                bearish_signals += self.timeframe_weights['medium'] * 2
            else:  # Moderate bearish
                bearish_signals += self.timeframe_weights['medium']
        total_signals += self.timeframe_weights['medium']
        
        if current_price > bb_middle_long:
            if current_price > bb_middle_long + bb_width_long * 0.3:  # Strong bullish
                bullish_signals += self.timeframe_weights['long'] * 2
            else:  # Moderate bullish
                bullish_signals += self.timeframe_weights['long']
        else:
            if current_price < bb_middle_long - bb_width_long * 0.3:  # Strong bearish
                bearish_signals += self.timeframe_weights['long'] * 2
            else:  # Moderate bearish
                bearish_signals += self.timeframe_weights['long']
        total_signals += self.timeframe_weights['long']
        
        # BB Quality using weighted average of all 3 timeframes
        bb_quality_short = 0
        bb_quality_medium = 0
        bb_quality_long = 0
        
        if abs(current_price - bb_middle_short) < bb_width_short * 0.3:
            bb_quality_short = 1
        elif abs(current_price - bb_middle_short) < bb_width_short * 0.5:
            bb_quality_short = 0.5
            
        if abs(current_price - bb_middle_medium) < bb_width_medium * 0.3:
            bb_quality_medium = 1
        elif abs(current_price - bb_middle_medium) < bb_width_medium * 0.5:
            bb_quality_medium = 0.5
            
        if abs(current_price - bb_middle_long) < bb_width_long * 0.3:
            bb_quality_long = 1
        elif abs(current_price - bb_middle_long) < bb_width_long * 0.5:
            bb_quality_long = 0.5
        
        bb_quality = (bb_quality_short * self.timeframe_weights['short'] +
                     bb_quality_medium * self.timeframe_weights['medium'] +
                     bb_quality_long * self.timeframe_weights['long'])
        
        # Calculate directional agreement - no arbitrary fallback
        if total_signals > 0:
            # Check if majority of signals agree on direction
            if bullish_signals > bearish_signals:
                # Bullish majority
                directional_agreement = bullish_signals / total_signals
            elif bearish_signals > bullish_signals:
                # Bearish majority
                directional_agreement = bearish_signals / total_signals
            else:
                # Equal signals (mixed) - use actual ratio
                directional_agreement = max(bullish_signals, bearish_signals) / total_signals
        else:
            # No signals available - calculate from price action
            recent_prices = df['close'].iloc[candle_index-5:candle_index+1]
            price_momentum = (recent_prices.iloc[-1] - recent_prices.iloc[0]) / recent_prices.iloc[0]
            directional_agreement = abs(price_momentum) * 2 # Scale momentum to 0-2
        if self.debug:
            self.print(f"DEBUG: Price momentum: {price_momentum}")
            self.print(f"DEBUG: Directional agreement: {directional_agreement}")
            self.print(f"DEBUG: Total signals: {total_signals}")
        # Combine directional agreement with quality factors
        indicator_agreement = (directional_agreement * 0.7 + 
                             volume_quality * 0.15 + 
                             bb_quality * 0.15)
        
        # Volatility stability (lower volatility = higher confidence) - no clipping
        volatility_score = self.calculate_volatility_score(df, candle_index)

        # self.print(f"DEBUG: Volatility score: {volatility_score}\n\n")
        volatility_stability = 1 - volatility_score
        
        # Calculate directional bias for regime determination - no clipping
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
        """Calculate real volatility thresholds from historical data using all 3 timeframes"""
        # Calculate rolling volatility over different periods
        returns = df['close'].pct_change().dropna()
        
        # 20-period (1 hour) volatility
        vol_short = returns.rolling(window=self.indicators_params['short']).std() * 100  # Convert to percentage
        # 60-period (3 hours) volatility  
        vol_medium = returns.rolling(window=self.indicators_params['medium']).std() * 100
        # 120-period (6 hours) volatility
        vol_long = returns.rolling(window=self.indicators_params['long']).std() * 100
        
        # Calculate percentiles for normalization using weighted average of all 3 timeframes
        vol_short_percentiles = vol_short.dropna().quantile([0.1, 0.25, 0.5, 0.75, 0.9, 0.95, 0.99])
        vol_medium_percentiles = vol_medium.dropna().quantile([0.1, 0.25, 0.5, 0.75, 0.9, 0.95, 0.99])
        vol_long_percentiles = vol_long.dropna().quantile([0.1, 0.25, 0.5, 0.75, 0.9, 0.95, 0.99])
        
        # Weighted percentiles using 50/30/20 weights
        high_vol_threshold = (vol_short_percentiles[0.95] * self.timeframe_weights['short'] +
                             vol_medium_percentiles[0.95] * self.timeframe_weights['medium'] +
                             vol_long_percentiles[0.95] * self.timeframe_weights['long'])
        
        low_vol_threshold = (vol_short_percentiles[0.25] * self.timeframe_weights['short'] +
                            vol_medium_percentiles[0.25] * self.timeframe_weights['medium'] +
                            vol_long_percentiles[0.25] * self.timeframe_weights['long'])
        
        medium_high_threshold = (vol_short_percentiles[0.75] * self.timeframe_weights['short'] +
                                vol_medium_percentiles[0.75] * self.timeframe_weights['medium'] +
                                vol_long_percentiles[0.75] * self.timeframe_weights['long'])
        
        max_volatility = (vol_short_percentiles[0.99] * self.timeframe_weights['short'] +
                         vol_medium_percentiles[0.99] * self.timeframe_weights['medium'] +
                         vol_long_percentiles[0.99] * self.timeframe_weights['long'])
        
        mean_volatility = (vol_short.dropna().mean() * self.timeframe_weights['short'] +
                          vol_medium.dropna().mean() * self.timeframe_weights['medium'] +
                          vol_long.dropna().mean() * self.timeframe_weights['long'])
        
        thresholds = {
            'low_volatility': low_vol_threshold,
            'medium_volatility': medium_high_threshold,
            'high_volatility': high_vol_threshold,
            'max_volatility': max_volatility,
            'vol_short_percentiles': vol_short_percentiles.to_dict(),
            'vol_medium_percentiles': vol_medium_percentiles.to_dict(),
            'vol_long_percentiles': vol_long_percentiles.to_dict(),
            'mean_volatility': mean_volatility,
            'std_volatility': vol_short.dropna().std()  # Use short-term for standard deviation
        }
        
        if self.debug:
            self.print(f"Calculated volatility thresholds from {len(vol_short.dropna())} data points:")
            self.print(f"  Low volatility (<25th percentile): {low_vol_threshold:.3f}%")
            self.print(f"  Medium volatility (<75th percentile): {medium_high_threshold:.3f}%")
            self.print(f"  High volatility (<95th percentile): {high_vol_threshold:.3f}%")
            self.print(f"  Extreme volatility (<99th percentile): {max_volatility:.3f}%")
            self.print(f"  Mean volatility: {mean_volatility:.3f}%")
        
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

    # def evaluate_prediction(self, prediction: PredictionResult, future_df: pd.DataFrame) -> PredictionEvaluation:
    #     """Evaluate how accurate a prediction was by comparing it to actual future data"""
    #     if len(future_df) < 5:  # Need at least some future data
    #         return None
            
    #     try:
    #         # Get actual future data
    #         future_prices = future_df['close'].values
    #         current_price = future_prices[0]
    #         future_price = future_prices[-1]
            
    #         # Calculate actual metrics
    #         actual_price_change = (future_price - current_price) / current_price
    #         actual_volatility = future_df['close'].pct_change().std()
            
    #         # 1. Regime Accuracy (0-1)
    #         regime_accuracy = self._evaluate_regime_accuracy(prediction, future_df)
            
    #         # 2. Trend Accuracy (0-1)
    #         trend_accuracy = self._evaluate_trend_accuracy(prediction, actual_price_change)
            
    #         # 3. Price Target Accuracy (0-1)
    #         price_target_accuracy = self._evaluate_price_target_accuracy(prediction, future_df)
            
    #         # 4. Overall Accuracy (weighted average)
    #         overall_accuracy = (
    #             regime_accuracy * 0.4 +
    #             trend_accuracy * 0.4 +
    #             price_target_accuracy * 0.2
    #         )
            
    #         return PredictionEvaluation(
    #             prediction=prediction,
    #             actual_price_change=actual_price_change,
    #             actual_volatility=actual_volatility,
    #             regime_accuracy=regime_accuracy,
    #             trend_accuracy=trend_accuracy,
    #             price_target_accuracy=price_target_accuracy,
    #             overall_accuracy=overall_accuracy,
    #             evaluation_period=len(future_df)
    #         )
            
    #     except Exception as e:
    #         self.print(f"Error evaluating prediction: {e}")
    #         return None
    
    # def _evaluate_regime_accuracy(self, prediction: PredictionResult, future_df: pd.DataFrame) -> float:
    #     """Evaluate how well we predicted the market regime"""
    #     try:
    #         # Calculate actual regime from future data
    #         future_volatility = future_df['close'].pct_change().std() * 100  # Convert to percentage
    #         future_trend = (future_df['close'].iloc[-1] - future_df['close'].iloc[0]) / future_df['close'].iloc[0]
            
    #         # Use real volatility thresholds if available, otherwise calculate them
    #         if self.volatility_thresholds is None:
    #             # Calculate thresholds from the full dataset if available
    #             if hasattr(self.client, 'df') and self.client.df is not None:
    #                 self.volatility_thresholds = self.calculate_volatility_thresholds(self.client.df)
    #             else:
    #                 # Calculate from the future data itself instead of arbitrary defaults
    #                 future_returns = future_df['close'].pct_change().dropna()
    #                 future_vol_std = future_returns.std() * 100
    #                 self.volatility_thresholds = {
    #                     'low_volatility': future_vol_std * 0.5,
    #                     'medium_volatility': future_vol_std * 1.0,
    #                     'high_volatility': future_vol_std * 2.0,
    #                     'max_volatility': future_vol_std * 3.0
    #                 }
            
    #         # Normalize volatility using real thresholds
    #         max_vol = self.volatility_thresholds['max_volatility']
    #         normalized_volatility = min(1.0, future_volatility / max_vol) if max_vol > 0 else 0.5
    #         normalized_trend = future_trend * 10 # Scale trend
            
    #         # Determine actual regime using real thresholds
    #         if normalized_volatility > 0.7:  # High volatility
    #             if abs(normalized_trend) > 0.5:
    #                 actual_regime = MarketRegime.BREAKOUT
    #             else:
    #                 actual_regime = MarketRegime.VOLATILE
    #         elif normalized_volatility < 0.3 and abs(normalized_trend) > 0.6:  # Low volatility with strong trend
    #             if normalized_trend > 0:
    #                 actual_regime = MarketRegime.TRENDING_UP
    #             else:
    #                 actual_regime = MarketRegime.TRENDING_DOWN
    #         else:
    #             actual_regime = MarketRegime.FLAT
            
    #         # Compare predicted vs actual regime
    #         if prediction.regime == actual_regime:
    #             return 1.0
    #         else:
#             return 0.0
        
    #     except Exception as e:
    #         self.print(f"Error evaluating regime accuracy: {e}")
    #         # Calculate from data instead of arbitrary 0.5
    #         try:
    #             if len(future_df) >= 3:
    #                 future_volatility = future_df['close'].pct_change().std() * 100
    #                 future_trend = (future_df['close'].iloc[-1] - future_df['close'].iloc[0]) / future_df['close'].iloc[0]
    #                 # Use actual data characteristics to estimate accuracy
    #                 return min(abs(future_volatility) * 0.1 + abs(future_trend) * 0.5, 0.8)
    #         except:
    #             pass
    #         return 0.4  # Conservative neutral value when no data available
    
    # def _evaluate_trend_accuracy(self, prediction: PredictionResult, actual_price_change: float) -> float:
    #     """Evaluate how well we predicted the trend direction"""
    #     try:
    #         # Normalize actual price change to -1 to 1 scale
    #         normalized_change = actual_price_change * 100 # Scale by 100
            
    #         # Compare predicted trend direction with actual
    #         predicted_trend = prediction.trend_strength
    #         actual_trend = normalized_change
            
    #         # Calculate accuracy based on direction agreement
    #         if (predicted_trend > 0.1 and actual_trend > 0.1) or (predicted_trend < -0.1 and actual_trend < -0.1):
    #             # Correct direction
    #             direction_accuracy = 1.0
    #         elif (predicted_trend > 0.1 and actual_trend < -0.1) or (predicted_trend < -0.1 and actual_trend > 0.1):
    #             # Wrong direction
    #             direction_accuracy = 0.0
    #         else:
    #             # Neutral prediction or small movements - calculate from actual movement size
    #             movement_size = abs(actual_trend)
    #             direction_accuracy = min(movement_size * 2, 0.8)  # Scale by actual movement
            
    #         # Calculate magnitude accuracy (how close the predicted magnitude was)
    #         magnitude_accuracy = 1.0 - min(1.0, abs(abs(predicted_trend) - abs(actual_trend)))
            
    #         # Combine direction and magnitude accuracy
    #         return (direction_accuracy * 0.7 + magnitude_accuracy * 0.3)
            
    #     except Exception as e:
    #         self.print(f"Error evaluating trend accuracy: {e}")
    #         # Calculate from data instead of arbitrary 0.5
    #         try:
    #             movement_size = abs(actual_price_change)
    #             return min(movement_size * 10, 0.6)  # Scale by actual movement
    #         except:
    #             pass
    #         return 0.4  # Conservative neutral value when no data available
    
    # def _evaluate_price_target_accuracy(self, prediction: PredictionResult, future_df: pd.DataFrame) -> float:
    #     """Evaluate how well our support/resistance levels held"""
    #     try:
    #         if not prediction.price_targets:
    #             # Calculate from price action instead of arbitrary 0.5
    #             if len(future_df) >= 3:
    #                 future_volatility = future_df['close'].pct_change().std() * 100
    #                 return min(future_volatility * 0.1, 0.6)  # Scale by volatility
    #             return 0.4  # Conservative neutral value when no data available
            
    #         support = prediction.price_targets.get('support')
    #         resistance = prediction.price_targets.get('resistance')
            
    #         if support is None or resistance is None:
    #             # Calculate from price action instead of arbitrary 0.5
    #             if len(future_df) >= 3:
    #                 future_volatility = future_df['close'].pct_change().std() * 100
    #                 return min(future_volatility * 0.1, 0.6)  # Scale by volatility
    #             return 0.4  # Conservative neutral value when no data available
            
    #         future_prices = future_df['close'].values
    #         current_price = future_prices[0]
            
    #         # Check if price broke through support or resistance
    #         min_price = future_prices.min()
    #         max_price = future_prices.max()
            
    #         # Calculate accuracy based on how well levels held
    #         support_held = min_price >= support  # NO tolerance
    #         resistance_held = max_price <= resistance  # NO tolerance
            
    #         if support_held and resistance_held:
    #             return 1.0  # Both levels held perfectly
    #         elif support_held or resistance_held:
    #             return 0.7  # One level held
    #         else:
    #             # Calculate how far price moved beyond levels
    #             support_break = max(0, (support - min_price) / support) if support > 0 else 0
    #             resistance_break = max(0, (max_price - resistance) / resistance) if resistance > 0 else 0
    #             max_break = max(support_break, resistance_break)
                
    #             return max(0.0, 1.0 - max_break * 2)  # Penalize based on break magnitude
                
    #     except Exception as e:
    #         self.print(f"Error evaluating price target accuracy: {e}")
    #         # Calculate from data instead of arbitrary 0.5
    #         try:
    #             if len(future_df) >= 3:
    #                 future_volatility = future_df['close'].pct_change().std() * 100
    #                 return min(future_volatility * 0.1, 0.6)  # Scale by volatility
    #         except:
    #             pass
    #         return 0.4  # Conservative neutral value when no data available
    
    # def get_evaluation_summary(self) -> str:
    #     """Get a summary of prediction accuracy"""
    #     if not self.evaluation_history:
    #         return "No evaluations available"
        
    #     evaluations = [e for e in self.evaluation_history if e is not None]
    #     if not evaluations:
    #         return "No valid evaluations available"
        
    #     # Calculate averages
    #     avg_overall = np.mean([e.overall_accuracy for e in evaluations])
    #     avg_regime = np.mean([e.regime_accuracy for e in evaluations])
    #     avg_trend = np.mean([e.trend_accuracy for e in evaluations])
    #     avg_price_target = np.mean([e.price_target_accuracy for e in evaluations])
        
    #     # Calculate success rates
    #     high_accuracy_count = sum(1 for e in evaluations if e.overall_accuracy > 0.7)
    #     success_rate = high_accuracy_count / len(evaluations)
    #     summary = f"Prediction Accuracy Summary:\n"
    #     summary += f"- Total Predictions Evaluated: {len(evaluations)}\n"
    #     summary += f"- Overall Accuracy: {avg_overall:.3f}\n"
    #     summary += f"- Regime Accuracy: {avg_regime:.3f}\n"
    #     summary += f"- Trend Accuracy: {avg_trend:.3f}\n"
    #     summary += f"- Price Target Accuracy: {avg_price_target:.3f}\n"
    #     summary += f"- Success Rate (>70% accuracy): {success_rate:.1%}\n"
    #     summary += f"\nRecent Evaluations (Last 10):\n"
    #     # Show recent evaluations
    #     for i, eval_result in enumerate(evaluations[-10:]):
    #         summary += f"  {i+1:2d}. Overall: {eval_result.overall_accuracy:.3f} | "
    #         summary += f"Regime: {eval_result.regime_accuracy:.3f} | "
    #         summary += f"Trend: {eval_result.trend_accuracy:.3f} | "
    #         summary += f"Price: {eval_result.price_target_accuracy:.3f}\n"
        
    #     return summary
    
    
    # def evaluate_historical_predictions(self, full_df: pd.DataFrame, evaluation_period: int = 20) -> List[PredictionEvaluation]:
    #     """Evaluate all historical predictions against actual future data"""
    #     evaluations = []
        
    #     # Need enough data for evaluation
    #     if len(full_df) < evaluation_period + self.lookback_size:  # 120 for initial indicators
    #         self.print("Not enough data for evaluation")
    #         return evaluations
        
    #     start_idx = self.lookback_size  # Start after we have enough data for indicators
    #     end_idx = len(full_df) - evaluation_period  # Leave enough future data for evaluation
        
    #     self.print(f"Evaluating predictions from index {start_idx} to {end_idx}")
        
    #     for i in range(start_idx, end_idx):
    #         if i % 100 == 0:  # Progress indicator
    #             self.print(f"Evaluating prediction {i-start_idx+1}/{end_idx-start_idx}")
            
    #         try:
    #             # Get historical data up to this point
    #             historical_df = full_df.iloc[:i+1]
                
    #             # Update client to provide only historical data
    #             if hasattr(self.client, 'df'):
    #                 self.client.df = historical_df
                
    #             # Make prediction
    #             prediction = self.predict()
                
    #             # Get future data for evaluation
    #             future_df = full_df.iloc[i+1:i+1+evaluation_period]
                
    #             # Evaluate prediction
    #             evaluation = self.evaluate_prediction(prediction, future_df)
                
    #             if evaluation:
    #                 evaluations.append(evaluation)
                    
    #         except Exception as e:
    #             self.print(f"Error evaluating prediction at index {i}: {e}")
    #             continue
        
    #     # Store evaluations
    #     self.evaluation_history.extend(evaluations)
        
    #     return evaluations
    

    