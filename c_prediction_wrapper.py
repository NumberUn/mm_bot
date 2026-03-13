"""
CPredictionModule – drop-in replacement for PredictionModule using C for speed.

Usage:
    from c_prediction_wrapper import CPredictionModule
    # Same constructor signature as PredictionModule
    pm = CPredictionModule(compute_data_df, tests=True, extremes_calculator=mex)
    result = pm.predict(candle=True)   # PredictionResult for last candle
    pm.extend_dataframe_with_candle(candle_obj, frame='short')
"""

from __future__ import annotations

import ctypes
import os
import sys
import platform
import numpy as np
import pandas as pd
import configparser
import inspect
from datetime import datetime
from typing import Optional, Dict

from core.enums import (
    PredictionResult, Candle, indicators_windows,
    macd_weights, rsi_weights, indicator_weights, volatility_score_weights,
)
from core.log import write_log

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']

# ── Resolve the shared library path ──
_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "c_prediction")
_EXT = "dylib" if platform.system() == "Darwin" else "so"
_LIB_PATH = os.path.join(_DIR, f"libprediction.{_EXT}")

# ── ctypes constants matching the C header ──
NUM_FRAMES = 4
FRAME_SHORT, FRAME_MEDIUM, FRAME_LONG, FRAME_GLOBAL = 0, 1, 2, 3

NUM_EXTREMES = 8
EX_ROC, EX_MOMENTUM, EX_VOLUME_FACTOR, EX_ACCELERATION = 0, 1, 2, 3
EX_MACD_HIST, EX_MACD_MOM, EX_RSI_LEVEL, EX_PRICE_VS_SMA = 4, 5, 6, 7

FRAME_NAMES = ['short', 'medium', 'long', 'global']
EX_NAMES = ['roc', 'momentum', 'volume_factor', 'acceleration',
            'macd_hist_trend', 'macd_momentum', 'rsi_level', 'price_vs_sma']


class PEResult(ctypes.Structure):
    _fields_ = [
        ("ts_ms",         ctypes.c_double),
        ("current_price", ctypes.c_double),
        ("vol_score",     ctypes.c_double * NUM_FRAMES),
        ("trend",         ctypes.c_double * NUM_FRAMES),
        ("atr_val",       ctypes.c_double * NUM_FRAMES),
        ("resist",        ctypes.c_double * NUM_FRAMES),
        ("sup",           ctypes.c_double * NUM_FRAMES),
        ("bb_up",         ctypes.c_double * NUM_FRAMES),
        ("bb_lo",         ctypes.c_double * NUM_FRAMES),
    ]


def _load_lib():
    if not os.path.isfile(_LIB_PATH):
        raise FileNotFoundError(
            f"C prediction library not found at {_LIB_PATH}. "
            f"Run:  cd c_prediction && bash build.sh"
        )
    lib = ctypes.CDLL(_LIB_PATH)

    # pe_create
    lib.pe_create.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_double,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_double),
        ctypes.POINTER(ctypes.c_double),
        ctypes.POINTER(ctypes.c_double),
        ctypes.POINTER(ctypes.c_double),
    ]
    lib.pe_create.restype = ctypes.c_void_p

    # pe_destroy
    lib.pe_destroy.argtypes = [ctypes.c_void_p]
    lib.pe_destroy.restype = None

    # pe_load_frame
    lib.pe_load_frame.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(ctypes.c_double),  # ts
        ctypes.POINTER(ctypes.c_double),  # o
        ctypes.POINTER(ctypes.c_double),  # h
        ctypes.POINTER(ctypes.c_double),  # l
        ctypes.POINTER(ctypes.c_double),  # c
        ctypes.POINTER(ctypes.c_double),  # vc
        ctypes.POINTER(ctypes.c_double),  # vu
    ]
    lib.pe_load_frame.restype = ctypes.c_int

    # pe_compute_indicators
    lib.pe_compute_indicators.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.pe_compute_indicators.restype = None

    # pe_set_extremes
    lib.pe_set_extremes.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_double), ctypes.c_int,
    ]
    lib.pe_set_extremes.restype = None

    # pe_append_candle
    lib.pe_append_candle.argtypes = [
        ctypes.c_void_p, ctypes.c_int,
        ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ctypes.c_double, ctypes.c_double,
        ctypes.c_double, ctypes.c_double,
    ]
    lib.pe_append_candle.restype = ctypes.c_int

    # pe_update_last_indicators
    lib.pe_update_last_indicators.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.pe_update_last_indicators.restype = None

    # pe_replace_last_candle
    lib.pe_replace_last_candle.argtypes = [
        ctypes.c_void_p, ctypes.c_int,
        ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ctypes.c_double, ctypes.c_double,
        ctypes.c_double, ctypes.c_double,
    ]
    lib.pe_replace_last_candle.restype = ctypes.c_int

    # pe_predict
    lib.pe_predict.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(PEResult)]
    lib.pe_predict.restype = ctypes.c_int

    # pe_frame_len
    lib.pe_frame_len.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.pe_frame_len.restype = ctypes.c_int

    # pe_set_frame_len
    lib.pe_set_frame_len.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.pe_set_frame_len.restype = ctypes.c_int

    return lib


