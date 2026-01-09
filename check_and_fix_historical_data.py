#!/usr/bin/env python3
"""
Script to check for gaps and duplicates in historical CSV files,
and fix them using Binance API.
"""

import pandas as pd
import os
import time
from typing import List, Tuple
from datetime import timezone
from clients.binance import BinanceClient


def load_csv(path: str) -> pd.DataFrame:
    """Load CSV file with timestamp index."""
    if not os.path.exists(path):
        print(f"File not found: {path}")
        return pd.DataFrame()
    
    df = pd.read_csv(path, index_col=0, parse_dates=True, on_bad_lines='skip')
    df = df.sort_index()
    
    # Ensure expected columns exist
    expected = ['open', 'high', 'low', 'close', 'volume', 'volume_coin', 'volume_usd']
    for col in expected:
        if col not in df.columns:
            df[col] = 0.0
    
    return df


def find_missing_1s_intervals(df: pd.DataFrame) -> List[Tuple[pd.Timestamp, pd.Timestamp]]:
    """Find missing 1-second intervals in the data."""
    if df.empty:
        return []
    
    # Build complete 1s range from first to last
    full = pd.date_range(start=df.index[0], end=df.index[-1], freq='1s')
    present = pd.Index(df.index)
    missing = full.difference(present)
    
    if len(missing) == 0:
        return []
    
    # Group consecutive seconds into intervals [start, end]
    intervals: List[Tuple[pd.Timestamp, pd.Timestamp]] = []
    start = missing[0]
    prev = missing[0]
    
    for ts in missing[1:]:
        if (ts - prev).total_seconds() == 1:
            prev = ts
            continue
        intervals.append((start, prev))
        start = ts
        prev = ts
    
    intervals.append((start, prev))
    return intervals


def find_duplicates(df: pd.DataFrame) -> pd.DataFrame:
    """Find duplicate timestamps in the dataframe."""
    duplicates = df[df.index.duplicated(keep=False)]
    return duplicates


def fetch_gap_candles_binance(
    client: BinanceClient,
    pair: str,
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
    interval: str = '1s'
) -> List[dict]:
    """Fetch candles from Binance API to fill a gap."""
    # Convert timestamps to milliseconds
    start_ms = int(start_ts.timestamp() * 1000)
    end_ms = int(end_ts.timestamp() * 1000)
    
    # Calculate how many seconds we need
    gap_seconds = int((end_ts - start_ts).total_seconds()) + 1
    
    # Binance API limit is 1000 candles per request
    if gap_seconds > 1000:
        print(f"  Warning: Gap too large ({gap_seconds} seconds), splitting into batches...")
    
    all_candles = []
    current_start_ms = start_ms
    batch_size = 1000
    
    while current_start_ms < end_ms:
        # Fetch batch
        candles = client.get_candles(
            pair=pair,
            interval=interval,
            startTime=current_start_ms,
            endTime=end_ms,
            limit=batch_size
        )
        
        if candles is None:
            print(f"  Error: Failed to fetch candles from Binance")
            break
        
        if len(candles) == 0:
            break
        
        # Convert to our format
        for candle in candles:
            row = client.convert_candle_to_csv_format(candle)
            all_candles.append(row)
        
        # Move to next batch
        last_candle_time = candles[-1][0]
        current_start_ms = last_candle_time + 1000  # Move to next second
        
        # Rate limiting
        time.sleep(0.1)
        
        # If we got less than batch_size, we're done
        if len(candles) < batch_size:
            break
    
    return all_candles


def candles_to_df(candles: List[dict]) -> pd.DataFrame:
    """Convert list of candle dictionaries to DataFrame."""
    if not candles:
        return pd.DataFrame(columns=['open', 'high', 'low', 'close', 'volume', 'volume_coin', 'volume_usd'])
    
    data = []
    for candle in candles:
        data.append({
            'timestamp': pd.to_datetime(candle['timestamp']),
            'open': candle['open'],
            'high': candle['high'],
            'low': candle['low'],
            'close': candle['close'],
            'volume': candle['volume'],
            'volume_coin': candle['volume_coin'],
            'volume_usd': candle['volume_usd'],
        })
    
    df = pd.DataFrame(data)
    df = df.set_index('timestamp').sort_index()
    return df


