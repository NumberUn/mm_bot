#!/usr/bin/env python3
"""
CSV inventory checker for OHLCV backtesting data.
Scans a directory of 1H CSV files, validates quality, and outputs
eligible coins for multi-coin backtesting.
"""

import argparse
import json
import re
import sys
from pathlib import Path

import pandas as pd


FILENAME_RE = re.compile(r'^(?P<tf>[\dHmDsh]+)_(?P<coin>[A-Z0-9]+)_.*\.csv$')


def extract_coin(path: Path) -> str:
    m = FILENAME_RE.match(path.name)
    if m:
        return m.group('coin')
    return path.stem.split('_')[1]


def check_file(path: Path, min_bars: int, max_gap_pct: float, min_daily_vol: float) -> dict:
    """
    Returns a dict with all stats and verdict for a single CSV file.
    Keys: coin, bars, date_from, date_to, step_min, gap_pct, daily_volume_usd,
          reasons, eligible
    Raises on parse failure (caller catches).
    """
    coin = extract_coin(path)

    df = pd.read_csv(path, index_col=0, parse_dates=True)
    df = df.sort_index()
    df = df[~df.index.duplicated(keep='first')]

    if len(df) == 0:
        return {
            'coin': coin, 'bars': 0, 'date_from': None, 'date_to': None,
            'step_min': None, 'gap_pct': None, 'daily_volume_usd': None,
            'reasons': ['empty_file'], 'eligible': False,
        }

    # --- step detection via median of first 100 diffs ---
    head = df.iloc[:101]
    diffs = head.index.to_series().diff().dropna()
    step_min = diffs.dt.total_seconds().median() / 60.0  # minutes

    # --- gap calculation ---
    start, end = df.index[0], df.index[-1]
    if step_min and step_min > 0:
        expected = (end - start).total_seconds() / 60.0 / step_min + 1
        gap_pct = max(0.0, (expected - len(df)) / expected * 100.0)
    else:
        gap_pct = 0.0

    # --- OHLC invariant (vectorised) ---
    ohlc_invalid = False
    try:
        bad_high = df['high'] < df[['open', 'close']].max(axis=1)
        bad_low  = df['low']  > df[['open', 'close']].min(axis=1)
        bad_vol  = df['volume_coin'] < 0
        bad_rows = (bad_high | bad_low | bad_vol).sum()
        if bad_rows / len(df) > 0.005:
            ohlc_invalid = True
    except KeyError:
        ohlc_invalid = True

    # --- daily volume (median) ---
    if 'volume_usd' in df.columns:
        vol_series = df['volume_usd'].where(df['volume_usd'] > 0)
    else:
        vol_series = (df['close'] * df['volume_coin']).where(
            df['close'] * df['volume_coin'] > 0
        )
    try:
        daily_vol = vol_series.resample('1D').sum().median()
        if pd.isna(daily_vol):
            daily_vol = 0.0
    except Exception:
        daily_vol = 0.0

    # --- eligibility ---
    reasons = []
    if len(df) < min_bars:
        reasons.append('too_few_bars')
    if gap_pct > max_gap_pct:
        reasons.append('too_many_gaps')
    if daily_vol < min_daily_vol:
        reasons.append('low_volume')
    if ohlc_invalid:
        reasons.append('ohlc_invalid')

    return {
        'coin': coin,
        'bars': len(df),
        'date_from': str(start.date()),
        'date_to': str(end.date()),
        'step_min': step_min,
        'gap_pct': gap_pct,
        'daily_volume_usd': daily_vol,
        'csv': str(path),
        'reasons': reasons,
        'eligible': len(reasons) == 0,
    }


def fmt_vol(v: float) -> str:
    if v >= 1_000_000:
        return f'{v/1_000_000:.2f}M'
    if v >= 1_000:
        return f'{v/1_000:.1f}K'
    return f'{v:.0f}'


def main():
    parser = argparse.ArgumentParser(description='CSV OHLCV inventory checker')
    parser.add_argument('--src-dir', required=True, help='Directory with CSV files')
    parser.add_argument('--min-bars', type=int, default=20000,
                        help='Minimum number of bars required. Default 20000 = '
                             '~2.3 years of 1H data. Lowered from 30000 to admit '
                             'more recently-listed coins.')
    parser.add_argument('--max-gap-pct', type=float, default=5.0)
    parser.add_argument('--min-daily-volume-usd', type=float, default=1_000_000)
    parser.add_argument('--out-json', default='eligible_coins.json')
    parser.add_argument('--quiet', action='store_true')
    parser.add_argument('--tf-prefix', default='1H_',
                        help='Filename prefix to filter (e.g. "1H_" considers only '
                             '1H_*.csv and ignores 4H_/1D_ aggregates in the same '
                             'directory). Pass empty string to disable.')
    args = parser.parse_args()

    src = Path(args.src_dir)
    pattern = f'{args.tf_prefix}*.csv' if args.tf_prefix else '*.csv'
    csv_files = sorted(src.glob(pattern))

    eligible = []
    ineligible = []
    failed = []
    rows = []

    for path in csv_files:
        try:
            r = check_file(
                path,
                args.min_bars,
                args.max_gap_pct,
                args.min_daily_volume_usd,
            )
        except Exception as exc:
            coin_fallback = path.stem.split('_')[1] if '_' in path.stem else path.stem
            failed.append(coin_fallback)
            if not args.quiet:
                print(f'  [FAIL] {path.name}: {exc}', file=sys.stderr)
            continue

        rows.append(r)
        if r['eligible']:
            eligible.append({
                'coin': r['coin'],
                'csv': r['csv'],
                'bars': r['bars'],
                'period': [r['date_from'], r['date_to']],
                'daily_volume_usd': round(r['daily_volume_usd'], 2),
            })
        else:
            ineligible.append({
                'coin': r['coin'],
                'reasons': r['reasons'],
                'bars': r['bars'],
            })

    if not args.quiet:
        total = len(rows) + len(failed)
        print(f'\nInventory: {args.src_dir}  (1H expected)')
        print('=' * 88)
        print(f"{'Coin':<10} {'Bars':>7}  {'From':<12} {'To':<12} {'Step':>5}  {'Gap%':>6}  {'AvgVol/d':>12}  OK?")
        for r in rows:
            ok = '✓' if r['eligible'] else '✗ ' + ', '.join(r['reasons'])
            step_str = f"{r['step_min']:.0f}" if r['step_min'] is not None else '?'
            gap_str  = f"{r['gap_pct']:.2f}"  if r['gap_pct']  is not None else '?'
            vol_str  = fmt_vol(r['daily_volume_usd']) if r['daily_volume_usd'] is not None else '?'
            print(
                f"{r['coin']:<10} {r['bars']:>7}  {str(r['date_from']):<12} {str(r['date_to']):<12} "
                f"{step_str:>5}  {gap_str:>6}  {vol_str:>12}  {ok}"
            )
        print('=' * 88)
        print(f"Eligible: {len(eligible)} / {total}   (saved to {args.out_json})")
        if failed:
            print(f"Failed to parse: {len(failed)}   ({', '.join(failed)})")

    out = {
        'src_dir': str(src),
        'criteria': {
            'min_bars': args.min_bars,
            'max_gap_pct': args.max_gap_pct,
            'min_daily_volume_usd': args.min_daily_volume_usd,
        },
        'eligible': eligible,
        'ineligible': ineligible,
        'failed': failed,
    }
    with open(args.out_json, 'w') as f:
        json.dump(out, f, indent=2)


if __name__ == '__main__':
    main()
