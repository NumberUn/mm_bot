#!/usr/bin/env python3
"""Trim an OHLCV CSV to a [start, end] timestamp window.

Why
===
For compliance / verification sim runs we only need history covering
(compliance_window + max_lookback). The master CSV
(historical_1m/1m_BTC_150d_okx.csv) is 150 days. Building pred_cache
against the full master is overkill — most of the work is spent computing
predictions that the compliance run will never touch. Trim to a smaller
window and the cache build runs ~3x faster (linear in input length).

Preserves column order from the source CSV exactly. Pure pandas
filter, no transformation.

Usage
=====
    python3 scripts/trim_csv_window.py \\
        --input historical_1m/1m_BTC_150d_okx.csv \\
        --output historical_1m/1m_BTC_compliance_short.csv \\
        --start  2026-04-08T00:00:00 \\
        --end    2026-05-25T23:59:59
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd


def main() -> int:
    ap = argparse.ArgumentParser(description="Trim an OHLCV CSV to a [start, end] timestamp window.")
    ap.add_argument("--input",  required=True, help="Source CSV path.")
    ap.add_argument("--output", required=True, help="Destination CSV path (overwrites if exists).")
    ap.add_argument("--start",  required=True, help="UTC ISO start timestamp (inclusive), e.g. 2026-04-08T00:00:00")
    ap.add_argument("--end",    help="UTC ISO end timestamp (inclusive). If omitted, take to end of source.")
    args = ap.parse_args()

    src = Path(args.input)
    dst = Path(args.output)
    if not src.exists():
        print(f"ABORT: source missing: {src}")
        return 2

    print(f"  loading {src} ...")
    df = pd.read_csv(src)
    if 'timestamp' not in df.columns:
        print(f"ABORT: 'timestamp' column missing. Columns: {list(df.columns)}")
        return 3
    df['timestamp'] = pd.to_datetime(df['timestamp'])
    n_in = len(df)
    src_min = df['timestamp'].min()
    src_max = df['timestamp'].max()
    print(f"  input rows={n_in:,}  range=[{src_min} .. {src_max}]")

    start_ts = pd.Timestamp(args.start)
    end_ts   = pd.Timestamp(args.end) if args.end else src_max
    print(f"  window: [{start_ts} .. {end_ts}]")

    mask = (df['timestamp'] >= start_ts) & (df['timestamp'] <= end_ts)
    trimmed = df.loc[mask].copy()
    n_out = len(trimmed)
    if n_out == 0:
        print(f"ABORT: window selects 0 rows. Check start/end vs source range.")
        return 4

    out_min = trimmed['timestamp'].min()
    out_max = trimmed['timestamp'].max()
    days = (out_max - out_min).total_seconds() / 86400
    print(f"  output rows={n_out:,}  range=[{out_min} .. {out_max}]  span={days:.2f} days")
    print(f"  reduction: {n_out/n_in*100:.1f}% of source")

    dst.parent.mkdir(parents=True, exist_ok=True)
    trimmed.to_csv(dst, index=False)
    print(f"  wrote {dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