def check_and_fix_file(file_path: str, pair: str = 'BTCUSDT'):
    """Check and fix gaps and duplicates in a CSV file."""
    print(f"\n{'='*80}")
    print(f"Processing: {file_path}")
    print(f"{'='*80}")
    
    # Load the file
    df = load_csv(file_path)
    
    if df.empty:
        print(f"File is empty or could not be loaded.")
        return
    
    original_count = len(df)
    print(f"Original row count: {original_count:,}")
    print(f"Date range: {df.index[0]} to {df.index[-1]}")
    
    # Check for duplicates
    duplicates_df = find_duplicates(df)
    duplicate_count = len(duplicates_df)
    
    if duplicate_count > 0:
        print(f"\nFound {duplicate_count:,} duplicate timestamps")
        # Remove duplicates, keeping the last occurrence
        df = df[~df.index.duplicated(keep='last')]
        print(f"Removed duplicates. New row count: {len(df):,}")
    else:
        print("\nNo duplicates found.")
    
    # Save the cleaned file if duplicates were removed
    duplicates_removed = False
    if duplicate_count > 0:
        tmp_path = file_path + ".tmp"
        df.to_csv(tmp_path)
        os.replace(tmp_path, file_path)
        duplicates_removed = True
        print(f"Saved cleaned file (duplicates removed).")
    
    # Check for gaps
    missing_intervals = find_missing_1s_intervals(df)
    
    if not missing_intervals:
        print("No gaps found. File is complete.")
        if not duplicates_removed:
            print("File is already clean - no changes needed.")
        return
    
    # Report gaps
    total_missing_seconds = sum(int((end - start).total_seconds()) + 1 for start, end in missing_intervals)
    print(f"\nFound {len(missing_intervals)} gap(s) totaling {total_missing_seconds:,} seconds")
    
    # Fill gaps using Binance API
    print(f"\nFilling gaps using Binance API...")
    client = BinanceClient()
    
    try:
        pieces: List[pd.DataFrame] = []
        
        for i, (start, end) in enumerate(missing_intervals, 1):
            gap_seconds = int((end - start).total_seconds()) + 1
            print(f"\n[{i}/{len(missing_intervals)}] Filling gap: {start} -> {end} ({gap_seconds:,} seconds)")
            
            candles = fetch_gap_candles_binance(client, pair, start, end, interval='1s')
            
            if candles:
                fetched_df = candles_to_df(candles)
                # Filter to only missing timestamps to avoid overwriting existing data
                missing_index = pd.date_range(start, end, freq='1s')
                fetched_df = fetched_df.loc[fetched_df.index.intersection(missing_index)]
                
                if not fetched_df.empty:
                    pieces.append(fetched_df)
                    print(f"  ✓ Fetched {len(fetched_df):,} candles")
                else:
                    print(f"  ⚠ Warning: No candles fetched for this range")
            else:
                print(f"  ⚠ Warning: Failed to fetch candles for this range")
            
            # Rate limiting between gaps
            time.sleep(0.2)
        
        # Merge with original data
        if pieces:
            new_data = pd.concat(pieces, axis=0).sort_index()
            # Remove duplicates from new_data (keep last)
            new_data = new_data[~new_data.index.duplicated(keep='last')]
            # Only add candles that are missing
            new_data = new_data.loc[~new_data.index.isin(df.index)]
            
            if not new_data.empty:
                merged = pd.concat([df, new_data], axis=0).sort_index()
                # Remove any duplicates that might have been created (keep last)
                merged = merged[~merged.index.duplicated(keep='last')]
                print(f"\nMerged data: {len(df):,} original + {len(new_data):,} new = {len(merged):,} total")
                
                # Save to temporary file first
                tmp_path = file_path + ".tmp"
                merged.to_csv(tmp_path)
                os.replace(tmp_path, file_path)
                print(f"✓ Saved updated file: {file_path}")
            else:
                print(f"\nNo new data to add (gaps may be outside available data range).")
        else:
            print(f"\nNo data fetched from Binance. File unchanged.")
    
    except Exception as e:
        print(f"\nError while filling gaps: {e}")
        import traceback
        traceback.print_exc()


def main():
    """Main function to check and fix both files."""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    
    files = [
        os.path.join(base_dir, 'historical_1s_BTC_1158d.csv')
    ]
    
    for file_path in files:
        if os.path.exists(file_path):
            check_and_fix_file(file_path, pair='BTCUSDT')
        else:
            print(f"\nFile not found: {file_path}")
    
    print(f"\n{'='*80}")
    print("Done!")
    print(f"{'='*80}")


if __name__ == '__main__':
    main()

