from multiprocessing.reduction import DupFd
import numpy as np
from numpy._core.numerictypes import long
import pandas as pd
from typing import List, Dict
import configparser
import sys
from core.enums import PredictionResult, indicators_windows, Candle, macd_weights, rsi_weights
from core.enums import volatility_score_weights, indicator_weights
import datetime
import inspect
import math
import time
from core.telegram import Telegram, TG_Groups
from core.log import write_log
from c_prediction_wrapper import CPredictionModule


config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']

telegram = Telegram()

class PredictionModule:
 
    def __init__(self, compute_data_df: dict[str, pd.DataFrame], tests: bool = False, extremes_calculator=None):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.debug = False
        self.timeframe = int(settings['SHORT_TIMEFRAME'])
        self.coin = settings['COIN']
        # Timeframe minutes per frame — used in _predict_single_candle to exclude
        # partially-built higher-timeframe candles from backtest slices (lookahead guard).
        self.frame_timeframes: dict[str, int] = {
            'short': int(settings['SHORT_TIMEFRAME']),
            'medium': int(settings['MEDIUM_TIMEFRAME']),
            'long': int(settings['LONG_TIMEFRAME']),
            'global': int(settings['GLOBAL_TIMEFRAME']),
        }
        self.indicators_windows = indicators_windows.copy()
        self.macd_weights = macd_weights
        self.rsi_weights = rsi_weights
        self.lookback_size = self.get_lookback_size_candles()
        self.extremes_calculator = extremes_calculator
        if tests:
            self.compute_data_df = compute_data_df
        else:
            self.compute_data_df = self.get_start_dataframe(compute_data_df, tests)
            if self.extremes_calculator:
                self.extremes = self._initialize_extremes()
        self.last_prediction = None
        self.c_module = None  # C prediction engine (lazily initialized on first predict)
        self.prediction_history = []
        self.evaluation_history = []  # Store evaluation results
        self.volatility_thresholds = None  # Will be calculated from real data
        # Track last candle timestamp per frame (short/medium/long/global) for incremental updates.
        # Using a single shared last_index breaks multi-timeframe streaming updates.
        self.last_index_by_frame: dict[str, pd.Timestamp | None] = {}
        self.indicator_weights = indicator_weights
        self.volatility_score_weights = volatility_score_weights
        self.updates_num = 0
        # Volume should usually act as *confirmation* (strength), not direction.
        # We implement it as a multiplier on the directional momentum core:
        #   momentum_with_volume = momentum_core * (1 + alpha * tanh(volume_activity))
        # Where volume_activity ~ (volume_ratio - 1) normalized to ~[-1, 1].
        self.volume_confirmation_alpha = float(settings['VOLUME_CONFIRMATION_ALPHA'])

    def _init_c_module(self):
        """Lazily initialize the C prediction module after extremes are ready."""
        if self.c_module is not None:
            return
        from market_extremes_calculator import MarketExtremesCalculator
        c_mex = MarketExtremesCalculator()
        c_mex.extremes = self.extremes_calculator.extremes if self.extremes_calculator else {}
        self.c_module = CPredictionModule(
            compute_data_df=self.compute_data_df,
            tests=True,
            extremes_calculator=c_mex,
        )
        self.print("C prediction module initialized successfully")

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        write_log(self.file_name, line_number, *args, **kwargs)

    @staticmethod
    def get_lookback_size_candles() -> int:
        windows = indicators_windows.copy()
        global_w = windows['global']
        global_timeframe = int(config['SETTINGS']['GLOBAL_TIMEFRAME'])
        short_timeframe = int(config['SETTINGS']['SHORT_TIMEFRAME'])
        lookback_size = (global_w * 5) * global_timeframe / short_timeframe
        return int(lookback_size)

    def get_start_dataframe(self, dataframe: dict[str, pd.DataFrame], tests: bool = False) -> dict[str, pd.DataFrame]:
        """Get candles and convert to pandas DataFrame with technical indicators"""

        if tests or dataframe == {}:
            return dataframe
        if self.debug:
            self.print(f"get_start_candles_dataframe: received {len(dataframe['short'])} candles")
        
        # Remove duplicates BEFORE filtering invalid timestamps
        # This ensures we don't have duplicate timestamps in the dataframe
        duplicates_before = dataframe['short'].index.duplicated().sum()
        if duplicates_before > 0:
            if self.debug:
                self.print(f"WARNING: Found {duplicates_before} duplicate timestamps, removing (keeping last)")
            dataframe['short'] = dataframe['short'][~dataframe['short'].index.duplicated(keep='last')]
        
        # Filter out invalid timestamps (NaT, 1970-01-01, or future dates)
        now = pd.Timestamp.now()
        min_valid_date = pd.Timestamp('2020-01-01')
        valid_mask = (
            dataframe['short'].index.notna() & 
            (dataframe['short'].index >= min_valid_date) & 
            (dataframe['short'].index <= now)
        )
        invalid_count = (~valid_mask).sum()
        if invalid_count > 0:
            if self.debug:
                self.print(f"WARNING: Filtering out {invalid_count} rows with invalid timestamps")
                invalid_samples = dataframe['short'][~valid_mask].head(5)
                self.print(f"  Sample invalid timestamps: {invalid_samples.index.tolist()}")
            dataframe['short'] = dataframe['short'][valid_mask]
        
        # Sort by timestamp to ensure oldest-first order (newest at the end)
        dataframe['short'] = dataframe['short'].sort_index()
        
        if self.debug:
            self.print(f"get_start_candles_dataframe: after filtering and sorting: {len(dataframe)} rows")
            if len(dataframe['short']) > 0:
                self.print(f"  First timestamp: {dataframe['short'].index[0]}, Last timestamp: {dataframe['short'].index[-1]}")
        
        # Add technical indicators
        for frame in dataframe.keys():
            self._add_technical_indicators(dataframe[frame], frame)
        
        if self.debug:
            self.print(f"get_start_candles_dataframe: after adding indicators: {len(dataframe)} rows")
        
        return dataframe
    
    def _add_technical_indicators(self, df: pd.DataFrame, dataframe_type: str = 'short'):
        """Add various technical indicators to the DataFrame"""
        window_size = self.indicators_windows[dataframe_type]
        window_short = window_size * 0.4
        macd_signal_window = self.indicators_windows['macd_signal']
        
        # Simple moving averages
        df['sma'] = df['close'].rolling(window=window_size).mean()
        # Exponential moving averages (use adjust=False for consistency with incremental updates)
        df['ema'] = df['close'].ewm(span=window_size, adjust=False).mean()
        df['ema_short'] = df['close'].ewm(span=window_short, adjust=False).mean()
        
        # MACD (using short/long EMAs) (Moving Average Convergence Divergence)
        df['macd'] = df['ema_short'] - df['ema']
        df['macd_signal'] = df['macd'].ewm(span=macd_signal_window, adjust=False).mean()
        df['macd_histogram'] = df['macd'] - df['macd_signal']
        
        # RSI (try both 10 and 20) - with better error handling
        delta = df['close'].diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=window_size).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=window_size).mean()
        rs = gain / loss  # Avoid division by zero
        df['rsi'] = 100 - (100 / (1 + rs))
        
        # Bollinger Bands
        # Explicitly use ddof=1 (sample std) to match C implementation
        df['bb_middle'] = df['close'].rolling(window=window_size).mean()
        bb_std = df['close'].rolling(window=window_size).std(ddof=1)
        df['bb_upper'] = df['bb_middle'] + (bb_std * 2)
        df['bb_lower'] = df['bb_middle'] - (bb_std * 2)
        df['bb_width'] = (df['bb_upper'] - df['bb_lower']) / df['bb_middle']
        
        # ATR (window 30) - Fixed for oldest-first data
        high_low = df['high'] - df['low']
        # For oldest-first data, previous close is at index -1
        high_close = np.abs(df['high'] - df['close'].shift(1))  # Use shift(1) for oldest-first
        low_close = np.abs(df['low'] - df['close'].shift(1))    # Use shift(1) for oldest-first
        true_range = np.maximum(high_low, np.maximum(high_close, low_close))
        df['atr'] = true_range.rolling(window=window_size).mean()
        
        # Volume simple moving averages
        df['volume_sma'] = df['volume_usd'].rolling(window=window_size).mean()

        # Volume ratio (volume / sma)
        df['volume_ratio'] = df['volume_usd'] / df['volume_sma']

        # Price momentum - Fixed for oldest-first data
        # For oldest-first data, we need to get past price using shift(window)
        df['momentum'] = df['close'] - df['close'].shift(window_size)  # Use shift(window) for oldest-first
        df['roc'] = (df['close'] - df['close'].shift(window_size)) / df['close'].shift(window_size)
        
        # Support and Resistance levels (use 20 for short-term context)
        df['support'] = df['low'].rolling(window=window_size).min()
        df['resistance'] = df['high'].rolling(window=window_size).max()
        # df = df.dropna()
        self.print(f"All indicators added to dataframe")
        return df
    
    def _update_indicators_for_last_row(self, dataframe_type: str = 'short'):
        """Update technical indicators only for the latest candle"""
        # compute_data_df is a dict-of-dataframes in live/backtest mode.
        df = self.compute_data_df[dataframe_type]
        if df is None or df.empty:
            self.print(f"DataFrame {dataframe_type} is empty")
            return
        last_idx = df.index[-1]

        window_size = self.indicators_windows[dataframe_type]
        short_window = window_size * 0.4
        macd_signal_window = self.indicators_windows['macd_signal']

        close_series = df['close']
        high_series = df['high']
        low_series = df['low']
        volume_usd_series = df['volume_usd']

        def tail(series: pd.Series, window: int) -> pd.Series:
            window = min(window, len(series))
            return series.iloc[-window:]

        def compute_sma(window: int) -> float:
            return tail(close_series, window).mean()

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
        indicators['sma'] = compute_sma(window_size)
        # Exponential moving averages - using manual recursive method to maintain infinite history
        # This avoids "resetting" the EMA when the dataframe is trimmed (truncating early history)
        
        # Get previous EMA values (from the second to last row, which was the last row before this update)
        # If dataframe was trimmed, this row still exists as long as max_rows >= 2
        if len(df) > 1:
            prev_row = df.iloc[-2]
            prev_ema = prev_row.get('ema', np.nan)
            prev_ema_short = prev_row.get('ema_short', np.nan)
            prev_macd_signal = prev_row.get('macd_signal', np.nan)
        else:
            # Fallback for very first candle or if data is missing
            prev_ema = np.nan
            prev_ema_short = np.nan
            prev_macd_signal = np.nan

        current_price = close_series.iloc[-1]

        def calculate_recursive_ema(current_val, prev_ema_val, span):
            alpha = 2.0 / (span + 1.0)
            if pd.isna(prev_ema_val):
                # If no previous history, use current value (standard EMA initialization)
                # Or try to use ewm() on the limited window if available, but manual init is cleaner for consistency
                # Check if we can get a better seed from ewm on the current window?
                # If prev_ema is NaN, it means we are at the start of the dataframe or it wasn't computed.
                # Using ewm() on the full available series is safer for initialization.
                return close_series.ewm(span=span, adjust=False).mean().iloc[-1]
            else:
                return (current_val * alpha) + (prev_ema_val * (1.0 - alpha))

        indicators['ema_short'] = calculate_recursive_ema(current_price, prev_ema_short, short_window)
        indicators['ema'] = calculate_recursive_ema(current_price, prev_ema, window_size)
        # MACD and signal
        macd_value = indicators['ema_short'] - indicators['ema']
        indicators['macd'] = macd_value
        # Calculate MACD signal recursively
        # Note: MACD signal is EMA of MACD line.
        indicators['macd_signal'] = calculate_recursive_ema(macd_value, prev_macd_signal, macd_signal_window)
        indicators['macd_histogram'] = macd_value - indicators['macd_signal']
        # RSI values
        indicators['rsi'] = compute_rsi(window_size)
        # Bollinger Bands
        bb_middle, bb_upper, bb_lower, bb_width = compute_bb(window_size)
        indicators.update({
            'bb_middle': bb_middle,
            'bb_upper': bb_upper,
            'bb_lower': bb_lower,
            'bb_width': bb_width,
        })
        # ATR values
        indicators['atr'] = compute_atr(window_size)
        # Volume averages and ratios
        volume_sma = compute_volume_sma(window_size)
        indicators['volume_sma'] = volume_sma
        latest_volume = volume_usd_series.iloc[-1] if not volume_usd_series.empty else np.nan
        indicators['volume_ratio'] = (latest_volume / volume_sma) if pd.notna(volume_sma) and volume_sma != 0 else np.nan
        # Momentum and rate of change
        momentum, roc = compute_momentum(window_size)
        indicators['momentum'] = momentum
        indicators['roc'] = roc
        # Support and resistance
        indicators['support'] = tail(low_series, window_size).min()
        indicators['resistance'] = tail(high_series, window_size).max()
        for column, value in indicators.items():
            df.at[last_idx, column] = value
    
    def _initialize_extremes(self):
        """Initialize market extremes for normalization"""
        # Check if extremes are already set (e.g., passed from parent process)
        if self.extremes_calculator.extremes:
            self.print(f"Loaded existing extremes from calculator ({len(self.extremes_calculator.extremes)} groups)")
            return
        return self.extremes_calculator.fetch_and_calculate_extremes(self.compute_data_df)

    def _normalize_timestamp(self, timestamp) -> pd.Timestamp:
        if isinstance(timestamp, (pd.Timestamp, datetime.datetime)):
            return pd.to_datetime(timestamp, errors='coerce')
        else:
            ts_num = pd.to_numeric(timestamp, errors='coerce')
            probe = float(ts_num.iloc[0]) if hasattr(ts_num, 'iloc') else float(ts_num)
            # Infer unit by magnitude: ns ~1e18, ms ~1e12, s ~1e9
            if probe > 1e16:
                unit = 'ns'
            elif probe > 1e11:
                unit = 'ms'
            else:
                unit = 's'
            return pd.to_datetime(ts_num, unit=unit, errors='coerce')

    def extend_dataframe_with_candle(self, new_candle: Candle, frame: str = 'short') -> pd.DataFrame:
        """Extend the DataFrame with a new candle and calculate indicators efficiently"""
        # Convert new candle to DataFrame row
        # time_start = time.time()
        new_row = pd.DataFrame([{
            'timestamp': self._normalize_timestamp(new_candle.timestamp),
            'open': float(new_candle.open),
            'high': float(new_candle.high),
            'low': float(new_candle.low),
            'close': float(new_candle.close),
            'volume_coin': float(new_candle.volume_coin),
            'volume_usd': float(new_candle.volume_usd)
        }])
        if pd.isna(new_row['timestamp'].iloc[0]):
            message = f"WARNING: Received candle with invalid/NaT timestamp: {new_candle.timestamp}. Skipping."
            message  += f"High: {new_candle.high}, Low: {new_candle.low}, Close: {new_candle.close}, Volume Coin: {new_candle.volume_coin}, Volume USD: {new_candle.volume_usd}"
            self.print(message)
            telegram.send_message(message, TG_Groups.Alerts)
            return self.compute_data_df[frame]
        
        new_row.set_index('timestamp', inplace=True)

        # Expected interval is based on the frame's timeframe (in minutes). For seconds-frame, use 1s.
        def _expected_interval_seconds(frame_name: str) -> int:
            if frame_name == 'second':
                return 1
            key = f"{frame_name.upper()}_TIMEFRAME"
            try:
                minutes = int(settings[key])
            except Exception:
                minutes = int(settings['SHORT_TIMEFRAME'])
            return int(minutes * 60)

        expected_seconds = _expected_interval_seconds(frame)
        last_index = self.last_index_by_frame.get(frame)
        
        c_appended = False
        if self.compute_data_df[frame].empty:
            self.compute_data_df[frame] = pd.concat([self.compute_data_df[frame], new_row], copy=False)
            c_appended = True
        else:
            new_index = new_row.index[0]
            # Normalize both sides to tz-naive UTC to avoid silent equality failures caused
            # by tz-aware (historical load) vs tz-naive (live WebSocket) timestamp mismatches.
            new_index_naive = new_index.tz_localize(None) if hasattr(new_index, 'tz') and new_index.tz is not None else new_index
            if last_index is None:
                last_index = self.compute_data_df[frame].index[-1]
            last_index_naive = last_index.tz_localize(None) if hasattr(last_index, 'tz') and last_index.tz is not None else last_index

            delta_seconds = (new_index_naive - last_index_naive).total_seconds()

            if delta_seconds == 0:
                # Full replacement: drop old row, insert new (avoids partial overwrite / reference issues)
                df = self.compute_data_df[frame]
                df = df.drop(index=last_index, errors='ignore')
                self.compute_data_df[frame] = pd.concat([df, new_row], copy=False).sort_index()
                # Sync C engine: replace last candle so prediction uses correct OHLCV
                if self.c_module is not None:
                    fi = ['short', 'medium', 'long', 'global'].index(frame)
                    ts_pd = self._normalize_timestamp(new_candle.timestamp)
                    ts_ms = float(ts_pd.value) / 1e6
                    self.c_module._lib.pe_replace_last_candle(
                        self.c_module._engine, fi, ts_ms,
                        float(new_candle.open), float(new_candle.high),
                        float(new_candle.low), float(new_candle.close),
                        float(new_candle.volume_coin), float(new_candle.volume_usd),
                    )
            elif delta_seconds == -expected_seconds and new_index_naive in self.compute_data_df[frame].index:
                # OKX late revision: final confirmed close for the candle one step behind current.
                # Full replacement (drop + insert) to avoid partial overwrite.
                df = self.compute_data_df[frame]
                idx_to_drop = new_index if new_index in df.index else new_index_naive
                df = df.drop(index=idx_to_drop, errors='ignore')
                self.compute_data_df[frame] = pd.concat([df, new_row], copy=False).sort_index()
                self._update_indicators_for_last_row(frame)
                return self.compute_data_df[frame]
            elif delta_seconds != expected_seconds:
                self.print(
                    f"WARNING: Received non-monotonic candle timestamp {new_index} "
                    f"(last index {last_index}, expected step {expected_seconds}s) for frame='{frame}'. Skipping."
                )
                return self.compute_data_df[frame]
            else:
                # Append new candle — sync C engine FIRST to avoid race with
                # concurrent predict calls that read len(df) before C is updated.
                if self.c_module is not None:
                    try:
                        fi = ['short', 'medium', 'long', 'global'].index(frame)
                        ts_pd = self._normalize_timestamp(new_candle.timestamp)
                        ts_ms = float(ts_pd.value) / 1e6
                        c_len_before = self.c_module._lib.pe_frame_len(self.c_module._engine, fi)
                        rc = self.c_module._lib.pe_append_candle(
                            self.c_module._engine, fi, ts_ms,
                            float(new_candle.open), float(new_candle.high),
                            float(new_candle.low), float(new_candle.close),
                            float(new_candle.volume_coin), float(new_candle.volume_usd),
                        )
                        self.c_module._lib.pe_update_last_indicators(self.c_module._engine, fi)
                        c_len_after = self.c_module._lib.pe_frame_len(self.c_module._engine, fi)
                        if rc != 0 or c_len_after != c_len_before + 1:
                            self.print(
                                f"C_APPEND_FAIL: frame={frame} rc={rc} "
                                f"c_before={c_len_before} c_after={c_len_after} "
                                f"ts={new_index_naive}"
                            )
                    except Exception as exc:
                        self.print(f"C module append sync error (frame={frame}): {exc}")
                py_len_before = len(self.compute_data_df[frame])
                self.compute_data_df[frame] = pd.concat([self.compute_data_df[frame], new_row], copy=False)
                self.print(
                    f"CANDLE_APPEND: frame={frame} ts={new_index_naive} "
                    f"o={float(new_candle.open):.2f} h={float(new_candle.high):.2f} "
                    f"l={float(new_candle.low):.2f} c={float(new_candle.close):.2f} "
                    f"vc={float(new_candle.volume_coin):.4f} vu={float(new_candle.volume_usd):.2f}"
                )
            last_index = new_index
        py_len_pre_dedup = len(self.compute_data_df[frame])
        self.compute_data_df[frame] = self.compute_data_df[frame][~self.compute_data_df[frame].index.duplicated(keep='last')]
        py_len_post_dedup = len(self.compute_data_df[frame])
        if py_len_pre_dedup != py_len_post_dedup:
            self.print(
                f"C_DEDUP_DROP: frame={frame} pre={py_len_pre_dedup} post={py_len_post_dedup} "
                f"dropped={py_len_pre_dedup - py_len_post_dedup} last_ts={new_index_naive}"
            )
            if self.c_module is not None:
                fi = ['short', 'medium', 'long', 'global'].index(frame)
                c_len = self.c_module._lib.pe_frame_len(self.c_module._engine, fi)
                if c_len != py_len_post_dedup:
                    rc = self.c_module._lib.pe_set_frame_len(
                        self.c_module._engine, fi, py_len_post_dedup
                    )
                    # After truncation, C's last candle has stale data (the first
                    # duplicate that Python dropped via keep='last'). Overwrite it
                    # with Python's actual last row to keep EMA-based indicators in sync.
                    last_row = self.compute_data_df[frame].iloc[-1]
                    last_ts_ms = float(self.compute_data_df[frame].index[-1].value) / 1e6
                    self.c_module._lib.pe_replace_last_candle(
                        self.c_module._engine, fi, last_ts_ms,
                        float(last_row['open']), float(last_row['high']),
                        float(last_row['low']), float(last_row['close']),
                        float(last_row['volume_coin']), float(last_row['volume_usd']),
                    )
                    self.c_module._lib.pe_update_last_indicators(
                        self.c_module._engine, fi
                    )
                    self.print(
                        f"C_SYNC_TRUNCATE: frame={frame} c_was={c_len} "
                        f"c_now={py_len_post_dedup} rc={rc}"
                    )
        self.compute_data_df[frame] = self.compute_data_df[frame].sort_index()
        last_index = self.compute_data_df[frame].index[-1]
        self.last_index_by_frame[frame] = last_index
        self._update_indicators_for_last_row(frame)
        if self.c_module is not None:
            fi = ['short', 'medium', 'long', 'global'].index(frame)
            c_len_final = self.c_module._lib.pe_frame_len(self.c_module._engine, fi)
            py_len_final = len(self.compute_data_df[frame])
            if c_len_final != py_len_final:
                self.print(
                    f"C_LEN_MISMATCH: frame={frame} py={py_len_final} c={c_len_final} "
                    f"delta={py_len_final - c_len_final} ts={last_index}"
                )
        return self.compute_data_df[frame]
    
    def predict(self, candle: Candle = None) -> PredictionResult:
        """
        Main prediction method with two modes:
        1. "latest" - makes prediction only for the last candle (efficient for real-time)
        2. "backtest" - makes predictions for each row (useful for backtesting)
        """
        # Use current DataFrame if no new candles provided
        if candle:
            result = self._predict_single_candle(len(self.compute_data_df['short']) - 1)
            return result
        else:
            # Mode 2: Predict for each row (for backtesting)
            return self._predict_all_candles(self.compute_data_df)
  
    def _predict_all_candles(self, df: dict[str, pd.DataFrame]) -> List[PredictionResult]:
        """Make predictions for each historical candle (for backtesting)"""
        predictions = []
        min_candles_needed = self.lookback_size  # 360 candles (includes acceleration calculation)
        
        # First, calculate indicators for the entire DataFrame
        for frame in df.keys():
            self._add_technical_indicators(df[frame], frame)
        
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
        # t_py_start = time.time()

        if candle_index >= len(self.compute_data_df['short']):
            raise ValueError(f"Invalid candle_index: {candle_index} >= {len(self.compute_data_df)}")
        
        if candle_index < self.lookback_size:
            raise ValueError(f"Not enough historical data: candle_index {candle_index} < required {self.lookback_size}")
        
        # Calculate the slice to get the correct historical window
        # We need lookback_size candles of history + 1 current candle = lookback_size + 1 total
        # Use timestamp-based slicing to ensure we get the correct time window even if candles are missing
        # current_timestamp = self.compute_data_df['short'].index[candle_index]
        # expected_interval = pd.Timedelta(minutes=self.timeframe)
        # # Calculate the start timestamp based on the expected time window
        # start_timestamp = current_timestamp - (expected_interval * self.lookback_size)
        
        # df = {}
        # for frame in self.compute_data_df.keys():
        #     frame_tf = self.frame_timeframes.get(frame, self.timeframe)
        #     # upper_bound is inclusive; for short frame this equals current_timestamp.
        #     upper_bound = current_timestamp - pd.Timedelta(minutes=(frame_tf - self.timeframe))
        #     mask = (self.compute_data_df[frame].index >= start_timestamp) & (self.compute_data_df[frame].index <= upper_bound)
        #     df[frame] = self.compute_data_df[frame][mask].copy()

        # relative_candle_index = len(df['short']) - 1  # Current candle is always the last in the slice
        # volatility_scores = self.calculate_volatility_score(df, relative_candle_index)
        # trend_strengths = self.calculate_trend_strength(df, relative_candle_index)
        # price_targets = self.calculate_price_targets(df, relative_candle_index)
        
        # # Get timestamp for this candle
        # current_timestamp = df['short'].index[relative_candle_index]
        # result = PredictionResult(
        #     timestamp=current_timestamp,
        #     current_price=df['short']['close'].iloc[-1],
        #     volatility_score_long=volatility_scores['long'],
        #     volatility_score_short=volatility_scores['short'],
        #     volatility_score_medium=volatility_scores['medium'],
        #     volatility_score_global=volatility_scores['global'],
        #     trend_strength_long=trend_strengths['long'],
        #     trend_strength_short=trend_strengths['short'],
        #     trend_strength_medium=trend_strengths['medium'],
        #     trend_strength_global=trend_strengths['global'],
        #     resistance_global=price_targets['global']['resistance'],
        #     resistance_short=price_targets['short']['resistance'],
        #     resistance_medium=price_targets['medium']['resistance'],
        #     resistance_long=price_targets['long']['resistance'],
        #     support_global=price_targets['global']['support'],
        #     support_short=price_targets['short']['support'],
        #     support_medium=price_targets['medium']['support'],
        #     support_long=price_targets['long']['support'],
        #     atr_global=df['global']['atr'].iloc[-1],
        #     atr_long=df['long']['atr'].iloc[-1],
        #     atr_short=df['short']['atr'].iloc[-1],
        #     atr_medium=df['medium']['atr'].iloc[-1],
        #     bb_upper_global=df['global']['bb_upper'].iloc[-1],
        #     bb_upper_short=df['short']['bb_upper'].iloc[-1],
        #     bb_upper_medium=df['medium']['bb_upper'].iloc[-1],
        #     bb_upper_long=df['long']['bb_upper'].iloc[-1],
        #     bb_lower_global=df['global']['bb_lower'].iloc[-1],
        #     bb_lower_short=df['short']['bb_lower'].iloc[-1],
        #     bb_lower_medium=df['medium']['bb_lower'].iloc[-1],
        #     bb_lower_long=df['long']['bb_lower'].iloc[-1])
        # return result
        # )
        # self.print(f"Python prediction time: {time.time() - t_py_start}")
        # ── C prediction: run side-by-side and compare ──
        # t_c0 = time.time()

        # self.print(f"C prediction time: {time.time() - t_c0}")

        ### C IMPLEMENTATION PART ###
        self._init_c_module()
        py_len = len(self.compute_data_df['short'])
        c_len = self.c_module._lib.pe_frame_len(self.c_module._engine, 0)
        if py_len != c_len:
            py_last_ts = self.compute_data_df['short'].index[-1]
            self.print(
                f"C_DESYNC: py_len={py_len} c_len={c_len} delta={py_len - c_len} "
                f"candle_index={candle_index} py_last_ts={py_last_ts}"
            )
        if candle_index >= c_len:
            candle_index = c_len - 1
        c_result = self.c_module.predict_at_index(candle_index)
        # self.print(f"C prediction result: {c_result.to_dict()}")
        # self.print(f"Python prediction result: {result.to_dict()}")
        # self._print_prediction_comparison(result, c_result, candle_index, 0, 0)
        return c_result
    
    def _print_prediction_comparison(self, py: PredictionResult, c,
                                     candle_index: int, py_ms: float, c_ms: float):
        """Print side-by-side comparison of Python vs C predictions."""
        fields = [
            'current_price',
            'volatility_score_short', 'volatility_score_medium',
            'volatility_score_long', 'volatility_score_global',
            'trend_strength_short', 'trend_strength_medium',
            'trend_strength_long', 'trend_strength_global',
            'atr_short', 'atr_medium', 'atr_long', 'atr_global',
            'resistance_short', 'resistance_medium', 'resistance_long', 'resistance_global',
            'support_short', 'support_medium', 'support_long', 'support_global',
            'bb_upper_short', 'bb_upper_medium', 'bb_upper_long', 'bb_upper_global',
            'bb_lower_short', 'bb_lower_medium', 'bb_lower_long', 'bb_lower_global',
        ]

        self.print(f"\n{'='*100}")
        self.print(f"PREDICTION COMPARISON  candle_index={candle_index}  ts={py.timestamp}")
        self.print(f"Python time: {py_ms:.3f} ms  |  C time: {c_ms:.3f} ms  |  Speedup: {py_ms / max(c_ms, 0.001):.0f}x" if c_ms else f"Python time: {py_ms:.3f} ms  |  C: N/A")
        self.print(f"{'='*100}")
        self.print(f"{'Field':>28}  {'Python':>16}  {'C':>16}  {'AbsDiff':>12}  {'RelDiff%':>10}")
        self.print(f"{'-'*100}")

        max_rel = 0.0
        for f in fields:
            pv = getattr(py, f, None)
            cv = getattr(c, f, None) if c else None
            pv_s = f"{pv:.8f}" if pv is not None and not pd.isna(pv) else "N/A"
            cv_s = f"{cv:.8f}" if cv is not None and not pd.isna(cv) else "N/A"

            abs_d_s = ""
            rel_d_s = ""
            marker = ""
            if pv is not None and cv is not None and not pd.isna(pv) and not pd.isna(cv):
                ad = abs(pv - cv)
                rd = ad / max(abs(pv), 1e-12)
                abs_d_s = f"{ad:.8f}"
                rel_d_s = f"{rd * 100:.6f}"
                if rd > max_rel:
                    max_rel = rd
                if rd > 0.01:
                    marker = " <<<"

            self.print(f"{f:>28}  {pv_s:>16}  {cv_s:>16}  {abs_d_s:>12}  {rel_d_s:>10}{marker}")

        self.print(f"{'-'*100}")
        self.print(f"Max relative diff: {max_rel * 100:.8f}%")
        self.print(f"{'='*100}\n")

    def predict_latest(self) -> PredictionResult:
        """Get prediction using the current DataFrame (for real-time updates)"""
        return self.predict()  # No candle parameter = latest prediction

    
    def get_latest_candle(self) -> pd.Series:
        """Get the most recent candle as a pandas Series"""
        short_df = self.compute_data_df['short']
        return short_df.iloc[-1]  # For oldest-first data, last candle is the latest
    
    def get_recent_candles(self, num_candles: int = 100) -> pd.DataFrame:
        """Get the most recent N candles"""
        short_df = self.compute_data_df.get('short')
        return short_df.tail(num_candles)  # For oldest-first data, use tail() instead of head()
    
    @staticmethod
    def _frame_index_at_or_before(frame_df: pd.DataFrame, timestamp: pd.Timestamp) -> int | None:
        pos = int(frame_df.index.searchsorted(timestamp, side='right') - 1)
        return pos

    def calculate_volatility_score(self, df: dict[str, pd.DataFrame], candle_index: int = 0) -> float:
        """
        Calculate volatility score per timeframe group.

        If `df` is a dict-like mapping: {'short': df_short, 'medium': df_medium, 'long': df_long, 'global': df_global},
        then `candle_index` is interpreted as an index into the SHORT dataframe, and the other frames are aligned
        by timestamp (latest candle <= short_timestamp).
        """

        # Normalize input into a frame-map
        timestamp = df['short'].index[candle_index]

        volatility: Dict[str, float] = {}
        for frame_name in df.keys():
            frame_df = df[frame_name]
            # self.print(f"{frame_name=} {frame_df.columns=}")

            frame_candle_index = candle_index if frame_name == 'short' else self._frame_index_at_or_before(frame_df, timestamp)
            window = self.indicators_windows[frame_name]

            current_atr = float(frame_df['atr'].iloc[frame_candle_index])
            avg_atr = float(frame_df['atr'].rolling(window=window).mean().iloc[frame_candle_index])
            atr_ratio = current_atr / avg_atr if avg_atr > 1e-12 else 1.0

            start_idx = max(0, frame_candle_index - window + 1)
            returns = frame_df['close'].iloc[start_idx:frame_candle_index + 1].pct_change().dropna()
            price_volatility = float(returns.std()) if len(returns) > 0 else 0.0

            volatility_score = (
                atr_ratio * float(self.volatility_score_weights['atr']) +
                price_volatility * float(self.volatility_score_weights['price_volatility'])
            )
            volatility[frame_name] = volatility_score

        return volatility

    def calculate_trend_strength(self, df: dict[str, pd.DataFrame], candle_index: int = 0) -> float:
        """
        Calculate trend strength per timeframe group.

        If `df` is a dict-like mapping: {'short': df_short, 'medium': df_medium, 'long': df_long, 'global': df_global},
        then `candle_index` is interpreted as an index into the SHORT dataframe, and the other frames are aligned
        by timestamp (latest candle <= short_timestamp).
        """
        # Normalize input into a frame-map
        timestamp = df['short'].index[candle_index]
        current_price_short = df['short']['close'].iloc[candle_index]

        trends: Dict[str, float] = {}
        for frame_name in df.keys():
            frame_df = df[frame_name]

            frame_candle_index = candle_index if frame_name == 'short' else self._frame_index_at_or_before(frame_df, timestamp)

            window = self.indicators_windows[frame_name]

            sma_value = frame_df['sma'].iloc[frame_candle_index]
            price_vs_sma = (current_price_short - sma_value) / sma_value if sma_value > 1e-12 else 0.0

            # Price slope trend on this frame
            slope_trend = self._calculate_trend(frame_df, frame_candle_index, window)

            # Momentum / MACD / RSI trends computed on this frame's candles
            momentum_trend = self._calculate_momentum_trend(frame_df, frame_name, frame_candle_index, window)
            macd_trend = self._calculate_macd_trend(frame_df, frame_name, frame_candle_index)
            rsi_trend = self._calculate_rsi_trend(frame_df, frame_name,frame_candle_index)

            # 6. Normalize MA component
            ma_trend = self.extremes_calculator.normalize_value(price_vs_sma, 'price_vs_sma', frame_name, 'directional')

            # 7. Combine trend strengths
            trend_strength = (
                slope_trend * self.indicator_weights['slope_trend'] +
                momentum_trend * self.indicator_weights['momentum'] +
                ma_trend * self.indicator_weights['moving_averages'] +
                macd_trend * self.indicator_weights['macd'] +
                rsi_trend * self.indicator_weights['rsi']
            )
            if self.debug:
                self.print(f"{frame_name}")
                self.print(f"Slope Trend (normalized -1:1): {slope_trend}")
                self.print(f"Momentum Trend (normalized -1:1): {momentum_trend}")
                self.print(f"MA Trend (normalized -1:1): {ma_trend}")
                self.print(f"MACD Trend (normalized -1:1): {macd_trend}")
                self.print(f"RSI Trend (normalized -1:1): {rsi_trend}")
                self.print(f"Trend Strength: {trend_strength}")
                print()
            trends[frame_name] = trend_strength

        return trends

    def _calculate_trend(self, df: pd.DataFrame, candle_index: int, lookback_window: int) -> float:
        # Use data from candle_index-min_candles_needed to candle_index for short-term trend (oldest-first data)
        # Ensure start_idx is not negative (same as _calculate_momentum_trend)
        start_idx = max(0, candle_index - lookback_window)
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
    
    def _calculate_momentum_trend(self, df: pd.DataFrame, frame_name: str, candle_index: int, window: int) -> float:
        """Calculate momentum-based trend using multiple indicators.

        Note: volume is used as a *confirmation multiplier* (strong volume amplifies the existing directional
        momentum; weak volume dampens it). This avoids incorrectly treating volume itself as bullish/bearish.
        """
        momentum_factors: list[float] = []

        # 1. Rate of Change (ROC) using all 3 timeframes
        roc_trend = df['roc'].iloc[candle_index]
        roc_trend = self.extremes_calculator.normalize_value(roc_trend, 'roc', frame_name, 'directional')
        momentum_factors.append(roc_trend)
        
        # 2. Momentum indicator using all 3 timeframes
        momentum = df['momentum'].iloc[candle_index]
        momentum = self.extremes_calculator.normalize_value(momentum, 'momentum', frame_name, 'directional')
        momentum_factors.append(momentum)
        
        # 3. Price acceleration
        start_idx = max(0, candle_index - (window * 3 + 1))
        recent_prices = df['close'].iloc[start_idx:candle_index+1]
        acceleration = 0.0
        if len(recent_prices) >= 3:
            x = np.arange(len(recent_prices))
            y = recent_prices.values
            acceleration = np.polyfit(x, y, 2)[0] * 2
        acceleration = self.extremes_calculator.normalize_value(acceleration, 'acceleration', frame_name, 'directional')
        momentum_factors.append(acceleration)
        
        # 4. Combine directional momentum factors
        momentum_core = float(np.mean(momentum_factors))

        # 5. Volume confirmation multiplier (activity above/below typical)
        volume_ratio = df['volume_ratio'].iloc[candle_index] if 'volume_ratio' in df.columns else np.nan
        volume_activity = (float(volume_ratio) - 1.0) if pd.notna(volume_ratio) else 0.0

        volume_activity = self.extremes_calculator.normalize_value(
                volume_activity, 'volume_factor', frame_name, 'directional'
            )
        # Smooth and bound impact so a single massive print doesn't explode the score
        volume_mult = 1.0 + float(self.volume_confirmation_alpha) * math.tanh(volume_activity)
        if self.debug:
            self.print(f"Acceleration (normalized -1:1): {acceleration}")
            self.print(f"Momentum (normalized -1:1): {momentum}")
            self.print(f"ROC Trend (normalized -1:1): {roc_trend}")
            self.print(f"Volume Activity (normalized ~-1:1): {volume_activity}")
            self.print(f"Volume Multiplier: {volume_mult}")
            print()
        return momentum_core * volume_mult
                
    def _calculate_macd_trend(self, df: pd.DataFrame, frame_name: str, candle_index: int) -> float:
        """Calculate enhanced MACD trend"""
        macd_current = df['macd'].iloc[candle_index]
        macd_signal = df['macd_signal'].iloc[candle_index]
        
        # MACD line vs signal line
        macd_cross = 1.0 if macd_current > macd_signal else -1.0
        
        # MACD histogram trend (last 5 periods)
        macd_hist_window = self.indicators_windows['macd_signal']  # 9 periods
        start_idx = max(0, candle_index - macd_hist_window + 1)
        
        hist_series = df['macd_histogram'].iloc[start_idx:candle_index+1]
        hist_diff = hist_series.diff().dropna()  # Drop NaN from first diff
        hist_trend = hist_diff.mean() if len(hist_diff) > 0 else 0.0  # Get data up to this candle
        
        # MACD momentum (change over time)
        macd_momentum_window = self.indicators_windows['macd_signal'] * 2  # 18 periods
        if candle_index >= macd_momentum_window:
            macd_shifted = df['macd'].iloc[candle_index - macd_momentum_window]
            macd_momentum = 0.0 if abs(macd_shifted) <= 1e-12 else (macd_current - macd_shifted) / abs(macd_shifted)
        else:
            macd_momentum = 0.0
        
        # Normalize using long-term market extremes if available
        hist_trend = self.extremes_calculator.normalize_value(hist_trend, 'macd_hist_trend', frame_name, 'directional')
        macd_momentum = self.extremes_calculator.normalize_value(macd_momentum, 'macd_momentum', frame_name, 'directional')
        if self.debug:
            self.print(f"MACD Cross: {macd_cross}")
            self.print(f"MACD Histogram Trend (normalized -1:1): {hist_trend}")
            self.print(f"MACD Momentum (normalized -1:1): {macd_momentum}")
            print()
        # Combine MACD factors
        macd_trend = (macd_cross * self.macd_weights['macd_cross'] + 
                      hist_trend * self.macd_weights['hist_trend'] + 
                      macd_momentum * self.macd_weights['macd_momentum'])
        return macd_trend
    
    def _calculate_rsi_trend(self, df: pd.DataFrame, frame_name: str, candle_index: int) -> float:
        """Calculate enhanced RSI trend using all 3 timeframes - no clipping to preserve full information"""
        rsi_current = df['rsi'].iloc[candle_index]
        rsi_level = (rsi_current - 50)  # Keep full range, don't divide by 50
        # Normalize RSI level using long-term market extremes if available
        if self.extremes_calculator and hasattr(self.extremes_calculator, 'extremes'):
            rsi_level = self.extremes_calculator.normalize_value(rsi_level, 'rsi_level', frame_name, 'directional')
            if self.debug:
                self.print(f"RSI Level (normalized -1:1): {rsi_level}")
        else:
            if self.debug:
                self.print(f"RSI Level (raw): {rsi_level}")
        
        # RSI momentum (change over time) using long-term RSI for stability
        window = self.indicators_windows[frame_name]
        if candle_index >= window:
            rsi_momentum = rsi_current - df['rsi'].iloc[candle_index - window]
        else:
            rsi_momentum = 0
        
        # RSI divergence detection (volatility-aware, no hardcoded magic thresholds)
        rsi_divergence_window = window * 2
        if candle_index >= rsi_divergence_window:
            start_idx = candle_index - rsi_divergence_window + 1
            recent_prices = df['close'].iloc[start_idx:candle_index + 1]
            recent_rsi_values = df['rsi'].iloc[start_idx:candle_index + 1]

            recent_price_high = recent_prices.max()
            recent_price_low = recent_prices.min()
            recent_price_range = float(recent_price_high - recent_price_low)

            recent_rsi_high = recent_rsi_values.max()
            recent_rsi_low = recent_rsi_values.min()
            recent_rsi_range = float(recent_rsi_high - recent_rsi_low)

            current_price = float(df['close'].iloc[candle_index])
            current_atr = float(df['atr'].iloc[candle_index]) if 'atr' in df.columns else 0.0

            eps = 1e-12

            # "Near extreme" thresholds: use whichever is larger (ATR-scaled or range-scaled),
            # so it adapts to both low-vol chop and high-vol trend regimes.
            price_distance_threshold = float(
                max(
                    current_atr * 0.75,              # 0.75 ATR from the extreme counts as "near"
                    recent_price_range * 0.10         # or 10% of the recent window range
                )
            )
            rsi_distance_threshold = float(max(recent_rsi_range * 0.25, 2.0))  # at least 2 RSI points

            # Continuous divergence strengths (0..1): 1 means strong divergence signal.
            price_near_high_strength = max(
                0, 1.0 - (recent_price_high - current_price) / (price_distance_threshold + eps))
            price_near_low_strength = max(
                0, 1.0 - (current_price - recent_price_low) / (price_distance_threshold + eps))
            rsi_below_recent_high_strength = max(
                0, (recent_rsi_high - rsi_current) / (rsi_distance_threshold + eps))
            rsi_above_recent_low_strength = max(
                0, (rsi_current - recent_rsi_low) / (rsi_distance_threshold + eps))
            bearish_divergence_strength = min(1.0, price_near_high_strength) * min(1.0, rsi_below_recent_high_strength)
            bullish_divergence_strength = min(1.0, price_near_low_strength) * min(1.0, rsi_above_recent_low_strength)
            # Final divergence factor in [-1, 1]: + => bullish divergence, - => bearish divergence.
            divergence_factor = float(bullish_divergence_strength - bearish_divergence_strength)
        else:
            divergence_factor = 0
        # Combine RSI factors - no clipping to preserve full information
        rsi_trend = (rsi_level * self.rsi_weights['rsi_level'] + 
                    rsi_momentum * self.rsi_weights['rsi_momentum'] + 
                    divergence_factor * self.rsi_weights['rsi_divergence'])
        return rsi_trend

    def calculate_price_targets(self, df: pd.DataFrame, candle_index: int = 0) -> Dict[str, float]:
        """Calculate support and resistance levels"""
        price_targets = {}
        timestamp = df['short'].index[candle_index]

        for frame in ['short', 'medium', 'long', 'global']:
            valid_df = df[frame]
            frame_candle_index = candle_index if frame == 'short' else self._frame_index_at_or_before(valid_df, timestamp)

            # Get values for the specific candle
            current_price = valid_df['close'].iloc[frame_candle_index]
            # Support and resistance levels - look back from frame_candle_index
            start_idx = max(0, frame_candle_index - self.indicators_windows[frame])  # Look back up to 50 candles
            recent_support = valid_df['support'].iloc[start_idx:frame_candle_index+1].min()
            recent_resistance = valid_df['resistance'].iloc[start_idx:frame_candle_index+1].max()
            
            # Bollinger Bands
            bb_upper = valid_df['bb_upper'].iloc[frame_candle_index]
            bb_lower = valid_df['bb_lower'].iloc[frame_candle_index]
            
            # ATR-based targets
            atr = valid_df['atr'].iloc[frame_candle_index]
            atr_upper = current_price + (atr * 2)
            atr_lower = current_price - (atr * 2)
            price_targets[frame] = {
                'support': recent_support,
                'resistance': recent_resistance,
                'bb_upper': bb_upper,
                'bb_lower': bb_lower,
                'atr_upper': atr_upper,
                'atr_lower': atr_lower
            }
            if self.debug:
                self.print(f"{frame}")
                self.print(f"Support: {recent_support}")
                self.print(f"Resistance: {recent_resistance}")
                self.print(f"BB Upper: {bb_upper}")
                self.print(f"BB Lower: {bb_lower}")
                self.print(f"ATR Upper: {atr_upper}")
                self.print(f"ATR Lower: {atr_lower}")
                self.print(f"ATR: {atr}")
        return price_targets

    def get_prediction_summary(self) -> str:
        """Get a summary of the latest prediction"""
        if not self.last_prediction:
            return "No prediction available"
        
        return f"""
        Prediction Summary:
        - Volatility Score: {self.last_prediction.volatility_score:.4f}
        - Trend Strength: {self.last_prediction.trend_strength:.4f}
        - Confidence: {self.last_prediction.confidence:.4f}
        - Recommended Action: {self.last_prediction.recommended_action}
        - Timestamp: {self.last_prediction.timestamp}
        """.strip()
