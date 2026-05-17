#!/usr/bin/env python3
"""
Verify that 1-second and 1-minute BTC OHLCV files come from the same source.

Aggregates 60 consecutive 1s candles into a synthetic 1m candle and compares
against the actual 1m candle at that minute boundary. Sampling is sparse
(every 10th minute by default) and limited to a recent window (last 30 days
of 1s data by default), to keep the check fast.

Match criteria (all must hold):
  - max abs diff in close price < 0.01% of price  (~$5 on BTC at $50k)
  - max abs diff in high price < 0.01%
  - max abs diff in low price  < 0.01%
  - volume ratio (aggregated 1s / 1m) within [0.95, 1.05]

Usage:
    python scripts/verify_1s_vs_1m.py \
        --file-1s historical_1s/1s_BTC_2y_binance.csv \
        --file-1m historical_1m/1m_BTC_3y_binance.csv

    # Compare against OKX 1m instead:
    python scripts/verify_1s_vs_1m.py \
        --file-1s historical_1s/1s_BTC_2y_binance.csv \
        --file-1m historical_1m/1m_BTC_4y.csv

Exit code 0 if match, 1 if mismatch.
"""
from __future__ import annotations
import argparse
import sys
from pathlib import Path
import pandas as pd


def load_minute_range(path: Path, start_ts: pd.Timestamp, end_ts: pd.Timestamp,
                      tag: str) -> pd.DataFrame:
    """Stream-read CSV, keep rows in [start_ts, end_ts]."""
    print(f"[{tag}] reading {path.name}...", flush=True)
    df = pd.read_csv(path, parse_dates=['timestamp'])
    df = df.set_index('timestamp')
    if df.index.tz is not None:
        df.index = df.index.tz_localize(None)
    # Sanity: report range
    print(f"[{tag}]   range: {df.index.min()} → {df.index.max()}  rows: {len(df):,}")
    return df.loc[start_ts:end_ts]


