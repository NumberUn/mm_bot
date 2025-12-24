import configparser
import ctypes
import math
import os
import platform
import sys
from pathlib import Path
from typing import Iterable, Optional, Sequence

import numpy as np
import pandas as pd

from core.enums import Candle, PredictionResult, indicators_params, timeframe_weights

PM_MAX_COIN_LENGTH = 32


def _default_config_path() -> Path:
    if len(sys.argv) > 1:
        return Path(sys.argv[1])
    return Path(__file__).resolve().parents[1] / "config.ini"


def _load_settings(config_path: Optional[Path] = None) -> configparser.SectionProxy:
    path = config_path or _default_config_path()
    config = configparser.ConfigParser()
    if not path.exists():
        raise FileNotFoundError(f"Config file not found at {path}")
    config.read(path, encoding="utf-8")
    if "SETTINGS" not in config:
        raise KeyError("SETTINGS section missing in config")
    return config["SETTINGS"]


def _resolve_library_path(explicit: Optional[Path] = None) -> Path:
    if explicit and explicit.exists():
        return explicit
    base = Path(__file__).resolve().parent
    system = platform.system()
    if system == "Darwin":
        name = "libprediction_module.dylib"
    elif system == "Windows":
        name = "prediction_module.dll"
    else:
        name = "libprediction_module.so"
    lib_path = base / name
    if not lib_path.exists():
        raise FileNotFoundError(
            f"Compiled prediction module not found at {lib_path}. "
            "Run `make` inside c_prediction/ to build the native library."
        )
    return lib_path


class PM_ModuleConfig(ctypes.Structure):
    _fields_ = [
        ("timeframe", ctypes.c_int),
        ("sec_candle_multiplier", ctypes.c_int),
        ("coin", ctypes.c_char * PM_MAX_COIN_LENGTH),
        ("short_window", ctypes.c_int),
        ("medium_window", ctypes.c_int),
        ("long_window", ctypes.c_int),
        ("macd_signal_window", ctypes.c_int),
        ("indicator_weights_multi_timeframe", ctypes.c_double),
        ("indicator_weights_momentum", ctypes.c_double),
        ("indicator_weights_moving_averages", ctypes.c_double),
        ("indicator_weights_macd", ctypes.c_double),
        ("indicator_weights_rsi", ctypes.c_double),
        ("timeframe_weight_short", ctypes.c_double),
        ("timeframe_weight_medium", ctypes.c_double),
        ("timeframe_weight_long", ctypes.c_double),
        ("volatility_weight_atr", ctypes.c_double),
        ("volatility_weight_price", ctypes.c_double),
        ("lookback_size", ctypes.c_int),
    ]


class PM_Candle(ctypes.Structure):
    _fields_ = [
        ("timestamp_ms", ctypes.c_double),
        ("open", ctypes.c_double),
        ("high", ctypes.c_double),
        ("low", ctypes.c_double),
        ("close", ctypes.c_double),
        ("volume", ctypes.c_double),
        ("volume_coin", ctypes.c_double),
        ("volume_usd", ctypes.c_double),
    ]


class PM_PredictionResult(ctypes.Structure):
    _fields_ = [
        ("volatility_score", ctypes.c_double),
        ("trend_strength", ctypes.c_double),
        ("timestamp_ms", ctypes.c_double),
        ("resistance", ctypes.c_double),
        ("support", ctypes.c_double),
        ("bb_upper", ctypes.c_double),
        ("bb_lower", ctypes.c_double),
        ("atr_upper", ctypes.c_double),
        ("atr_lower", ctypes.c_double),
        ("bb_upper_long", ctypes.c_double),
        ("bb_lower_long", ctypes.c_double),
        ("atr_long", ctypes.c_double),
        ("has_values", ctypes.c_int),
    ]


