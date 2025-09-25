#!/usr/bin/env python3
import argparse
import pandas as pd
import numpy as np
from pathlib import Path


def infer_freq_from_index(idx: pd.DatetimeIndex) -> str:
    # Try pandas inference first
    try:
        inferred = pd.infer_freq(idx)
        if inferred:
            return inferred
    except Exception:
        pass
    # Fallback to mode of diffs
    if len(idx) < 2:
        return 'S'
    deltas = (idx[1:] - idx[:-1]).to_series().dt.total_seconds()
    sec = float(deltas.mode().iloc[0]) if not deltas.mode().empty else float(deltas.median())
    if sec <= 1.5:
        return 'S'  # seconds
    if sec <= 60:
        return f'{int(round(sec))}S'
    minutes = int(round(sec / 60))
    return f'{minutes}T'


def fill_missing(df: pd.DataFrame, freq: str) -> tuple[pd.DataFrame, int]:
    # Ensure datetime index sorted
    df = df.sort_index()
    full_index = pd.date_range(start=df.index[0], end=df.index[-1], freq=freq)
    missing_count = len(full_index.difference(df.index))
    # Reindex
    df_re = df.reindex(full_index)
    # Forward fill OHLC separately; if first entries are NaN, backfill once
    for col in ['open', 'high', 'low', 'close']:
        if col in df_re.columns:
            df_re[col] = df_re[col].ffill().bfill()
    # Volume columns: set newly created rows to 0, keep existing as-is
    for vol_col in ['volume', 'volume_coin', 'volume_usd']:
        if vol_col in df_re.columns:
            mask_new = df_re[vol_col].isna()
            df_re.loc[mask_new, vol_col] = 0.0
            # For original NaNs in source (rare), fill with 0 as well
            df_re[vol_col] = df_re[vol_col].fillna(0.0)
    # Any remaining numeric NaNs -> forward/back fill then 0
    num_cols = df_re.select_dtypes(include=[np.number]).columns
    df_re[num_cols] = df_re[num_cols].ffill().bfill().fillna(0)
    return df_re, int(missing_count)


def main():
    p = argparse.ArgumentParser(description='Fill missing candles in a CSV by reindexing to uniform timeline.')
    p.add_argument('input_csv', help='Path to input CSV with datetime index')
    p.add_argument('--freq', help='Target frequency (e.g., S, 3T, 1min). If omitted, inferred.', default=None)
    p.add_argument('--output', help='Output CSV path. If omitted, overwrite input with .bak backup.', default=None)
    p.add_argument('--dry-run', action='store_true', help='Do not write output, only print summary')
    args = p.parse_args()

    in_path = Path(args.input_csv)
    if not in_path.exists():
        raise SystemExit(f"Input file not found: {in_path}")

    df = pd.read_csv(in_path, index_col=0, parse_dates=True)
    # Normalize column names to expected schema
    expected = ['open', 'high', 'low', 'close']
    for col in expected:
        if col not in df.columns:
            raise SystemExit(f"Missing required column '{col}' in input CSV")

    # Determine frequency
    freq = args.freq or infer_freq_from_index(df.index)

    filled, missing = fill_missing(df, freq)

    print(f"Detected frequency: {freq}")
    print(f"Original candles: {len(df):,}")
    print(f"New timeline size: {len(filled):,}")
    print(f"Missing candles inserted: {missing:,}")

    if args.dry_run:
        return

    out_path = Path(args.output) if args.output else in_path
    if args.output is None:
        # Backup
        bak = in_path.with_suffix(in_path.suffix + '.bak')
        if not bak.exists():
            bak.write_bytes(in_path.read_bytes())
        print(f"Backup saved to: {bak}")

    filled.to_csv(out_path)
    print(f"Written filled CSV to: {out_path}")


if __name__ == '__main__':
    main()


