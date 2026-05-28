"""Analyze the per-component CSV produced by measure_components.py.

Reports for each frame (short/medium/long/global):
  1. Distribution stats per component: mean, std, p5, p50, p95, max|x|
  2. Correlation matrix WITHIN each composite block (volatility, trend, macd, rsi)
  3. "Effective contribution" — how much each component's weighted version
     drives the variance of the final composite. This is the key number for
     deciding whether weights are doing what we think they're doing.

Usage:
    python scripts/analyze_components.py <component_dump.csv>
"""
import sys
import os
import pandas as pd
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.enums import (
    volatility_score_weights,
    indicator_weights,
    macd_weights,
    rsi_weights,
)

CSV_IN = sys.argv[1]
df = pd.read_csv(CSV_IN)
print(f"Loaded {CSV_IN}: shape={df.shape}")
print(f"Range: {df['timestamp'].iloc[0]} → {df['timestamp'].iloc[-1]}")
print()

FRAMES = ['short', 'medium', 'long', 'global']


def stats_block(title, cols_by_frame):
    """Print distribution stats for a set of columns, grouped by frame."""
    print(f"=== {title} — distribution stats ===")
    rows = []
    for frame in FRAMES:
        for label, col in cols_by_frame[frame]:
            s = df[col].dropna()
            if len(s) == 0:
                continue
            rows.append({
                'frame': frame,
                'component': label,
                'mean': s.mean(),
                'std': s.std(),
                'p5': s.quantile(0.05),
                'p50': s.quantile(0.50),
                'p95': s.quantile(0.95),
                'max_abs': s.abs().max(),
            })
    st = pd.DataFrame(rows)
    # pretty print with controlled precision
    with pd.option_context('display.float_format', '{:.5g}'.format,
                           'display.width', 160,
                           'display.max_rows', None):
        print(st.to_string(index=False))
    print()
    return st


def corr_block(title, cols_by_frame):
    """Print correlation matrix per frame across a set of components."""
    print(f"=== {title} — correlation matrix per frame ===")
    for frame in FRAMES:
        labels = [lbl for lbl, _ in cols_by_frame[frame]]
        cols = [col for _, col in cols_by_frame[frame]]
        sub = df[cols].rename(columns=dict(zip(cols, labels)))
        corr = sub.corr()
        print(f"--- {frame} ---")
        with pd.option_context('display.float_format', '{:+.3f}'.format,
                               'display.width', 160):
            print(corr.to_string())
        print()


def contribution_block(title, cols_by_frame, weights, final_col_fmt):
    """For each frame, compute std(component*weight)/std(final) — the effective
    fraction of the final composite's variance attributable to each weighted
    component. Sum may not equal 1.0 because of correlations, but the relative
    magnitudes show which components actually drive the output."""
    print(f"=== {title} — effective contribution (std(w·x)/std(final)) ===")
    rows = []
    for frame in FRAMES:
        final_col = final_col_fmt.format(frame=frame)
        final_std = df[final_col].dropna().std()
        for label, col in cols_by_frame[frame]:
            if label not in weights:
                continue
            w = weights[label]
            comp = df[col].dropna()
            weighted_std = (comp * w).std()
            rows.append({
                'frame': frame,
                'component': label,
                'weight': w,
                'std(x)': comp.std(),
                'std(w·x)': weighted_std,
                'contrib_ratio': weighted_std / final_std if final_std > 0 else np.nan,
                'final_std': final_std,
            })
    cb = pd.DataFrame(rows)
    with pd.option_context('display.float_format', '{:.5g}'.format,
                           'display.width', 160,
                           'display.max_rows', None):
        print(cb.to_string(index=False))
    print()
    return cb


# ---------- 1. VOLATILITY SCORE ----------
volatility_cols = {
    frame: [
        ('atr_ratio', f'vol_atr_ratio_{frame}'),
        ('price_volatility', f'vol_price_volatility_{frame}'),
    ] for frame in FRAMES
}
stats_block("VOLATILITY components", volatility_cols)
corr_block("VOLATILITY", volatility_cols)
# Code key 'atr' maps to our label 'atr_ratio'; pass actual numeric weights.
contribution_block(
    "VOLATILITY → volatility_score",
    volatility_cols,
    {'atr_ratio': volatility_score_weights['atr'],
     'price_volatility': volatility_score_weights['price_volatility']},
    'vol_score_{frame}',
)

# ---------- 2. INDICATOR_WEIGHTS (trend_strength) ----------
trend_cols = {
    frame: [
        ('slope_trend', f'tr_slope_{frame}'),
        ('momentum', f'tr_momentum_{frame}'),
        ('moving_averages', f'tr_ma_{frame}'),
        ('macd', f'tr_macd_{frame}'),
        ('rsi', f'tr_rsi_{frame}'),
    ] for frame in FRAMES
}
stats_block("TREND_STRENGTH components", trend_cols)
corr_block("TREND_STRENGTH", trend_cols)
contribution_block(
    "TREND_STRENGTH → trend_strength",
    trend_cols, indicator_weights,
    'tr_strength_{frame}',
)

# ---------- 3. MACD_WEIGHTS ----------
macd_cols = {
    frame: [
        ('macd_cross', f'macd_cross_{frame}'),
        ('hist_trend', f'macd_hist_trend_{frame}'),
        ('macd_momentum', f'macd_momentum_{frame}'),
    ] for frame in FRAMES
}
stats_block("MACD components", macd_cols)
corr_block("MACD", macd_cols)
contribution_block(
    "MACD → macd_trend",
    macd_cols, macd_weights,
    'tr_macd_{frame}',
)

# ---------- 4. RSI_WEIGHTS ----------
rsi_cols = {
    frame: [
        ('rsi_level', f'rsi_level_{frame}'),
        ('rsi_momentum', f'rsi_momentum_{frame}'),
        ('rsi_divergence', f'rsi_divergence_{frame}'),
    ] for frame in FRAMES
}
stats_block("RSI components", rsi_cols)
corr_block("RSI", rsi_cols)
contribution_block(
    "RSI → rsi_trend",
    rsi_cols, rsi_weights,
    'tr_rsi_{frame}',
)