class CPredictionModule:
    """
    Drop-in replacement for PredictionModule.

    Delegates all heavy computation (indicators, prediction) to a compiled
    C shared library for 100-1000x speedup over pandas-based Python code.
    """

    def __init__(self, compute_data_df: dict[str, pd.DataFrame],
                 tests: bool = False, extremes_calculator=None):
        self.file_name = "c_prediction_wrapper"
        self.debug = False
        self.timeframe = int(settings['SHORT_TIMEFRAME'])
        self.coin = settings['COIN']
        self.frame_timeframes: dict[str, int] = {
            'short':  int(settings['SHORT_TIMEFRAME']),
            'medium': int(settings['MEDIUM_TIMEFRAME']),
            'long':   int(settings['LONG_TIMEFRAME']),
            'global': int(settings['GLOBAL_TIMEFRAME']),
        }
        self.lookback_size = self.get_lookback_size_candles()
        self.extremes_calculator = extremes_calculator
        self.last_prediction = None
        self.prediction_history = []
        self.evaluation_history = []
        self.volatility_thresholds = None
        self.last_index_by_frame: dict[str, pd.Timestamp | None] = {}
        self.volume_confirmation_alpha = float(settings['VOLUME_CONFIRMATION_ALPHA'])
        self.updates_num = 0

        # Keep Python DataFrames for external compatibility (len, index access)
        self.compute_data_df = compute_data_df

        # ── Load C library ──
        self._lib = _load_lib()

        # ── Create C engine ──
        windows_c = (ctypes.c_int * NUM_FRAMES)(
            indicators_windows['short'],
            indicators_windows['medium'],
            indicators_windows['long'],
            indicators_windows['global'],
        )
        w_ind = (ctypes.c_double * 5)(
            indicator_weights['slope_trend'],
            indicator_weights['momentum'],
            indicator_weights['moving_averages'],
            indicator_weights['macd'],
            indicator_weights['rsi'],
        )
        w_vol = (ctypes.c_double * 2)(
            volatility_score_weights['atr'],
            volatility_score_weights['price_volatility'],
        )
        w_macd = (ctypes.c_double * 3)(
            macd_weights['macd_cross'],
            macd_weights['hist_trend'],
            macd_weights['macd_momentum'],
        )
        w_rsi = (ctypes.c_double * 3)(
            rsi_weights['rsi_level'],
            rsi_weights['rsi_momentum'],
            rsi_weights['rsi_divergence'],
        )

        self._engine = self._lib.pe_create(
            self.frame_timeframes['short'],
            self.frame_timeframes['medium'],
            self.frame_timeframes['long'],
            self.frame_timeframes['global'],
            indicators_windows['macd_signal'],
            self.volume_confirmation_alpha,
            windows_c, w_ind, w_vol, w_macd, w_rsi,
        )
        if not self._engine:
            raise MemoryError("Failed to create C prediction engine")

        # ── Load frame data and compute indicators ──
        for fi, name in enumerate(FRAME_NAMES):
            if name not in compute_data_df or compute_data_df[name].empty:
                continue
            df = compute_data_df[name]
            self._load_frame(fi, df)
            self._lib.pe_compute_indicators(self._engine, fi)

        # ── Set extremes ──
        if extremes_calculator:
            if not extremes_calculator.extremes and not tests:
                extremes_calculator.fetch_and_calculate_extremes(compute_data_df)
            if extremes_calculator.extremes:
                self._set_extremes(extremes_calculator.extremes)

        self.print(
            f"CPredictionModule initialized: "
            f"short={self._lib.pe_frame_len(self._engine, 0)}, "
            f"medium={self._lib.pe_frame_len(self._engine, 1)}, "
            f"long={self._lib.pe_frame_len(self._engine, 2)}, "
            f"global={self._lib.pe_frame_len(self._engine, 3)}, "
            f"lookback={self.lookback_size}"
        )

    def __del__(self):
        if hasattr(self, '_lib') and hasattr(self, '_engine') and self._engine:
            self._lib.pe_destroy(self._engine)
            self._engine = None

    # ── Helpers ──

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
        return int((global_w * 5) * global_timeframe / short_timeframe)

    def _load_frame(self, fi: int, df: pd.DataFrame):
        """Copy DataFrame OHLCV data into the C engine."""
        n = len(df)
        ts = np.ascontiguousarray(df.index.astype(np.int64) / 1e6, dtype=np.float64)
        o  = np.ascontiguousarray(df['open'].values,  dtype=np.float64)
        h  = np.ascontiguousarray(df['high'].values,  dtype=np.float64)
        l  = np.ascontiguousarray(df['low'].values,   dtype=np.float64)
        c  = np.ascontiguousarray(df['close'].values, dtype=np.float64)
        vc = np.ascontiguousarray(df['volume_coin'].values, dtype=np.float64)
        vu = np.ascontiguousarray(df['volume_usd'].values,  dtype=np.float64)

        rc = self._lib.pe_load_frame(
            self._engine, fi, n,
            ts.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
            o.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
            h.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
            l.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
            c.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
            vc.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
            vu.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
        )
        if rc != 0:
            raise MemoryError(f"pe_load_frame failed for frame {fi} with rc={rc}")

    def _set_extremes(self, extremes: dict):
        """Convert Python extremes dict → flat C array [p5, p95] × (ex × frame)."""
        flat = np.zeros(NUM_EXTREMES * NUM_FRAMES * 2, dtype=np.float64)

        for ex_id, ex_name in enumerate(EX_NAMES):
            if ex_name not in extremes:
                continue
            ex_group = extremes[ex_name]
            for fi, fname in enumerate(FRAME_NAMES):
                if fname not in ex_group:
                    continue
                pdata = ex_group[fname]
                idx = (ex_id * NUM_FRAMES + fi) * 2
                flat[idx]     = float(pdata.get('p5', 0.0))
                flat[idx + 1] = float(pdata.get('p95', 0.0))

        self._lib.pe_set_extremes(
            self._engine,
            flat.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
            len(flat),
        )

    @staticmethod
    def _c_result_to_prediction(r: PEResult) -> PredictionResult:
        return PredictionResult(
            timestamp=pd.Timestamp(r.ts_ms, unit='ms'),
            current_price=r.current_price,
            volatility_score_short=r.vol_score[FRAME_SHORT],
            volatility_score_medium=r.vol_score[FRAME_MEDIUM],
            volatility_score_long=r.vol_score[FRAME_LONG],
            volatility_score_global=r.vol_score[FRAME_GLOBAL],
            trend_strength_short=r.trend[FRAME_SHORT],
            trend_strength_medium=r.trend[FRAME_MEDIUM],
            trend_strength_long=r.trend[FRAME_LONG],
            trend_strength_global=r.trend[FRAME_GLOBAL],
            atr_short=r.atr_val[FRAME_SHORT],
            atr_medium=r.atr_val[FRAME_MEDIUM],
            atr_long=r.atr_val[FRAME_LONG],
            atr_global=r.atr_val[FRAME_GLOBAL],
            resistance_short=r.resist[FRAME_SHORT],
            resistance_medium=r.resist[FRAME_MEDIUM],
            resistance_long=r.resist[FRAME_LONG],
            resistance_global=r.resist[FRAME_GLOBAL],
            support_short=r.sup[FRAME_SHORT],
            support_medium=r.sup[FRAME_MEDIUM],
            support_long=r.sup[FRAME_LONG],
            support_global=r.sup[FRAME_GLOBAL],
            bb_upper_short=r.bb_up[FRAME_SHORT],
            bb_upper_medium=r.bb_up[FRAME_MEDIUM],
            bb_upper_long=r.bb_up[FRAME_LONG],
            bb_upper_global=r.bb_up[FRAME_GLOBAL],
            bb_lower_short=r.bb_lo[FRAME_SHORT],
            bb_lower_medium=r.bb_lo[FRAME_MEDIUM],
            bb_lower_long=r.bb_lo[FRAME_LONG],
            bb_lower_global=r.bb_lo[FRAME_GLOBAL],
        )

    # ── Public API (matches PredictionModule) ──

    def predict(self, candle: Candle = None) -> PredictionResult:
        """
        Make prediction for the latest candle.

        Args:
            candle: If truthy, predict for the last candle (real-time mode).
                    If None, predict for all candles (backtest mode – returns list).
        """
        if candle:
            ci = self._lib.pe_frame_len(self._engine, FRAME_SHORT) - 1
            result = PEResult()
            rc = self._lib.pe_predict(self._engine, ci, ctypes.byref(result))
            if rc != 0:
                raise ValueError(f"pe_predict failed: rc={rc}, candle_index={ci}")
            pred = self._c_result_to_prediction(result)
            self.last_prediction = pred
            return pred
        else:
            return self._predict_all()

    def predict_at_index(self, candle_index: int) -> PredictionResult:
        """Make prediction for a specific candle index (for backtest cache)."""
        result = PEResult()
        rc = self._lib.pe_predict(self._engine, candle_index, ctypes.byref(result))
        if rc != 0:
            raise ValueError(f"pe_predict failed: rc={rc}, candle_index={candle_index}")
        return self._c_result_to_prediction(result)

    def _predict_all(self):
        """Backtest mode: predict for every candle from lookback_size onwards."""
        n = self._lib.pe_frame_len(self._engine, FRAME_SHORT)
        predictions = []
        for i in range(self.lookback_size, n):
            result = PEResult()
            rc = self._lib.pe_predict(self._engine, i, ctypes.byref(result))
            if rc == 0:
                predictions.append(self._c_result_to_prediction(result))
        return predictions

    def _normalize_timestamp(self, timestamp) -> pd.Timestamp:
        if isinstance(timestamp, (pd.Timestamp, datetime)):
            return pd.to_datetime(timestamp, errors='coerce')
        else:
            ts_num = pd.to_numeric(timestamp, errors='coerce')
            probe = float(ts_num.iloc[0]) if hasattr(ts_num, 'iloc') else float(ts_num)
            if probe > 1e16:
                unit = 'ns'
            elif probe > 1e11:
                unit = 'ms'
            else:
                unit = 's'
            return pd.to_datetime(ts_num, unit=unit, errors='coerce')

    def extend_dataframe_with_candle(self, new_candle: Candle, frame: str = 'short') -> pd.DataFrame:
        """
        Append a new candle and incrementally update indicators in C.

        Also keeps the Python DataFrame in sync for external code that
        accesses compute_data_df (e.g. for len()).
        """
        fi = FRAME_NAMES.index(frame)

        ts_pd = self._normalize_timestamp(new_candle.timestamp)
        if pd.isna(ts_pd):
            self.print(f"WARNING: NaT timestamp for frame='{frame}', skipping.")
            return self.compute_data_df[frame]

        ts_ms = float(ts_pd.value) / 1e6
        o  = float(new_candle.open)
        h  = float(new_candle.high)
        l  = float(new_candle.low)
        c  = float(new_candle.close)
        vc = float(new_candle.volume_coin)
        vu = float(new_candle.volume_usd)

        # ── Validation: monotonic timestamp (same as Python module) ──
        def _expected_seconds(frame_name: str) -> int:
            if frame_name == 'second':
                return 1
            key = f"{frame_name.upper()}_TIMEFRAME"
            try:
                minutes = int(settings[key])
            except Exception:
                minutes = int(settings['SHORT_TIMEFRAME'])
            return int(minutes * 60)

        expected_sec = _expected_seconds(frame)
        last_index = self.last_index_by_frame.get(frame)

        df = self.compute_data_df[frame]
        new_row = pd.DataFrame([{
            'timestamp': ts_pd,
            'open': o, 'high': h, 'low': l, 'close': c,
            'volume_coin': vc, 'volume_usd': vu,
        }])
        new_row.set_index('timestamp', inplace=True)

        if df.empty:
            self.compute_data_df[frame] = pd.concat([df, new_row], copy=False)
        else:
            new_idx = new_row.index[0]
            new_idx_naive = new_idx.tz_localize(None) if hasattr(new_idx, 'tz') and new_idx.tz is not None else new_idx
            if last_index is None:
                last_index = df.index[-1]
            last_idx_naive = last_index.tz_localize(None) if hasattr(last_index, 'tz') and last_index.tz is not None else last_index
            delta_sec = (new_idx_naive - last_idx_naive).total_seconds()

            if delta_sec == 0:
                self.compute_data_df[frame].loc[last_index, new_row.columns] = new_row.iloc[0]
                # Replace last candle in C engine (forming → closed) so prediction uses correct data
                self._lib.pe_replace_last_candle(
                    self._engine, fi, ts_ms, o, h, l, c, vc, vu
                )
                return self.compute_data_df[frame]
            elif delta_sec == -expected_sec and new_idx_naive in df.index:
                self.compute_data_df[frame].loc[new_idx, new_row.columns] = new_row.iloc[0]
                return self.compute_data_df[frame]
            elif delta_sec != expected_sec:
                self.print(
                    f"WARNING: Non-monotonic candle ts={new_idx} "
                    f"(last={last_index}, expected step={expected_sec}s) frame='{frame}'. Skipping."
                )
                return self.compute_data_df[frame]
            else:
                self.compute_data_df[frame] = pd.concat([df, new_row], copy=False)
            last_index = new_idx

        self.compute_data_df[frame] = self.compute_data_df[frame][
            ~self.compute_data_df[frame].index.duplicated(keep='last')
        ]
        self.compute_data_df[frame] = self.compute_data_df[frame].sort_index()
        last_index = self.compute_data_df[frame].index[-1]
        self.last_index_by_frame[frame] = last_index

        # ── Append to C engine and update indicators ──
        self._lib.pe_append_candle(self._engine, fi, ts_ms, o, h, l, c, vc, vu)
        self._lib.pe_update_last_indicators(self._engine, fi)

        return self.compute_data_df[frame]

    def predict_latest(self) -> PredictionResult:
        return self.predict()

    def get_latest_candle(self) -> pd.Series:
        return self.compute_data_df['short'].iloc[-1]

    def get_recent_candles(self, num_candles: int = 100) -> pd.DataFrame:
        return self.compute_data_df['short'].tail(num_candles)

    def _predict_single_candle(self, candle_index: int) -> PredictionResult:
        """For compatibility with code that calls this directly."""
        return self.predict_at_index(candle_index)