class PM_TrendComponents(ctypes.Structure):
    _fields_ = [
        ("multi_timeframe", ctypes.c_double),
        ("momentum", ctypes.c_double),
        ("moving_averages", ctypes.c_double),
        ("macd", ctypes.c_double),
        ("rsi", ctypes.c_double),
        ("trend_strength", ctypes.c_double),
        ("momentum_roc_trend", ctypes.c_double),
        ("momentum_momentum", ctypes.c_double),
        ("momentum_acceleration", ctypes.c_double),
        ("momentum_volume_factor", ctypes.c_double),
        ("macd_cross", ctypes.c_double),
        ("macd_hist_trend", ctypes.c_double),
        ("macd_momentum", ctypes.c_double),
        ("rsi_level", ctypes.c_double),
        ("rsi_momentum", ctypes.c_double),
        ("rsi_divergence", ctypes.c_double),
    ]

def _load_library(library_path: Optional[Path] = None) -> ctypes.CDLL:
    lib_path = _resolve_library_path(library_path)
    return ctypes.CDLL(str(lib_path))


def _to_epoch_ms(ts) -> float:
    if ts is None:
        return math.nan
    if isinstance(ts, (int, float, np.integer, np.floating)):
        return float(ts)
    if isinstance(ts, str):
        stripped = ts.strip()
        try:
            return float(stripped)
        except ValueError:
            pass
    if isinstance(ts, pd.Timestamp):
        return ts.value / 1_000_000.0
    return float(pd.Timestamp(ts).value / 1_000_000.0)


def _coerce_candle(candle: Candle) -> PM_Candle:
    return PM_Candle(
        timestamp_ms=_to_epoch_ms(candle.timestamp),
        open=float(candle.open),
        high=float(candle.high),
        low=float(candle.low),
        close=float(candle.close),
        volume=float(getattr(candle, "volume", 0.0)),
        volume_coin=float(getattr(candle, "volume_coin", 0.0)),
        volume_usd=float(getattr(candle, "volume_usd", 0.0)),
    )


