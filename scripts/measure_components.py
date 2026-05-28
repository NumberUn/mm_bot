"""Diagnostic: dump pre-weight component values for trend_strength and volatility_score.

Runs PredictionModule with collect_components=True over a slice of 1m BTC history
and writes a wide CSV: one row per prediction, ~60 columns covering every
component used inside calculate_volatility_score / calculate_trend_strength /
_calculate_macd_trend / _calculate_rsi_trend across all 4 timeframes.

Usage:
    python scripts/measure_components.py <config.ini> <csv_path> <num_predictions> <out_csv>

Example:
    python scripts/measure_components.py config_btc_classic_1m_binance.ini \
        historical_1m/1m_BTC_4y.csv 500 component_dump.csv
"""
import sys
import os
import time
import pandas as pd
import numpy as np

T0 = time.time()
def log(msg):
    print(f"[{time.time()-T0:6.1f}s] {msg}", flush=True)

# Wire sys.argv BEFORE importing prediction_module (its module-level body reads sys.argv[1]).
CONFIG_PATH = sys.argv[1]
CSV_PATH = sys.argv[2]
NUM_PREDICTIONS = int(sys.argv[3])
OUT_CSV = sys.argv[4]
# Optional chunking — process only [CHUNK_OFFSET, CHUNK_OFFSET+CHUNK_SIZE) of the
# prediction window. Lets us split big runs across multiple bash sessions.
CHUNK_SIZE = int(sys.argv[5]) if len(sys.argv) > 5 else NUM_PREDICTIONS
CHUNK_OFFSET = int(sys.argv[6]) if len(sys.argv) > 6 else 0

# prediction_module expects sys.argv[1] to be the config path — already true.
# market_extremes_calculator reads the same global config.

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.timeframe_candles import build_timeframe_ohlcv_dataframes_from_short_timeframe
from market_extremes_calculator import MarketExtremesCalculator
from prediction_module import PredictionModule
import configparser

cfg = configparser.ConfigParser()
cfg.read(CONFIG_PATH, "utf-8")
S = cfg['SETTINGS']
SHORT = int(S['SHORT_TIMEFRAME'])
MEDIUM = int(S['MEDIUM_TIMEFRAME'])
LONG = int(S['LONG_TIMEFRAME'])
GLOBAL = int(S['GLOBAL_TIMEFRAME'])

log(f"[cfg] frames: short={SHORT}m medium={MEDIUM}m long={LONG}m global={GLOBAL}m")

# Load enough history. We need:
#   data_timespan[global] = 45 days of GLOBAL bars to compute extremes
#   + lookback_size short bars for indicators
#   + NUM_PREDICTIONS short bars for actual predictions
# Minimum needed: max(45 days for global-frame extremes, 25 days lookback) = 45 days.
# Tight slice keeps the per-frame indicator pre-compute (POC/CHoCH Python loops) fast.
DAYS_BUFFER = 50
short_per_day = 1440 // SHORT
n_rows = DAYS_BUFFER * short_per_day + NUM_PREDICTIONS + 1000
log(f"[load] reading last ~{n_rows} rows of {CSV_PATH}")

df_short = pd.read_csv(CSV_PATH)
df_short['timestamp'] = pd.to_datetime(df_short['timestamp'])
df_short = df_short.set_index('timestamp').sort_index()
df_short = df_short.tail(n_rows).copy()
log(f"[load] short rows: {len(df_short)}, range {df_short.index[0]} → {df_short.index[-1]}")

# Build the 4-frame dict.
compute_data = build_timeframe_ohlcv_dataframes_from_short_timeframe(
    df_short,
    short_timeframe_minutes=SHORT,
    timeframe_minutes_by_group_name={'short': SHORT, 'medium': MEDIUM, 'long': LONG, 'global': GLOBAL},
)
for k, v in compute_data.items():
    log(f"[frames] {k}: {len(v)} bars")

# ---------- Prediction module on full window (compute indicators ONCE) ----------
prediction_start_ts = compute_data['short'].index[-NUM_PREDICTIONS]
log(f"[split] prediction window starts at {prediction_start_ts}")

pm = PredictionModule(compute_data_df=compute_data, tests=True, extremes_calculator=None)
for frame in pm.compute_data_df:
    pm.compute_data_df[frame] = pm._add_technical_indicators(
        pm.compute_data_df[frame].copy(), frame
    )
log(f"[indicators] computed on full slice")