def main():
    ap = argparse.ArgumentParser(description="Compare 1s aggregated vs 1m candles")
    ap.add_argument("--file-1s", required=True, help="path to 1-second OHLCV csv")
    ap.add_argument("--file-1m", required=True, help="path to 1-minute OHLCV csv")
    ap.add_argument("--window-days", type=int, default=30,
                    help="how many recent days of 1s data to compare (default 30)")
    ap.add_argument("--sample-stride", type=int, default=10,
                    help="check every Nth minute (default 10)")
    ap.add_argument("--max-rel-diff", type=float, default=0.0001,
                    help="max allowed |rel diff| in OHLC (default 0.0001 = 0.01%%)")
    ap.add_argument("--vol-tolerance", type=float, default=0.05,
                    help="volume ratio tolerance around 1.0 (default 0.05 = ±5%%)")
    args = ap.parse_args()

    path_1s = Path(args.file_1s).resolve()
    path_1m = Path(args.file_1m).resolve()
    if not path_1s.exists():
        sys.exit(f"ERROR: 1s file not found: {path_1s}")
    if not path_1m.exists():
        sys.exit(f"ERROR: 1m file not found: {path_1m}")

    # Find end of 1s data by reading last row only
    last_row = pd.read_csv(path_1s, parse_dates=['timestamp']).tail(1)
    last_ts_1s = pd.to_datetime(last_row['timestamp'].iloc[0])
    if last_ts_1s.tz is not None:
        last_ts_1s = last_ts_1s.tz_localize(None)
    print(f"1s file last timestamp: {last_ts_1s}")

    # Compare window: last N days of 1s data
    start_ts = last_ts_1s - pd.Timedelta(days=args.window_days)
    end_ts = last_ts_1s
    print(f"Comparison window: {start_ts} → {end_ts}  ({args.window_days} days)")
    print(f"Sample stride: every {args.sample_stride} minute(s)")
    print()

    df_1s = load_minute_range(path_1s, start_ts, end_ts, "1s")
    df_1m = load_minute_range(path_1m, start_ts, end_ts, "1m")
    print()

    if len(df_1s) == 0 or len(df_1m) == 0:
        sys.exit(f"ERROR: no overlap data in window. 1s rows={len(df_1s)}, 1m rows={len(df_1m)}")

    # Build comparison: for every Nth minute timestamp in 1m, aggregate the
    # 60 1s candles in [minute, minute+60s) and compare to the 1m row.
    minute_timestamps = df_1m.index[::args.sample_stride]
    print(f"Comparing {len(minute_timestamps)} sampled minutes...")
    print()

    rows = []
    n_skipped = 0
    for mts in minute_timestamps:
        slot_start = mts
        slot_end = mts + pd.Timedelta(seconds=60)
        # 1s candles fully inside [mts, mts+60s)
        sub = df_1s.loc[slot_start:slot_end - pd.Timedelta(seconds=1)]
        if len(sub) == 0:
            n_skipped += 1
            continue

        agg_open = sub['open'].iloc[0]
        agg_close = sub['close'].iloc[-1]
        agg_high = sub['high'].max()
        agg_low  = sub['low'].min()
        # Volume column name detection
        vol_col = None
        for c in ('volume_coin', 'volume', 'vol', 'volume_base'):
            if c in sub.columns:
                vol_col = c
                break
        agg_vol = sub[vol_col].sum() if vol_col else None

        m_row = df_1m.loc[mts]
        m_open = m_row['open']
        m_high = m_row['high']
        m_low  = m_row['low']
        m_close = m_row['close']
        m_vol = m_row[vol_col] if vol_col and vol_col in m_row.index else None

        def rel(a, b):
            return (a - b) / b if b != 0 else 0.0

        rows.append({
            'ts': mts,
            'n_1s': len(sub),
            'open_diff': rel(agg_open, m_open),
            'high_diff': rel(agg_high, m_high),
            'low_diff':  rel(agg_low,  m_low),
            'close_diff': rel(agg_close, m_close),
            'vol_ratio': (agg_vol / m_vol) if (m_vol and agg_vol is not None and m_vol > 0) else None,
            '1s_close': agg_close, '1m_close': m_close,
            '1s_high':  agg_high,  '1m_high':  m_high,
            '1s_low':   agg_low,   '1m_low':   m_low,
            '1s_vol':   agg_vol,   '1m_vol':   m_vol,
        })

    if not rows:
        sys.exit(f"ERROR: no sampled minutes had matching 1s data. n_skipped={n_skipped}")

    res = pd.DataFrame(rows)
    print(f"Sampled: {len(res)} matched, {n_skipped} skipped (no 1s data)")
    print()

    # Summary stats
    print("=== Relative diff stats (1s_agg vs 1m) ===")
    for col in ('open_diff', 'high_diff', 'low_diff', 'close_diff'):
        v = res[col].abs()
        print(f"  {col:<12}  mean={v.mean():.6f}  max={v.max():.6f}  "
              f"p95={v.quantile(0.95):.6f}")
    if res['vol_ratio'].notna().any():
        v = res['vol_ratio'].dropna()
        print(f"  vol_ratio    mean={v.mean():.3f}  min={v.min():.3f}  "
              f"max={v.max():.3f}  p5={v.quantile(0.05):.3f}  p95={v.quantile(0.95):.3f}")
    print()

    # Worst offenders
    res['max_abs_ohlc_diff'] = res[['open_diff','high_diff','low_diff','close_diff']].abs().max(axis=1)
    worst = res.nlargest(5, 'max_abs_ohlc_diff')
    if not worst.empty and worst['max_abs_ohlc_diff'].max() > 1e-6:
        print("=== Worst OHLC offenders (top 5) ===")
        for _, row in worst.iterrows():
            print(f"  {row['ts']}: "
                  f"o={row['open_diff']:+.6f}  h={row['high_diff']:+.6f}  "
                  f"l={row['low_diff']:+.6f}  c={row['close_diff']:+.6f}  "
                  f"(1s_close={row['1s_close']:.2f}, 1m_close={row['1m_close']:.2f})")
        print()

    # Verdict
    max_ohlc_diff = res['max_abs_ohlc_diff'].max()
    vol_ratios = res['vol_ratio'].dropna()
    vol_ok = True
    if not vol_ratios.empty:
        vol_min, vol_max = vol_ratios.min(), vol_ratios.max()
        vol_ok = abs(vol_min - 1) <= args.vol_tolerance and abs(vol_max - 1) <= args.vol_tolerance

    ohlc_ok = max_ohlc_diff <= args.max_rel_diff

    print("=" * 60)
    if ohlc_ok and vol_ok:
        print("VERDICT: MATCH ✓")
        print(f"  Max OHLC rel diff {max_ohlc_diff:.6f} ≤ threshold {args.max_rel_diff}")
        if not vol_ratios.empty:
            print(f"  Volume ratio within ±{args.vol_tolerance*100:.0f}%")
        print(f"  Files appear to come from the same source — safe to use 1s")
        print(f"  data for backtesting strategies tuned on this 1m dataset.")
        sys.exit(0)
    else:
        print("VERDICT: MISMATCH ✗")
        if not ohlc_ok:
            print(f"  Max OHLC rel diff {max_ohlc_diff:.6f} > threshold {args.max_rel_diff}")
        if not vol_ok:
            print(f"  Volume ratio out of band [{1-args.vol_tolerance:.2f}, "
                  f"{1+args.vol_tolerance:.2f}]: actual [{vol_min:.3f}, {vol_max:.3f}]")
        print(f"  Files likely come from DIFFERENT sources. Re-fetch one to align,")
        print(f"  or use only the 1s file for both fine and coarse simulations.")
        sys.exit(1)


if __name__ == "__main__":
    main()
