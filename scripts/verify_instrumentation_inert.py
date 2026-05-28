"""Sanity: with collect_components=False, prediction outputs must be identical
to those with collect_components=True (since the instrumentation is purely
additive: just writes to self.last_components, never reads it back into logic).
"""
import sys, os, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.argv = [sys.argv[0], 'config_btc_classic_1m_binance.ini']

import pandas as pd
from core.timeframe_candles import build_timeframe_ohlcv_dataframes_from_short_timeframe
from market_extremes_calculator import MarketExtremesCalculator
from prediction_module import PredictionModule

df_short = pd.read_csv('historical_1m/1m_BTC_4y.csv')
df_short['timestamp'] = pd.to_datetime(df_short['timestamp'])
df_short = df_short.set_index('timestamp').sort_index().tail(73500).copy()

compute_data = build_timeframe_ohlcv_dataframes_from_short_timeframe(
    df_short, 1, {'short': 1, 'medium': 15, 'long': 60, 'global': 240}
)
pred_start_ts = compute_data['short'].index[-5]

pm = PredictionModule(compute_data_df=compute_data, tests=True, extremes_calculator=None)
for frame in pm.compute_data_df:
    pm.compute_data_df[frame] = pm._add_technical_indicators(pm.compute_data_df[frame].copy(), frame)

extremes_input = {f: pm.compute_data_df[f][pm.compute_data_df[f].index < pred_start_ts]
                  for f in pm.compute_data_df}
extremes_calc = MarketExtremesCalculator()
extremes = extremes_calc.fetch_and_calculate_extremes(extremes_input)
pm.extremes_calculator = extremes_calc
pm.extremes_calculator.extremes = extremes

short_idx = pm.compute_data_df['short'].index
pred_indices = list(range(len(short_idx) - 5, len(short_idx)))

results = {}
for flag in (False, True):
    pm.collect_components = flag
    out = []
    for i in pred_indices:
        pm.last_components = {}
        pr = pm._predict_single_candle(i)
        out.append((pr.trend_strength_short, pr.trend_strength_medium,
                    pr.trend_strength_long, pr.trend_strength_global,
                    pr.volatility_score_short, pr.volatility_score_medium,
                    pr.volatility_score_long, pr.volatility_score_global))
    results[flag] = out

mismatch = 0
for r_off, r_on in zip(results[False], results[True]):
    for a, b in zip(r_off, r_on):
        if a is None or b is None:
            continue
        if abs(a - b) > 1e-15:
            mismatch += 1
print(f"Compared {len(pred_indices) * 8} scalar outputs (4 trend + 4 vol per candle × {len(pred_indices)} candles)")
print(f"Mismatches: {mismatch}")
print("PASS" if mismatch == 0 else "FAIL")
