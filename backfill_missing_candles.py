import sys
import os
import math
import time
import argparse
import configparser
import pandas as pd
from typing import List, Tuple

from clients.okx import OKXClient
from core.enums import Candle, timeframes


def load_csv(path: str) -> pd.DataFrame:
    # Expect CSV saved by our project: index is timestamp, columns open/high/low/close/volume/volume_coin/volume_usd
    df = pd.read_csv(path, index_col=0, parse_dates=True)
    df = df.sort_index()
    # Ensure expected columns exist
    expected = ['open', 'high', 'low', 'close', 'volume', 'volume_coin', 'volume_usd']
    for col in expected:
        if col not in df.columns:
            df[col] = 0.0
    return df


def find_missing_1s_intervals(df: pd.DataFrame) -> List[Tuple[pd.Timestamp, pd.Timestamp]]:
    # Build complete 1s range from first to last
    if df.empty:
        return []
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


def candles_to_df(candles: List[Candle]) -> pd.DataFrame:
    if not candles:
        return pd.DataFrame(columns=['open','high','low','close','volume','volume_coin','volume_usd'])
    data = []
    for c in candles:
        data.append({
            'timestamp': pd.to_datetime(int(c.timestamp), unit='ms'),
            'open': float(c.open),
            'high': float(c.high),
            'low': float(c.low),
            'close': float(c.close),
            'volume': float(c.volume) if hasattr(c, 'volume') else 0.0,
            'volume_coin': float(c.volume_coin) if hasattr(c, 'volume_coin') else 0.0,
            'volume_usd': float(c.volume_usd) if hasattr(c, 'volume_usd') else 0.0,
        })
    df = pd.DataFrame(data).set_index('timestamp').sort_index()
    return df


def fetch_range_seconds(client: OKXClient, symbol: str, start_ts: pd.Timestamp, end_ts: pd.Timestamp) -> List[Candle]:
    # OKXClient.get_candles uses days lookback windows and paging by 300 bars; we'll loop by small day chunks
    # Convert to ms timestamps
    start_ms = int(start_ts.timestamp() * 1000)
    end_ms = int(end_ts.timestamp() * 1000)
    # Use small day span to limit overfetch; 0.02d ~ 28.8 minutes windows; but get_candles fetches backward from now.
    # Instead, use private _candles_request paging with `after` cursor stepping backwards.
    # We'll page from end_ms forward (OKX expects 'after' as cursor > earliest ts in page). We'll pull in multiple calls and filter.
    collected: List[Candle] = []
    candle_type = '1s'
    after = end_ms + 1000  # start just after requested end
    max_iters = 10000
    step_300 = 300 * 1000  # 300 seconds
    while after >= start_ms and max_iters > 0:
        max_iters -= 1
        chunk = client._candles_request([], candle_type, after, symbol)
        if not chunk:
            break
        collected.extend(chunk)
        # Move window earlier by 300 seconds
        after -= step_300
        # Throttle per client rate
        time.sleep(0.05)
        # Early stop if earliest collected candle is before start
        earliest = min(int(c.timestamp) for c in collected)
        if earliest <= start_ms:
            break
    # Filter to requested range inclusive
    filtered = [c for c in collected if start_ms <= int(c.timestamp) <= end_ms]
    # Remove duplicates by timestamp
    uniq = {}
    for c in filtered:
        ts = int(c.timestamp)
        if ts not in uniq:
            uniq[ts] = c
    # Return sorted by timestamp asc
    out = list(uniq.values())
    out.sort(key=lambda c: int(c.timestamp))
    return out


def backfill(csv_path: str, symbol: str, config_path: str) -> None:
    df = load_csv(csv_path)
    missing_intervals = find_missing_1s_intervals(df)
    if not missing_intervals:
        print("No missing candles detected. File is complete.")
        return

    print(f"Found {len(missing_intervals)} missing intervals totaling {sum(int((e-s).total_seconds())+1 for s,e in missing_intervals)} seconds")

    # Load config and init client in lite mode with minimal init
    config = configparser.ConfigParser()
    config.read(config_path, "utf-8")
    settings = config['SETTINGS']
    okx = OKXClient(config['OKX'], settings, lite_mode=True)
    print(f"Initialized OKX client for {symbol}")
    try:
        pieces: List[pd.DataFrame] = []
        for i, (start, end) in enumerate(missing_intervals, 1):
            print(f"[{i}/{len(missing_intervals)}] Fetching {start} -> {end}")
            candles = fetch_range_seconds(okx, symbol, start, end)
            fetched_df = candles_to_df(candles)
            if not fetched_df.empty:
                pieces.append(fetched_df)
            else:
                print(f"  Warning: fetched 0 candles for range {start}..{end}")
        if pieces:
            new_data = pd.concat(pieces, axis=0).sort_index()
            # Keep only timestamps that are missing to avoid overwriting original bars unintentionally
            missing_index = []
            for start, end in missing_intervals:
                missing_index.extend(pd.date_range(start, end, freq='1s'))
            missing_index = pd.DatetimeIndex(missing_index)
            new_data = new_data.loc[new_data.index.intersection(missing_index)]
            # Merge
            merged = pd.concat([df, new_data[~new_data.index.isin(df.index)]], axis=0).sort_index()
            # Optional: forward/backward fill NaNs not expected for 1s
            # Save back to same file
            tmp_path = csv_path + ".tmp"
            merged.to_csv(tmp_path)
            os.replace(tmp_path, csv_path)
            print(f"Updated {csv_path}: {len(merged)-len(df)} candles added. Final rows: {len(merged)}")
        else:
            print("No data fetched; file unchanged.")
    finally:
        try:
            okx.close()
        except Exception:
            pass


def main(argv: List[str]) -> None:
    parser = argparse.ArgumentParser(description='Backfill missing 1s candles in CSV from OKX.')
    parser.add_argument('config', help='Path to config.ini')
    parser.add_argument('csv', help='Path to CSV to backfill (e.g., historical_1s_BTC_114d.csv)')
    parser.add_argument('symbol', help='Symbol, e.g., BTC or ETH')
    args = parser.parse_args(argv)

    backfill(args.csv, args.symbol + "-USDT", args.config)


if __name__ == '__main__':
    main(sys.argv[1:])
