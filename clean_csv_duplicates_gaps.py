#!/usr/bin/env python3
"""
Script to find and print all gaps in CSV historical data files.
"""

import pandas as pd
import sys
import os
import argparse


def detect_expected_interval(df: pd.DataFrame) -> pd.Timedelta:
    """
    Detect the most common interval between consecutive timestamps.
    Returns the expected interval as a Timedelta.
    """
    if len(df) < 2:
        return pd.Timedelta(seconds=1)
    
    # Calculate intervals between consecutive timestamps
    intervals = df.index.to_series().diff().dropna()
    
    if len(intervals) == 0:
        return pd.Timedelta(seconds=1)
    
    # Get the most common interval (mode)
    intervals_seconds = intervals.dt.total_seconds().round()
    most_common_seconds = intervals_seconds.mode()
    
    if len(most_common_seconds) > 0:
        expected_seconds = int(most_common_seconds.iloc[0])
    else:
        # Fallback to median if mode doesn't work
        expected_seconds = int(intervals_seconds.median())
    
    return pd.Timedelta(seconds=expected_seconds)


def find_all_gaps(df: pd.DataFrame, expected_interval: pd.Timedelta, gap_threshold_multiplier: float = 2.0):
    """
    Find all gaps in the time series.
    A gap is defined as an interval that is significantly larger than the expected interval.
    
    Args:
        df: DataFrame with datetime index
        expected_interval: Expected time interval between consecutive candles
        gap_threshold_multiplier: Multiplier for gap detection (default 2.0 = 2x expected interval)
    
    Returns:
        List of tuples: (gap_index, timestamp_before, timestamp_after, gap_size)
    """
    if len(df) < 2:
        return []
    
    gap_threshold = expected_interval * gap_threshold_multiplier
    gaps = []
    
    # Calculate intervals between consecutive timestamps
    # diff() gives the difference from previous row, so intervals[i] is the gap before timestamp i
    intervals = df.index.to_series().diff().dropna()
    
    # Find all gaps (interval > threshold)
    for i in range(1, len(df)):
        timestamp_after = df.index[i]
        timestamp_before = df.index[i - 1]
        gap_size = intervals.iloc[i]  # Interval at position i (gap between i-1 and i)
        
        if gap_size > gap_threshold:
            gaps.append((i, timestamp_before, timestamp_after, gap_size))
    
    return gaps


def find_gaps_in_csv(input_path: str, gap_threshold_multiplier: float = 2.0):
    """
    Find and print all gaps in a CSV file.
    
    Args:
        input_path: Path to input CSV file
        gap_threshold_multiplier: Multiplier for gap detection (default 2.0)
    """
    if not os.path.exists(input_path):
        print(f"Error: Input file not found: {input_path}")
        return False
    
    print(f"Loading CSV file: {input_path}")
    
    # Load CSV
    try:
        df = pd.read_csv(input_path, index_col=0, parse_dates=True, on_bad_lines='skip')
    except Exception as e:
        print(f"Error loading CSV: {e}")
        return False
    
    if df.empty:
        print("Error: CSV file is empty")
        return False
    
    print(f"Total rows: {len(df):,}")
    print(f"Date range: {df.index[0]} to {df.index[-1]}")
    
    # Sort by timestamp
    df = df.sort_index()
    
    # Remove duplicate timestamps for gap detection (keep last occurrence)
    duplicates_before = len(df)
    df = df[~df.index.duplicated(keep='last')]
    duplicates_removed = duplicates_before - len(df)
    
    if duplicates_removed > 0:
        print(f"Removed {duplicates_removed:,} duplicate timestamps for analysis")
        print(f"Rows after deduplication: {len(df):,}")
    
    # Detect expected interval
    expected_interval = detect_expected_interval(df)
    print(f"\nDetected expected interval: {expected_interval}")
    print(f"Gap threshold: {expected_interval * gap_threshold_multiplier} ({gap_threshold_multiplier}x expected interval)")
    print()
    
    # Find all gaps and print incrementally
    print("Scanning for gaps...\n")
    
    gap_count = 0
    gap_threshold = expected_interval * gap_threshold_multiplier
    
    # Iterate through the dataframe and print gaps as we find them
    for i in range(1, len(df)):
        timestamp_after = df.index[i]
        timestamp_before = df.index[i - 1]
        gap_size = timestamp_after - timestamp_before
        
        if gap_size > gap_threshold:
            gap_count += 1
            gap_seconds = gap_size.total_seconds()
            print(f"Gap #{gap_count}:")
            print(f"  Index: {i}")
            print(f"  Timestamp before: {timestamp_before}")
            print(f"  Timestamp after: {timestamp_after}")
            print(f"  Gap size: {gap_size} ({gap_seconds:.1f} seconds)")
            print()
    
    if gap_count == 0:
        print("No gaps detected!")
    else:
        print(f"Summary: {gap_count} gap(s) found in the dataset")
    
    return True


def main():
    parser = argparse.ArgumentParser(
        description='Find and print all gaps in CSV historical data',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Find gaps in a CSV file
  python clean_csv_duplicates_gaps.py historical_1s_BTC_372d.csv
  
  # Use custom gap threshold (3x expected interval)
  python clean_csv_duplicates_gaps.py input.csv --gap-threshold 3.0
        """
    )
    
    parser.add_argument('input_file', help='Input CSV file path')
    parser.add_argument('--gap-threshold', type=float, default=2.0,
                       help='Gap detection threshold multiplier (default: 2.0)')
    
    args = parser.parse_args()
    
    success = find_gaps_in_csv(
        input_path=args.input_file,
        gap_threshold_multiplier=args.gap_threshold
    )
    
    sys.exit(0 if success else 1)


if __name__ == '__main__':
    main()


