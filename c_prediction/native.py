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
        candles: Sequence[Candle],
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
        self.candles_df = pd.DataFrame()
        self._last_index: Optional[pd.Timestamp] = None

        if candles:
            self._load_initial_candles(candles)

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

        # New function for updating last candle
        try:
            self._lib.pm_module_update_last_candle.argtypes = [ctypes.c_void_p, ctypes.POINTER(PM_Candle)]
            self._lib.pm_module_update_last_candle.restype = ctypes.c_int
        except AttributeError:
            # Fallback if library not reloaded yet or using old version (shouldn't happen in this flow)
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

    def _load_initial_candles(self, candles: Sequence[Candle]):
        candle_array = (PM_Candle * len(candles))(*[_coerce_candle(c) for c in candles])
        ok = self._lib.pm_module_batch_load(self._module, candle_array, len(candles))
        if not ok:
            raise RuntimeError("Failed to batch load candles into native module")
        self.candles_df = self._candles_to_dataframe(candles)
        if not self.candles_df.empty:
            self._last_index = self.candles_df.index[-1]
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
        df_row = {
            "open": float(new_candle.open),
            "high": float(new_candle.high),
            "low": float(new_candle.low),
            "close": float(new_candle.close),
            "volume": float(getattr(new_candle, "volume", 0.0)),
            "volume_coin": float(getattr(new_candle, "volume_coin", 0.0)),
            "volume_usd": float(getattr(new_candle, "volume_usd", 0.0)),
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
            pm_candle = _coerce_candle(new_candle)
            
            if ts == self._last_index:
                # Update C module last candle in-place
                ok = self._lib.pm_module_update_last_candle(self._module, ctypes.byref(pm_candle))
                if not ok:
                    raise RuntimeError("Failed to update last candle in native module")

                for column, value in df_row.items():
                    self.candles_df.at[self._last_index, column] = value
            
            elif ts < self._last_index:
                # Historical correction logic (mismatched candle)
                # 1. Update Python DataFrame at the historical timestamp
                # We use a loop to update columns because .at[ts, col] is safe for single value updates
                if ts in self.candles_df.index:
                    for column, value in df_row.items():
                        self.candles_df.at[ts, column] = value
                else:
                    # Insert new row and sort
                    new_row_df = pd.DataFrame([df_row], index=[ts])
                    self.candles_df = pd.concat([self.candles_df, new_row_df])
                    self.candles_df.sort_index(inplace=True)
                
                # 2. Trigger full reload of C module to ensure consistency
                # The C module's state is now invalid because a past candle changed.
                # We must rebuild it from the corrected history.
                
                # We load the last 'lookback_size' + buffer candles to ensure indicators are primed
                reload_count = self.lookback_size * 2  # Load enough history for EMAs to stabilize
                if len(self.candles_df) > reload_count:
                    subset = self.candles_df.iloc[-reload_count:]
                else:
                    subset = self.candles_df
                
                # Convert subset back to PM_Candle array
                candles_to_load = []
                for t, row in subset.iterrows():
                    # Reconstruct Candle object from DataFrame row
                    c_data = Candle([
                        t,
                        row['open'],
                        row['high'],
                        row['low'],
                        row['close'],
                        row['volume'],
                        row['volume_coin'],
                        row['volume_usd']
                    ])
                    candles_to_load.append(_coerce_candle(c_data))
                
                # Destroy and recreate module
                if self._module:
                    self._lib.pm_module_destroy(self._module)
                self._module = self._lib.pm_module_create(ctypes.byref(self._config))
                
                if candles_to_load:
                    c_array = (PM_Candle * len(candles_to_load))(*candles_to_load)
                    ok = self._lib.pm_module_batch_load(self._module, c_array, len(candles_to_load))
                    if not ok:
                        raise RuntimeError("Failed to reload native module after correction")
                
                # Update last_index to the true last index of the dataframe (which should still be the same max timestamp)
                self._last_index = self.candles_df.index[-1]

            else:
                # Append new candle to C module (standard case: new timestamp > last_index)
                ok = self._lib.pm_module_add_candle(self._module, ctypes.byref(pm_candle))
                if not ok:
                    raise RuntimeError("Failed to add candle to native module")

                new_row_df = pd.DataFrame([df_row], index=[ts])
                self.candles_df = pd.concat([self.candles_df, new_row_df])
                self._last_index = ts

        if len(self.candles_df) > self.lookback_size + 10:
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
        self._apply_extremes(result)
        return result

    def predict_latest(self) -> PredictionResult:
        return self.predict()

    def get_trend_components(self) -> Optional[PM_TrendComponents]:
        components = PM_TrendComponents()
        ok = self._lib.pm_module_get_trend_components(self._module, ctypes.byref(components))
        if not ok:
            return None
        return components

    def _apply_extremes(self, result: PredictionResult) -> None:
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

        trend_strength = (
            multi * weights.indicator_weights_multi_timeframe
            + momentum_trend * weights.indicator_weights_momentum
            + ma_trend * weights.indicator_weights_moving_averages
            + macd_trend * weights.indicator_weights_macd
            + rsi_trend * weights.indicator_weights_rsi
        )

        result.trend_strength = trend_strength


