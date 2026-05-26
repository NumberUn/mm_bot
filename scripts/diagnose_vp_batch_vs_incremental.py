#!/usr/bin/env python3
"""Compare VP (POC/VAH/VAL) computed from TWO 1m sources at the same target timestamps.

Why
===
After the extremes-window fix, predictions cache diff still shows POC/VAH/VAL
drift on short/medium TFs (vah_medium: 28% strict, max%range 100%; etc).

VP does NOT depend on extremes — it's deterministic math over an OHLCV slice
+ volume_usd. We verified the OHLCV slice and volume_usd are very close
between prod and local (1 close diff $10.50, 1 volume_usd diff $153k out of
38k rows). Question: is this small data drift enough to explain VP mismatch
through bin-boundary / argmax sensitivity?

This script answers it directly: load BOTH 1m CSVs, resample to the target
TF, slice the same window_size at the same target_ts, compute VP on each,
and compare. Plus dump intermediate state — bin_edges, profile top-3 bins,
poc_bin_volume — so we can SEE the divergence mechanism (argmax tipping,
bin boundary shift, etc).

Pure read-only. No module/network changes.

Usage
=====
    python3 scripts/diagnose_vp_batch_vs_incremental.py \\
        --prod-csv   experiment_2_volume_diff/inputs/prod_historical_candles_BTC_1m.csv \\
        --local-csv  historical_1m/1m_BTC_compliance_short.csv \\
        --tf medium \\
        --worst10-csv experiment_pred_cache_diff/run_<ts>/worst10_vah_medium.csv \\
        --num-tests 10
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from core.timeframe_candles import build_timeframe_ohlcv_dataframes_from_short_timeframe  # noqa: E402
from core.enums import indicators_windows  # noqa: E402


def compute_vp(df_window: pd.DataFrame, num_bins: int = 50,
               value_area_pct: float = 0.70) -> dict:
    """Replicates prediction_module VP algorithm exactly (B1-fixed version)."""
    if df_window.empty:
        return {'error': 'empty window'}
    sl = df_window
    price_min = float(sl['low'].min())
    price_max = float(sl['high'].max())
    if price_min >= price_max:
        return {'poc': (price_min + price_max) / 2.0,
                'vah': price_max, 'val': price_min,
                'degenerate': True}
    bin_edges = np.linspace(price_min, price_max, num_bins + 1)
    typical = (sl['high'].values + sl['low'].values + sl['close'].values) / 3.0
    vols = sl['volume_usd'].values.astype(float)
    bin_idx = np.clip(np.digitize(typical, bin_edges) - 1, 0, num_bins - 1)
    profile = np.zeros(num_bins)
    np.add.at(profile, bin_idx, vols)
    total_vol = float(profile.sum())
    if total_vol == 0:
        return {'poc': (price_min + price_max) / 2.0,
                'vah': price_max, 'val': price_min,
                'zero_volume': True}
    poc_bin = int(np.argmax(profile))
    target_vol = total_vol * value_area_pct
    va_vol = profile[poc_bin]
    upper_i, lower_i = poc_bin, poc_bin
    while va_vol < target_vol:
        up_avail = profile[upper_i + 1] if upper_i + 1 < num_bins else 0.0
        lo_avail = profile[lower_i - 1] if lower_i - 1 >= 0 else 0.0
        if up_avail >= lo_avail and upper_i + 1 < num_bins:
            upper_i += 1
            va_vol += profile[upper_i]
        elif lower_i - 1 >= 0:
            lower_i -= 1
            va_vol += profile[lower_i]
        else:
            break
    return {
        'poc': float((bin_edges[poc_bin] + bin_edges[poc_bin + 1]) / 2.0),
        'vah': float(bin_edges[upper_i + 1]),
        'val': float(bin_edges[lower_i]),
        'price_min': price_min, 'price_max': price_max,
        'total_vol': total_vol, 'poc_bin': poc_bin,
        'poc_bin_volume': float(profile[poc_bin]),
        'second_bin': sorted(
            [(i, float(profile[i])) for i in range(num_bins)],
            key=lambda x: -x[1])[1] if num_bins > 1 else None,
        'upper_i': upper_i, 'lower_i': lower_i,
    }


def _load_resample(path: Path, tf_name: str, tf_minutes: int) -> pd.DataFrame:
    print(f"  loading {path}")
    df = pd.read_csv(path)
    df['timestamp'] = pd.to_datetime(df['timestamp'])
    df = df.set_index('timestamp').sort_index()
    df = df[~df.index.duplicated(keep='last')]
    print(f"    1m rows={len(df):,}  range=[{df.index[0]} .. {df.index[-1]}]")
    by_tf = build_timeframe_ohlcv_dataframes_from_short_timeframe(
        short_timeframe_ohlcv=df,
        short_timeframe_minutes=1,
        timeframe_minutes_by_group_name={tf_name: tf_minutes},
        drop_incomplete_aggregations=True,
    )
    tf_df = by_tf[tf_name]
    print(f"    {tf_name} ({tf_minutes}m) rows={len(tf_df):,}  range=[{tf_df.index[0]} .. {tf_df.index[-1]}]")
    return tf_df


def main() -> int:
    ap = argparse.ArgumentParser(description="Diff VP between two 1m sources at target ts.")
    ap.add_argument("--prod-csv",   required=True, help="Prod-collected 1m CSV (scp'd from prod).")
    ap.add_argument("--local-csv",  required=True, help="Local sim 1m source CSV (e.g. master or trimmed).")
    ap.add_argument("--tf",         default="medium", choices=["short", "medium", "long", "global"])
    ap.add_argument("--num-tests",  type=int, default=10)
    ap.add_argument("--target-ts",  help="Specific UTC ISO timestamp.")
    ap.add_argument("--worst10-csv", help="Path to worst10_*.csv — drives ts selection from divergent rows.")
    args = ap.parse_args()

    tf_minutes = {"short": 1, "medium": 15, "long": 60, "global": 240}[args.tf]
    window_size = indicators_windows[args.tf]
    print(f"=== diagnose_vp_batch_vs_incremental: tf={args.tf} ({tf_minutes}m), window={window_size} ===\n")

    prod_tf  = _load_resample(Path(args.prod_csv),  args.tf, tf_minutes)
    local_tf = _load_resample(Path(args.local_csv), args.tf, tf_minutes)

    # Pick test timestamps
    if args.worst10_csv:
        w = pd.read_csv(args.worst10_csv)
        ts_col = 'ts_iso' if 'ts_iso' in w.columns else 'timestamp'
        target_tss = pd.to_datetime(w[ts_col].head(args.num_tests))
        print(f"\n  using {len(target_tss)} ts from worst10 file: {args.worst10_csv}")
    elif args.target_ts:
        target_tss = [pd.Timestamp(args.target_ts)]
    else:
        # Pick num_tests ts from the overlap window that have enough history in both
        overlap_start = max(prod_tf.index[window_size], local_tf.index[window_size])
        overlap_end   = min(prod_tf.index[-1], local_tf.index[-1])
        common = prod_tf.index[(prod_tf.index >= overlap_start) & (prod_tf.index <= overlap_end)]
        common = common.intersection(local_tf.index)
        step = max(1, len(common) // args.num_tests)
        target_tss = list(common[::step][:args.num_tests])
        print(f"\n  using {len(target_tss)} evenly-spaced ts from overlap window")

    mismatch_poc = 0
    mismatch_vah = 0
    mismatch_val = 0
    print(f"\n  {'ts':<20s} {'prod_poc':>10s} {'local_poc':>10s} {'Δpoc':>10s}  "
          f"{'prod_vah':>10s} {'local_vah':>10s} {'Δvah':>10s}  "
          f"{'prod_val':>10s} {'local_val':>10s} {'Δval':>10s}")
    print("  " + "-" * 130)
    rows = []
    for ts in target_tss:
        p_slice = prod_tf[prod_tf.index <= ts]
        l_slice = local_tf[local_tf.index <= ts]
        if len(p_slice) < window_size or len(l_slice) < window_size:
            print(f"  {str(ts):<20s} insufficient history (prod={len(p_slice)}, local={len(l_slice)}, need {window_size})")
            continue
        p_win = p_slice.iloc[-window_size:].copy()
        l_win = l_slice.iloc[-window_size:].copy()
        p = compute_vp(p_win)
        l = compute_vp(l_win)
        if 'error' in p or 'error' in l:
            print(f"  {str(ts):<20s} error: prod={p.get('error')} local={l.get('error')}")
            continue
        d_poc = p['poc'] - l['poc']
        d_vah = p['vah'] - l['vah']
        d_val = p['val'] - l['val']
        if abs(d_poc) > 0.01: mismatch_poc += 1
        if abs(d_vah) > 0.01: mismatch_vah += 1
        if abs(d_val) > 0.01: mismatch_val += 1
        marker = " <<<" if (abs(d_poc) > 0.01 or abs(d_vah) > 0.01 or abs(d_val) > 0.01) else ""
        print(f"  {str(ts):<20s} {p['poc']:>10.2f} {l['poc']:>10.2f} {d_poc:>10.4f}  "
              f"{p['vah']:>10.2f} {l['vah']:>10.2f} {d_vah:>10.4f}  "
              f"{p['val']:>10.2f} {l['val']:>10.2f} {d_val:>10.4f}{marker}")
        # Inspect divergent ts in detail
        if marker:
            rows.append({
                'ts': ts, 'prod_vp': p, 'local_vp': l,
                'd_poc': d_poc, 'd_vah': d_vah, 'd_val': d_val,
                'p_win': p_win, 'l_win': l_win,
            })

    print()
    print(f"  mismatches: poc={mismatch_poc}/{len(target_tss)}  vah={mismatch_vah}/{len(target_tss)}  val={mismatch_val}/{len(target_tss)}")

    # Detailed inspection of top divergent ts
    if rows:
        print(f"\n=== TOP DIVERGENT TS ({min(3, len(rows))} cases) ===")
        for case in rows[:3]:
            ts = case['ts']
            p = case['prod_vp']
            l = case['local_vp']
            print(f"\n--- ts={ts} ---")
            print(f"  prod : price_min={p['price_min']:.2f}  price_max={p['price_max']:.2f}  total_vol={p['total_vol']:,.0f}  poc_bin={p['poc_bin']} (volume={p['poc_bin_volume']:,.0f})")
            print(f"         second_bin: {p['second_bin']}")
            print(f"  local: price_min={l['price_min']:.2f}  price_max={l['price_max']:.2f}  total_vol={l['total_vol']:,.0f}  poc_bin={l['poc_bin']} (volume={l['poc_bin_volume']:,.0f})")
            print(f"         second_bin: {l['second_bin']}")
            # OHLCV diff per bar within window
            p_win = case['p_win']
            l_win = case['l_win']
            join = p_win.index.intersection(l_win.index)
            if len(join) > 0:
                pj = p_win.loc[join]
                lj = l_win.loc[join]
                for col in ['open', 'high', 'low', 'close', 'volume_usd']:
                    diff = (pj[col] - lj[col]).abs()
                    if diff.max() > 0.01:
                        print(f"         {col}: max diff = {diff.max():.4f} at ts={diff.idxmax()}")
            only_p = p_win.index.difference(l_win.index)
            only_l = l_win.index.difference(p_win.index)
            if len(only_p) > 0 or len(only_l) > 0:
                print(f"         only-in-prod bars: {len(only_p)}  only-in-local bars: {len(only_l)}")
                if len(only_p) > 0:
                    print(f"         prod-only sample: {list(only_p)[:3]}")
                if len(only_l) > 0:
                    print(f"         local-only sample: {list(only_l)[:3]}")

    print()
    print("=== VERDICT ===")
    if mismatch_poc + mismatch_vah + mismatch_val == 0:
        print("  prod 1m source == local 1m source for VP — no divergence detected.")
        print("  → POC/VAH/VAL drift in caches must come from somewhere ELSE")
        print("    (e.g. prod live uses incremental path with subtle floating-point")
        print("    drift, or cache write timing produces stale values).")
    else:
        print(f"  {len(rows)} ts show VP divergence between prod and local 1m sources.")
        print("  → Input data divergence confirmed. Inspect TOP DIVERGENT TS above:")
        print("    - if `second_bin` is close to `poc_bin` volume on either side, it's")
        print("      ARGMAX TIE — tiny volume noise tips choice differently.")
        print("    - if `price_min/max` differ → bin_edges shift → bin assignment shifts.")
        print("    - if per-column 'max diff' rows exist → input data really differs at")
        print("      those minute bars. Drill into them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
