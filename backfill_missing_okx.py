#!/usr/bin/env python3
import argparse
import pandas as pd
import numpy as np
import requests
from pathlib import Path
import time
import configparser

BASE_URL = 'https://www.okx.com'


def get_instrument_id(symbol: str) -> str:
    way = '/api/v5/public/instruments?instType=SWAP'
    resp = requests.get(BASE_URL + way, headers={'Content-Type': 'application/json'}).json()
    for inst in resp.get('data', []):
        if inst.get('ctValCcy') == symbol and inst.get('settleCcy') == 'USDT':
            return inst['instId']
    raise RuntimeError(f"Instrument not found for symbol={symbol}")


def bar_from_timeframe(timeframe: int) -> str:
    if timeframe >= 60:
        return f"{int(timeframe/60)}H"
    if timeframe == 0:
        return '1s'
    return f"{timeframe}m"


def fetch_history_candles(inst_id: str, bar: str, end_ms: int, start_ms: int) -> list:
    """Fetch candles backwards from end_ms to start_ms using OKX history-candles API.
    Returns list of raw candle arrays as returned by OKX (newest-first per page).
    """
    way = '/api/v5/market/history-candles'
    all_data = []
    after = end_ms
    pause = 0.12  # be polite
    while after >= start_ms:
        params = {
            'instId': inst_id,
            'bar': bar,
            'after': after,
            'limit': 300
        }
        data = requests.get(BASE_URL + way, headers={'Content-Type': 'application/json'}, params=params).json()
        page = data.get('data') or []
        if not page:
            time.sleep(pause)
            continue
        all_data.extend(page)
        # Move window back by one page width: use the last candle ts in page
        try:
            oldest_ts = int(page[-1][0])
        except Exception:
            break
        if oldest_ts == after:
            # Prevent infinite loop on edge
            after -= 1
        else:
            after = oldest_ts
        time.sleep(pause)
        # Stop if we've gone before start
        if after < start_ms:
            break
    return all_data


def detect_missing_ranges(idx: pd.DatetimeIndex, freq: str) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    full = pd.date_range(start=idx[0], end=idx[-1], freq=freq)
    missing = full.difference(idx)
    ranges = []
    if len(missing) == 0:
        return ranges
    start = missing[0]
    prev = missing[0]
    for ts in missing[1:]:
        if ts - prev == pd.tseries.frequencies.to_offset(freq):
            prev = ts
            continue
        ranges.append((start, prev))
        start = prev = ts
    ranges.append((start, prev))
    return ranges


def build_df_from_okx(raw: list) -> pd.DataFrame:
    if not raw:
        return pd.DataFrame(columns=['open','high','low','close','volume','volume_coin','volume_usd'])
    # OKX candles are [ts, o, h, l, c, vol, vol_ccy, vol_usd, confirm]
    rows = []
    for c in raw:
        try:
            rows.append({
                'timestamp': pd.to_datetime(int(c[0]), unit='ms'),
                'open': float(c[1]),
                'high': float(c[2]),
                'low': float(c[3]),
                'close': float(c[4]),
                'volume': float(c[5]),
                'volume_coin': float(c[6]) if len(c) > 6 and c[6] is not None else 0.0,
                'volume_usd': float(c[7]) if len(c) > 7 and c[7] is not None else 0.0,
            })
        except Exception:
            continue
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df.drop_duplicates(subset=['timestamp']).set_index('timestamp').sort_index()
    return df


def main():
    ap = argparse.ArgumentParser(description='Backfill missing candles from OKX into a CSV')
    ap.add_argument('config', help='Path to config.ini for OKX settings (reads SETTINGS.COIN)')
    ap.add_argument('input_csv', help='Input CSV with datetime index and OHLCV columns')
    ap.add_argument('--timeframe', type=int, default=0, help='TIMEFRAME: 0=1s, 1=1m, 3=3m, etc.')
    ap.add_argument('--output', help='Output CSV path; default overwrites input (backup .bak)')
    ap.add_argument('--max-ranges', type=int, default=1000, help='Safety limit for missing ranges processing')
    args = ap.parse_args()

    cfg = configparser.ConfigParser()
    cfg.read(args.config, 'utf-8')
    symbol = cfg['SETTINGS'].get('COIN', 'BTC')

    path = Path(args.input_csv)
    if not path.exists():
        raise SystemExit(f"File not found: {path}")
    df = pd.read_csv(path, index_col=0, parse_dates=True)
    df = df.sort_index()

    # Determine frequency string
    if args.timeframe == 0:
        freq = 'S'
    else:
        freq = bar_from_timeframe(args.timeframe)
        # Convert e.g. '3m'/'1H' to pandas offset
        if freq.endswith('m'):
            freq = f"{int(freq[:-1])}T"
        elif freq.endswith('H'):
            freq = f"{int(freq[:-1])}H"

    ranges = detect_missing_ranges(df.index, freq)
    print(f"Missing ranges: {len(ranges)}")
    if not ranges:
        print("No missing candles detected.")
        return
    if len(ranges) > args.max_ranges:
        print(f"Too many ranges ({len(ranges)}). Consider cleaning data or increasing --max-ranges")
        return

    inst_id = get_instrument_id(symbol)
    bar = bar_from_timeframe(args.timeframe)

    backfilled_total = 0
    for start_ts, end_ts in ranges:
        start_ms = int(pd.Timestamp(start_ts).value // 1_000_000)
        end_ms = int(pd.Timestamp(end_ts).value // 1_000_000)
        raw = fetch_history_candles(inst_id, bar, end_ms=end_ms, start_ms=start_ms)
        fetched_df = build_df_from_okx(raw)
        if fetched_df.empty:
            continue
        # Clip to exact range and reindex to ensure continuity
        fetched_df = fetched_df.loc[(fetched_df.index >= start_ts) & (fetched_df.index <= end_ts)]
        full_idx = pd.date_range(start=start_ts, end=end_ts, freq=freq)
        fetched_df = fetched_df.reindex(full_idx)
        # If any remaining NaNs, leave them as-is (will not overwrite originals below)
        # Merge into main df only for timestamps that are missing in original
        missing_mask = ~df.index.isin(full_idx)
        # For the range, set rows where original was missing
        to_write_idx = [ts for ts in full_idx if ts not in df.index]
        if to_write_idx:
            df = pd.concat([df, fetched_df.loc[to_write_idx]], axis=0)
            df = df.sort_index()
            backfilled_total += len(to_write_idx)

    print(f"Backfilled candles inserted: {backfilled_total}")
    if backfilled_total == 0:
        print("No new candles were inserted. OKX may not have returned data for gaps.")

    out = Path(args.output) if args.output else path
    if args.output is None:
        bak = path.with_suffix(path.suffix + '.bak')
        if not bak.exists():
            bak.write_bytes(path.read_bytes())
        print(f"Backup saved to: {bak}")
    df.to_csv(out)
    print(f"Saved backfilled CSV to: {out}")


if __name__ == '__main__':
    main()


