#!/usr/bin/env python3
"""
Validation test: compare C prediction engine vs Python PredictionModule.

Loads the same historical data, computes predictions with both engines,
and reports field-by-field differences.

Usage:
    python test_c_prediction.py config_btc.ini
"""

import sys
import os
import time
import numpy as np
import pandas as pd

from prediction_module import PredictionModule
from c_prediction_wrapper import CPredictionModule
from market_extremes_calculator import MarketExtremesCalculator
from core.enums import indicators_windows, PredictionResult, Candle
from core.timeframe_candles import build_timeframe_ohlcv_dataframes_from_short_timeframe
import configparser

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']


def load_data():
    """Load historical data and build multi-timeframe DataFrames."""
    compute_csv = settings['COMPUTE_CANDLES']
    if not os.path.isfile(compute_csv):
        compute_csv = os.path.join(os.path.dirname(__file__), compute_csv)

    print(f"Loading {compute_csv} ...")
    df = pd.read_csv(compute_csv, parse_dates=['timestamp'], index_col='timestamp')
    df = df.sort_index()
    print(f"  Loaded {len(df)} candles: {df.index[0]} → {df.index[-1]}")

    short_tf = int(settings['SHORT_TIMEFRAME'])
    tf_map = {
        'short':  short_tf,
        'medium': int(settings['MEDIUM_TIMEFRAME']),
        'long':   int(settings['LONG_TIMEFRAME']),
        'global': int(settings['GLOBAL_TIMEFRAME']),
    }

    multi = build_timeframe_ohlcv_dataframes_from_short_timeframe(
        df, short_tf, tf_map
    )
    for name, frame_df in multi.items():
        print(f"  {name}: {len(frame_df)} candles")
    return multi


def compare_predictions(py_pred: PredictionResult, c_pred: PredictionResult, idx: int):
    """Compare two PredictionResult objects field by field."""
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

    diffs = {}
    for f in fields:
        pv = getattr(py_pred, f, None)
        cv = getattr(c_pred, f, None)
        if pv is None or cv is None:
            continue
        if pd.isna(pv) and pd.isna(cv):
            continue
        if pd.isna(pv) or pd.isna(cv):
            diffs[f] = (pv, cv, float('inf'))
            continue
        abs_diff = abs(pv - cv)
        rel_diff = abs_diff / max(abs(pv), 1e-12)
        if rel_diff > 1e-6:
            diffs[f] = (pv, cv, rel_diff)
    return diffs


def main():
    # ── Load data ──
    multi = load_data()

    # ── Initialize extremes ──
    mex = MarketExtremesCalculator()

    # ── Create Python module ──
    print("\n=== Python PredictionModule ===")
    t0 = time.perf_counter()
    py_multi = {k: v.copy() for k, v in multi.items()}
    py_mod = PredictionModule(compute_data_df=py_multi, tests=False, extremes_calculator=mex)
    py_init_time = time.perf_counter() - t0
    print(f"  Init time: {py_init_time:.3f}s")

    # ── Create C module (reuse extremes from Python) ──
    print("\n=== C PredictionModule ===")
    t0 = time.perf_counter()
    c_multi = {k: v.copy() for k, v in multi.items()}
    c_mex = MarketExtremesCalculator()
    c_mex.extremes = mex.extremes
    c_mod = CPredictionModule(compute_data_df=c_multi, tests=True, extremes_calculator=c_mex)
    c_init_time = time.perf_counter() - t0
    print(f"  Init time: {c_init_time:.3f}s")
    print(f"  Speedup (init): {py_init_time / max(c_init_time, 1e-9):.1f}x")

    # ── Compare predictions at several indices ──
    lookback = py_mod.lookback_size
    n = len(py_multi['short'])
    print(f"\nlookback_size={lookback}, total short candles={n}")

    if n <= lookback:
        print("Not enough data for predictions. Need more candles.")
        return

    test_indices = []
    # First valid, middle, last, and some random
    test_indices.append(lookback)
    test_indices.append(lookback + (n - lookback) // 4)
    test_indices.append(lookback + (n - lookback) // 2)
    test_indices.append(lookback + 3 * (n - lookback) // 4)
    test_indices.append(n - 1)
    # Add 10 random indices
    rng = np.random.default_rng(42)
    test_indices.extend(rng.integers(lookback, n, size=10).tolist())
    test_indices = sorted(set(test_indices))

    print(f"\nComparing {len(test_indices)} predictions ...")
    print(f"{'Index':>8}  {'Status':>10}  {'Max Rel Diff':>14}  {'Worst Field':>28}  {'Py Time ms':>10}  {'C Time ms':>10}")
    print("-" * 100)

    total_py_time = 0
    total_c_time = 0
    total_diffs = 0
    all_max_rel = 0.0

    for idx in test_indices:
        # Python prediction
        t0 = time.perf_counter()
        py_pred = py_mod._predict_single_candle(idx)
        py_ms = (time.perf_counter() - t0) * 1000
        total_py_time += py_ms

        # C prediction
        t0 = time.perf_counter()
        c_pred = c_mod.predict_at_index(idx)
        c_ms = (time.perf_counter() - t0) * 1000
        total_c_time += c_ms

        diffs = compare_predictions(py_pred, c_pred, idx)
        max_rel = 0.0
        worst_field = ""
        for f, (pv, cv, rd) in diffs.items():
            if rd > max_rel:
                max_rel = rd
                worst_field = f
        all_max_rel = max(all_max_rel, max_rel)

        status = "OK" if max_rel < 0.01 else ("WARN" if max_rel < 0.05 else "DIFF")
        if diffs:
            total_diffs += 1

        print(f"{idx:>8}  {status:>10}  {max_rel:>14.8f}  {worst_field:>28}  {py_ms:>10.2f}  {c_ms:>10.2f}")

        # Print details for significant differences
        if max_rel > 0.01:
            for f, (pv, cv, rd) in sorted(diffs.items(), key=lambda x: -x[1][2]):
                if rd > 0.001:
                    print(f"           {f:>28}: py={pv:>14.6f}  c={cv:>14.6f}  rel={rd:.8f}")

    print("-" * 100)
    avg_py = total_py_time / len(test_indices)
    avg_c  = total_c_time / len(test_indices)
    speedup = avg_py / max(avg_c, 1e-9)
    print(f"\nSummary:")
    print(f"  Predictions tested:  {len(test_indices)}")
    print(f"  With differences:    {total_diffs}")
    print(f"  Max relative diff:   {all_max_rel:.10f}")
    print(f"  Avg Python time:     {avg_py:.2f} ms")
    print(f"  Avg C time:          {avg_c:.2f} ms")
    print(f"  Speedup:             {speedup:.0f}x")

    if all_max_rel < 0.01:
        print("\n  ✓ All predictions match within 1% tolerance!")
    elif all_max_rel < 0.05:
        print("\n  ~ Predictions match within 5% tolerance (minor differences)")
    else:
        print(f"\n  ✗ Significant differences found (max {all_max_rel:.4%})")


if __name__ == "__main__":
    main()