# ---------- Extremes ----------
# Build a sliced view of the SAME (already-computed) frames, cutting OFF the
# prediction window so percentile baselines don't see future candles.
# extremes_calc.fetch_and_calculate_extremes internally takes iloc[-data_timespan:]
# of whatever we pass it, so a sliced-before-prediction view is the correct input.
extremes_input = {}
for frame in pm.compute_data_df:
    full = pm.compute_data_df[frame]
    extremes_input[frame] = full[full.index < prediction_start_ts]

extremes_calc = MarketExtremesCalculator()
extremes = extremes_calc.fetch_and_calculate_extremes(extremes_input)
log(f"[extremes] computed {len(extremes)} groups")

# Attach the calc back to the prediction module.
pm.extremes_calculator = extremes_calc
pm.extremes_calculator.extremes = extremes

# Turn on the diagnostic instrumentation.
pm.collect_components = True

# Identify the absolute candle indices we will predict on.
short_idx = pm.compute_data_df['short'].index
pred_indices = list(range(len(short_idx) - NUM_PREDICTIONS, len(short_idx)))
# Guard: ensure all indices have enough lookback.
first_valid = pm.lookback_size
pred_indices = [i for i in pred_indices if i >= first_valid]
# Apply chunk window.
pred_indices = pred_indices[CHUNK_OFFSET:CHUNK_OFFSET + CHUNK_SIZE]
log(f"[predict] will run {len(pred_indices)} predictions (chunk offset={CHUNK_OFFSET}, size={CHUNK_SIZE}, lookback={pm.lookback_size})")

FRAMES = ['short', 'medium', 'long', 'global']

# Streaming write — if the run is interrupted by timeout, the partial CSV still
# holds every prediction completed so far.
import csv
fieldnames = ['timestamp', 'price']
for frame in FRAMES:
    fieldnames += [
        f'vol_atr_ratio_{frame}', f'vol_price_volatility_{frame}', f'vol_score_{frame}',
        f'tr_slope_{frame}', f'tr_momentum_{frame}', f'tr_ma_{frame}',
        f'tr_macd_{frame}', f'tr_rsi_{frame}', f'tr_strength_{frame}',
        f'macd_cross_{frame}', f'macd_hist_trend_{frame}', f'macd_momentum_{frame}',
        f'rsi_level_{frame}', f'rsi_momentum_{frame}', f'rsi_divergence_{frame}',
    ]

fout = open(OUT_CSV, 'w', newline='')
writer = csv.DictWriter(fout, fieldnames=fieldnames)
writer.writeheader()

ok = 0
fail = 0
last_log = 0
for i in pred_indices:
    pm.last_components = {}  # reset
    try:
        pred = pm._predict_single_candle(i)
    except Exception:
        fail += 1
        continue
    if pred is None:
        fail += 1
        continue
    row = {'timestamp': short_idx[i], 'price': pred.current_price}
    lc = pm.last_components
    for frame in FRAMES:
        v = lc.get('volatility', {}).get(frame, {})
        row[f'vol_atr_ratio_{frame}'] = v.get('atr_ratio', np.nan)
        row[f'vol_price_volatility_{frame}'] = v.get('pv_ratio', v.get('price_volatility', np.nan))
        row[f'vol_score_{frame}'] = v.get('volatility_score', np.nan)
        t = lc.get('trend', {}).get(frame, {})
        row[f'tr_slope_{frame}'] = t.get('slope_trend', np.nan)
        row[f'tr_momentum_{frame}'] = t.get('momentum_trend', np.nan)
        row[f'tr_ma_{frame}'] = t.get('ma_trend', np.nan)
        row[f'tr_macd_{frame}'] = t.get('macd_trend', np.nan)
        row[f'tr_rsi_{frame}'] = t.get('rsi_trend', np.nan)
        row[f'tr_strength_{frame}'] = t.get('trend_strength', np.nan)
        m = lc.get('macd', {}).get(frame, {})
        row[f'macd_cross_{frame}'] = m.get('macd_cross', np.nan)
        row[f'macd_hist_trend_{frame}'] = m.get('hist_trend', np.nan)
        row[f'macd_momentum_{frame}'] = m.get('macd_momentum', np.nan)
        r = lc.get('rsi', {}).get(frame, {})
        row[f'rsi_level_{frame}'] = r.get('rsi_level', np.nan)
        row[f'rsi_momentum_{frame}'] = r.get('rsi_momentum', np.nan)
        row[f'rsi_divergence_{frame}'] = r.get('divergence_factor', np.nan)
    writer.writerow(row)
    ok += 1
    if ok - last_log >= 500:
        fout.flush()
        log(f"[predict] progress ok={ok} fail={fail}")
        last_log = ok

fout.flush()
fout.close()
log(f"[predict] FINAL ok={ok} fail={fail}")
log(f"[write] {OUT_CSV}")
