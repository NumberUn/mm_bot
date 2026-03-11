#!/usr/bin/env python3
"""
Strip indicator columns from historical candles CSV files.
Keeps only OHLCV columns: open, high, low, close, volume_coin, volume_usd.

Usage:
    python clean_csv_indicators.py historical_candles_BTC_3m.csv
    python clean_csv_indicators.py historical_candles_BTC_3m.csv --in-place  # overwrite file
"""
import argparse
import sys
import pandas as pd

OHLCV_COLS = ['open', 'high', 'low', 'close', 'volume_coin', 'volume_usd']


def clean_csv(path: str, in_place: bool = False) -> str:
    df = pd.read_csv(path, index_col=0, parse_dates=True)
    missing = [c for c in OHLCV_COLS if c not in df.columns]
    if missing:
        print(f"ERROR: Missing required columns: {missing}", file=sys.stderr)
        sys.exit(1)
    extra = [c for c in df.columns if c not in OHLCV_COLS]
    if not extra:
        print(f"No indicator columns found in {path}")
        return path
    df_clean = df[OHLCV_COLS].copy()
    out_path = path if in_place else path.replace('.csv', '_clean.csv')
    df_clean.to_csv(out_path, index=True)
    print(f"Stripped {len(extra)} indicator columns: {extra[:5]}{'...' if len(extra) > 5 else ''}")
    print(f"Saved to: {out_path}")
    return out_path


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Strip indicators from historical candles CSV")
    p.add_argument("csv", help="Path to CSV file")
    p.add_argument("--in-place", "-i", action="store_true", help="Overwrite file in place")
    args = p.parse_args()
    clean_csv(args.csv, in_place=args.in_place)