class NativePredictionModule:
    """
    High-performance drop-in replacement for PredictionModule that delegates heavy
    indicator computations to the C implementation.
    """

    def __init__(
        self,
        candles: pd.DataFrame,
        tests: bool = False,
        extremes_calculator=None,
        *,
        library_path: Optional[Path] = None,
        config_path: Optional[Path] = None,
    ):
        self._lib = _load_library(library_path)
        self._register_signatures()

        self.settings = _load_settings(config_path)
        self.timeframe = int(self.settings.get("TIMEFRAME", 0))
        self.sec_candle_multiplier = int(self.settings.get("SEC_CANDLE_MULTIPLIER", 1))
        self.coin = self.settings.get("COIN", "BTC")

        self.indicators_params = indicators_params.copy()
        if self.timeframe == 0:
            self.indicators_params["short"] *= self.sec_candle_multiplier
            self.indicators_params["medium"] *= self.sec_candle_multiplier
            self.indicators_params["long"] *= self.sec_candle_multiplier
            self.indicators_params["macd_signal"] *= self.sec_candle_multiplier

        self.lookback_size = max(
            max(self.indicators_params.values()),
            self.indicators_params["long"] * 3,
            self.indicators_params["medium"] * 2,
            self.indicators_params["macd_signal"] * 2,
        )

        self._config = self._create_config()
        self._module = self._lib.pm_module_create(ctypes.byref(self._config))
        if not self._module:
            raise RuntimeError("Failed to create native prediction module")

        self.tests = tests
        self.extremes_calculator = extremes_calculator
        self.file_name = Path(__file__).name
        self.candles_df = candles
        print(f"native.py: candles_df: {len(self.candles_df)} rows")
        self._last_index: Optional[pd.Timestamp] = candles.index[-1] if not candles.empty else None

        # Load initial candles from DataFrame into the C module
        if not candles.empty:
            self._load_initial_candles(candles)
            print(f"native.py: Loaded {len(candles)} initial candles into C module")

    def __del__(self):
        if getattr(self, "_module", None):
            self._lib.pm_module_destroy(self._module)
            self._module = None

    def _register_signatures(self):
        self._lib.pm_module_create.argtypes = [ctypes.POINTER(PM_ModuleConfig)]
        self._lib.pm_module_create.restype = ctypes.c_void_p

        self._lib.pm_module_destroy.argtypes = [ctypes.c_void_p]
        self._lib.pm_module_destroy.restype = None

        self._lib.pm_module_batch_load.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(PM_Candle),
            ctypes.c_size_t,
        ]
        self._lib.pm_module_batch_load.restype = ctypes.c_int

        self._lib.pm_module_add_candle.argtypes = [ctypes.c_void_p, ctypes.POINTER(PM_Candle)]
        self._lib.pm_module_add_candle.restype = ctypes.c_int

        # Function for updating candle (last or historical)
        try:
            self._lib.pm_module_update_candle.argtypes = [ctypes.c_void_p, ctypes.POINTER(PM_Candle)]
            self._lib.pm_module_update_candle.restype = ctypes.c_int
        except AttributeError:
            pass

        self._lib.pm_module_is_ready.argtypes = [ctypes.c_void_p]
        self._lib.pm_module_is_ready.restype = ctypes.c_int

        self._lib.pm_module_predict_latest.argtypes = [ctypes.c_void_p]
        self._lib.pm_module_predict_latest.restype = PM_PredictionResult

        self._lib.pm_module_get_trend_components.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(PM_TrendComponents),
        ]
        self._lib.pm_module_get_trend_components.restype = ctypes.c_int

    def _create_config(self) -> PM_ModuleConfig:
        cfg = PM_ModuleConfig()
        cfg.timeframe = self.timeframe
        cfg.sec_candle_multiplier = self.sec_candle_multiplier
        cfg.coin = self.coin.encode("utf-8")[: PM_MAX_COIN_LENGTH - 1]
        cfg.short_window = self.indicators_params["short"]
        cfg.medium_window = self.indicators_params["medium"]
        cfg.long_window = self.indicators_params["long"]
        cfg.macd_signal_window = self.indicators_params["macd_signal"]

        cfg.indicator_weights_multi_timeframe = 0.2
        cfg.indicator_weights_momentum = 0.35
        cfg.indicator_weights_moving_averages = 0.2
        cfg.indicator_weights_macd = 0.15
        cfg.indicator_weights_rsi = 0.1

        cfg.timeframe_weight_short = timeframe_weights["short"]
        cfg.timeframe_weight_medium = timeframe_weights["medium"]
        cfg.timeframe_weight_long = timeframe_weights["long"]

        cfg.volatility_weight_atr = 0.5
        cfg.volatility_weight_price = 0.5

        cfg.lookback_size = self.lookback_size
        return cfg

    def _dataframe_row_to_pm_candle(self, idx: pd.Timestamp, row: pd.Series) -> PM_Candle:
        """Convert a DataFrame row to PM_Candle struct"""
        # Convert timestamp to milliseconds
        if isinstance(idx, pd.Timestamp):
            timestamp_ms = float(idx.timestamp() * 1000)
        else:
            timestamp_ms = float(pd.Timestamp(idx).timestamp() * 1000)
        
        return PM_Candle(
            timestamp_ms=timestamp_ms,
            open=float(row['open']),
            high=float(row['high']),
            low=float(row['low']),
            close=float(row['close']),
            volume=float(row.get('volume', 0.0)),
            volume_coin=float(row.get('volume_coin', 0.0)),
            volume_usd=float(row.get('volume_usd', 0.0)),
        )

    def _load_initial_candles(self, df: pd.DataFrame):
        """Load initial candles from DataFrame into the C module - VECTORIZED for speed"""
        if df.empty:
            return
        
        n = len(df)
        if n == 0:
            return
        
        # Vectorized conversion: convert DataFrame columns to numpy arrays
        # Convert timestamps to milliseconds (vectorized)
        if isinstance(df.index, pd.DatetimeIndex):
            timestamps_ms = (df.index.astype('int64') // 1_000_000).astype(np.float64)
        else:
            # Fallback: convert index to datetime first
            dt_index = pd.to_datetime(df.index)
            timestamps_ms = (dt_index.astype('int64') // 1_000_000).astype(np.float64)
        
        # Extract columns as numpy arrays (much faster than iterrows)
        opens = df['open'].astype(np.float64).values
        highs = df['high'].astype(np.float64).values
        lows = df['low'].astype(np.float64).values
        closes = df['close'].astype(np.float64).values
        volumes = df.get('volume', pd.Series(0.0, index=df.index)).astype(np.float64).values
        volume_coins = df.get('volume_coin', pd.Series(0.0, index=df.index)).astype(np.float64).values
        volume_usds = df.get('volume_usd', pd.Series(0.0, index=df.index)).astype(np.float64).values
        
        # Create C array and populate using numpy structured array for faster memory copy
        # PM_Candle struct layout: timestamp_ms, open, high, low, close, volume, volume_coin, volume_usd (all double)
        # Create structured numpy array matching PM_Candle layout
        dtype = np.dtype([
            ('timestamp_ms', np.float64),
            ('open', np.float64),
            ('high', np.float64),
            ('low', np.float64),
            ('close', np.float64),
            ('volume', np.float64),
            ('volume_coin', np.float64),
            ('volume_usd', np.float64),
        ])
        
        # Stack arrays into structured array
        structured_array = np.empty(n, dtype=dtype)
        structured_array['timestamp_ms'] = timestamps_ms
        structured_array['open'] = opens
        structured_array['high'] = highs
        structured_array['low'] = lows
        structured_array['close'] = closes
        structured_array['volume'] = volumes
        structured_array['volume_coin'] = volume_coins
        structured_array['volume_usd'] = volume_usds
        
        # Create C array and copy memory directly (much faster than Python loop)
        candle_array = (PM_Candle * n)()
        ctypes.memmove(ctypes.addressof(candle_array), structured_array.ctypes.data, structured_array.nbytes)
        
        # Batch load into C module
        ok = self._lib.pm_module_batch_load(self._module, candle_array, n)
        if not ok:
            raise RuntimeError("Failed to batch load candles into native module")
        
        # After batch load, the C module trims to lookback_size + 4 candles
        # Trim the Python DataFrame to match, keeping only the last (lookback_size + 4) candles
        # This ensures both modules work with the same data and prevents NaN issues
        if not df.empty and len(df) > self.lookback_size + 300:
            desired_size = self.lookback_size + 4
            self.candles_df = df.iloc[-desired_size:].copy()
            self._last_index = self.candles_df.index[-1]
        else:
            self.candles_df = df.copy()
            if not df.empty:
                self._last_index = df.index[-1]
            else:
                self._last_index = None

    def _candles_to_dataframe(self, candles: Iterable[Candle]) -> pd.DataFrame:
        rows = []
        for candle in candles:
            rows.append(
                {
                    "timestamp": pd.to_datetime(_to_epoch_ms(candle.timestamp), unit="ms"),
                    "open": float(candle.open),
                    "high": float(candle.high),
                    "low": float(candle.low),
                    "close": float(candle.close),
                    "volume": float(getattr(candle, "volume", 0.0)),
                    "volume_coin": float(getattr(candle, "volume_coin", 0.0)),
                    "volume_usd": float(getattr(candle, "volume_usd", 0.0)),
                }
            )
        df = pd.DataFrame(rows)
        if not df.empty:
            df.set_index("timestamp", inplace=True)
            df.sort_index(inplace=True)
        return df

    def extend_dataframe_with_candle(self, new_candle: Candle):
        ts = pd.to_datetime(_to_epoch_ms(new_candle.timestamp), unit="ms")
        
        # Reject NaT timestamps - they corrupt the dataframe
        if pd.isna(ts):
            print(f"native.py: WARNING: Received candle with invalid/NaT timestamp: {new_candle.timestamp}. Skipping.")
            return self.candles_df
        
        df_row = {
            "open": float(new_candle.open),
            "high": float(new_candle.high),
            "low": float(new_candle.low),
            "close": float(new_candle.close),
            "volume": float(getattr(new_candle, "volume", 0.0)),
            "volume_coin": float(getattr(new_candle, "volume_coin", 0.0)),
            "volume_usd": float(getattr(new_candle, "volume_usd", 0.0)),
            "atr_long": np.nan,
            "bb_upper_long": np.nan,
            "bb_lower_long": np.nan,
        
        }

        if self.candles_df.empty:
            pm_candle = _coerce_candle(new_candle)
            ok = self._lib.pm_module_add_candle(self._module, ctypes.byref(pm_candle))
            if not ok:
                raise RuntimeError("Failed to add candle to native module")
            new_row_df = pd.DataFrame([df_row], index=[ts])
            self.candles_df = pd.concat([self.candles_df, new_row_df])
            self._last_index = ts
        else:
            time_diff = (ts - self._last_index).total_seconds()
            
            # Allow same timestamp (update) or exactly 1 second later (new candle)
            # Reject gaps or significantly older candles
            if time_diff != 0 and time_diff != 1:
                print(f"native.py: WARNING: Received non-monotonic candle timestamp {ts} (last index {self._last_index}, diff={time_diff}s). Skipping.")
                return self.candles_df
            
            pm_candle = _coerce_candle(new_candle)
            
            # Use smart update/add function from C module
            # This handles:
            # 1. Standard new candle (timestamp > last) -> Append
            # 2. Update current tip (timestamp == last) -> Update & recompute tip
            # 3. Historical correction (timestamp < last) -> Update & recompute forward from correction
            
            ok = self._lib.pm_module_update_candle(self._module, ctypes.byref(pm_candle))
            if not ok:
                raise RuntimeError("Failed to update/add candle in native module")

            if ts in self.candles_df.index:
                # Update existing row
                for column, value in df_row.items():
                    self.candles_df.at[ts, column] = value
            else:
                # Insert new row and sort
                new_row_df = pd.DataFrame([df_row], index=[ts])
                self.candles_df = pd.concat([self.candles_df, new_row_df], copy=False)
                self.candles_df.sort_index(inplace=True)
            
            self._last_index = self.candles_df.index[-1]

        if len(self.candles_df) > self.lookback_size + 300:
            self.candles_df = self.candles_df.iloc[-(self.lookback_size + 10) :]
        return self.candles_df

    def is_ready(self) -> bool:
        return bool(self._lib.pm_module_is_ready(self._module))

    def _predict_native(self) -> Optional[PredictionResult]:
        native = self._lib.pm_module_predict_latest(self._module)
        if not native.has_values:
            return None
        timestamp = pd.to_datetime(native.timestamp_ms, unit="ms", utc=False)
        return PredictionResult(
            volatility_score=float(native.volatility_score),
            trend_strength=float(native.trend_strength),
            timestamp=timestamp,
            resistance=float(native.resistance),
            support=float(native.support),
            bb_upper=float(native.bb_upper),
            bb_lower=float(native.bb_lower),
            atr_upper=float(native.atr_upper),
            atr_lower=float(native.atr_lower),
            bb_upper_long=float(native.bb_upper_long),
            bb_lower_long=float(native.bb_lower_long),
            atr_long=float(native.atr_long)
        )
    
    def predict(self, candle: Optional[Candle] = None) -> PredictionResult:
        if candle is not None:
            self.extend_dataframe_with_candle(candle)
        if not self.is_ready():
            raise ValueError(
                f"Not enough historical data to predict. Need {self.lookback_size + 1} candles."
            )
        result = self._predict_native()
        if result is None:
            raise RuntimeError("Native module returned no result despite being ready")
        self._apply_extremes(result, candle.close)
        result.extreme_low = self.extremes_calculator.extremes['extreme_low']
        result.extreme_high = self.extremes_calculator.extremes['extreme_high']
        if candle.close < result.extreme_low:
            self.extremes_calculator.extremes['extreme_low'] = candle.close
            result.extreme_low = candle.close
        if candle.close > result.extreme_high:
            self.extremes_calculator.extremes['extreme_high'] = candle.close
            result.extreme_high = candle.close
        result.start_price = self.extremes_calculator.extremes['start_price']
        self.candles_df.loc[result.timestamp, "atr_long"] = result.atr_long
        self.candles_df.loc[result.timestamp, "bb_upper_long"] = result.bb_upper_long
        self.candles_df.loc[result.timestamp, "bb_lower_long"] = result.bb_lower_long
        return result

    def _calculate_global_trend(self, current_price: float) -> float:
        long_price_diff = (self.extremes_calculator.extremes['start_price'] - current_price) / self.extremes_calculator.extremes['start_price']
        global_trend = long_price_diff / 5
        if global_trend > 1:
            global_trend = 1
        elif global_trend < -1:
            global_trend = -1
        return global_trend

    def predict_latest(self) -> PredictionResult:
        return self.predict()

    def get_trend_components(self) -> Optional[PM_TrendComponents]:
        components = PM_TrendComponents()
        ok = self._lib.pm_module_get_trend_components(self._module, ctypes.byref(components))
        if not ok:
            return None
        return components

    def _apply_extremes(self, result: PredictionResult, current_price: float) -> None:
        if not self.extremes_calculator or not hasattr(self.extremes_calculator, "extremes"):
            return
        components = self.get_trend_components()
        if components is None:
            return
        ec = self.extremes_calculator
        weights = self._config

        multi = float(components.multi_timeframe)

        momentum_parts = []
        for raw, group, method in [
            (float(components.momentum_roc_trend), "roc", "directional"),
            (float(components.momentum_momentum), "momentum", "directional"),
            (float(components.momentum_acceleration), "acceleration", "directional"),
            (float(components.momentum_volume_factor), "volume_factor", "strength"),
        ]:
            if math.isnan(raw):
                continue
            momentum_parts.append(
                ec.normalize_value(raw, group, "weighted", method)
            )
        momentum_trend = sum(momentum_parts) / len(momentum_parts) if momentum_parts else 0.0

        ma_trend = float(
            ec.normalize_value(float(components.moving_averages), "price_vs_sma", "weighted", "directional")
        )

        macd_cross = float(components.macd_cross)
        macd_hist = ec.normalize_value(float(components.macd_hist_trend), "macd", "histogram_trend", "directional")
        macd_momentum = ec.normalize_value(float(components.macd_momentum), "macd", "momentum", "directional")
        macd_trend = macd_cross * 0.4 + macd_hist * 0.3 + macd_momentum * 0.3

        rsi_level = ec.normalize_value(float(components.rsi_level), "rsi_level", "weighted", "directional")
        rsi_momentum = float(components.rsi_momentum)
        rsi_divergence = float(components.rsi_divergence)
        rsi_trend = rsi_level * 0.5 + rsi_momentum * 0.3 + rsi_divergence * 0.2

        global_trend = self._calculate_global_trend(current_price)

        trend_strength = (
            multi * weights.indicator_weights_multi_timeframe
            + momentum_trend * weights.indicator_weights_momentum
            + ma_trend * weights.indicator_weights_moving_averages
            + macd_trend * weights.indicator_weights_macd
            + rsi_trend * weights.indicator_weights_rsi
            + global_trend * weights.indicator_weights_global_trend
        )

        result.trend_strength = trend_strength


