#!/usr/bin/env python3
"""
Split a time-indexed 1-second OHLCV CSV into contiguous day spans.

Example:
  python split_csv_by_days.py historical_1s_ETH_90d.csv --days 30 31 29

Assumptions:
  - The CSV's first column is a timestamp (parseable by pandas) and is used as index.
  - Rows are in chronological order or can be sorted by index.
  - Continuous slicing by time boundaries is acceptable even if some seconds are missing.
"""

import argparse
import os
from pathlib import Path
import pandas as pd


def split_by_days(df: pd.DataFrame, day_spans: list[int]) -> list[pd.DataFrame]:
    """Split DataFrame into contiguous time-based spans with given day lengths.

    Args:
        df: Pandas DataFrame with a DatetimeIndex
        day_spans: List of integers representing day lengths (e.g., [30, 31, 29])

    Returns:
        List of DataFrame slices corresponding to the provided day spans, in order.
    """
    if df.empty:
        return [df.copy() for _ in day_spans]

    # Ensure datetime index and sorted order
    if not isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.to_datetime(df.index, errors="coerce")
    df = df.sort_index()

    parts: list[pd.DataFrame] = []
    start_ts = df.index[0]
    cur_start = start_ts
    for days in day_spans:
        cur_end = cur_start + pd.Timedelta(days=days)
        # Left-closed, right-open interval [cur_start, cur_end)
        mask = (df.index >= cur_start) & (df.index < cur_end)
        parts.append(df.loc[mask])
        cur_start = cur_end
    return parts


def build_output_paths(input_path: Path, day_spans: list[int]) -> list[Path]:
    stem = input_path.stem  # e.g., historical_1s_ETH_90d
    suffix = input_path.suffix or ".csv"
    out_paths: list[Path] = []
    for i, days in enumerate(day_spans, start=1):
        out_name = f"{stem}_part{i}_{days}d{suffix}"
        out_paths.append(input_path.with_name(out_name))
    return out_paths


def main():
    parser = argparse.ArgumentParser(description="Split a time-indexed CSV into contiguous day spans.")
    parser.add_argument("input", type=str, help="Path to input CSV (first column is timestamp index)")
    parser.add_argument("--days", nargs="+", type=int, default=[30, 31, 29],
                        help="Day spans to split (default: 30 31 29)")
    parser.add_argument("--no-header", action="store_true",
                        help="Set if the CSV has no header row")
    parser.add_argument("--index-col", type=int, default=0,
                        help="Index column position (default: 0)")

    args = parser.parse_args()
    in_path = Path(args.input)
    if not in_path.exists():
        raise FileNotFoundError(f"Input file not found: {in_path}")

    # Read CSV with timestamp index
    header = None if args.no_header else "infer"
    df = pd.read_csv(in_path, index_col=args.index_col, parse_dates=True, header=header)

    parts = split_by_days(df, args.days)
    out_paths = build_output_paths(in_path, args.days)

    for part_df, out_path in zip(parts, out_paths):
        # Ensure directory exists
        os.makedirs(out_path.parent, exist_ok=True)
        # Preserve index in output
        part_df.to_csv(out_path)
        print(f"Wrote {len(part_df):,} rows -> {out_path}")


if __name__ == "__main__":
    main()


