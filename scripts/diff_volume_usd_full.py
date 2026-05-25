#!/usr/bin/env python3
"""Full row-level diff of volume_usd between two 1m OHLCV CSVs.

Why
===
Experiment 2 (`experiment2_volume_diff.py`) reported `volume_usd:
identical=38171/38172` (1 row off, max_abs=$153,049) between prod-collected
rolling CSV and the compliance master CSV — but only printed worst-20.

If POC/VAH/VAL on medium TF (window=48 bars = 12 hours of 1m data, then
resampled to 15m) diverge on 72% of compliance ts (215/296 rows), a single
divergent 1m row can only influence ~48 prediction ts (those whose 12h
window includes it). 215 > 48 → either there are more divergent rows we
haven't catalogued, or value-area cascade extends one bar's reach. This
script lists EVERY divergent volume_usd row to settle that.

What
====
- Loads two 1m OHLCV CSVs (typically prod_historical_candles_BTC_1m.csv and
  historical_1m/1m_BTC_150d_okx.csv).
- Inner-joins by timestamp over the overlap window.
- Lists every row where volume_usd disagrees, ranked by absolute diff.
- Writes the full divergent set to CSV for follow-up inspection.

Pure read-only diff; no module changes; no network calls.

Usage
=====
    python3 scripts/diff_volume_usd_full.py \\
        --prod-csv    experiment_2_volume_diff/inputs/prod_historical_candles_BTC_1m.csv \\
        --master-csv  historical_1m/1m_BTC_150d_okx.csv \\
        --start       2026-04-27T10:46:18 \\
        --end         2026-05-23T22:58:36 \\
        --out-dir     experiment_volume_usd_full_diff
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

import numpy as np
import pandas as pd


OHLCV_COLS = ["open", "high", "low", "close", "volume_coin", "volume_usd"]


def _load(path: Path, label: str) -> pd.DataFrame:
    if not path.exists():
        raise FileNotFoundError(f"{label} CSV missing: {path}")
    print(f"  load {label:>7s}: {path}")
    # `usecols` keeps us safe against prod's extra `volume` column.
    df = pd.read_csv(path, usecols=["timestamp"] + OHLCV_COLS)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df = df.set_index("timestamp").sort_index()
    if df.index.duplicated().any():
        n = int(df.index.duplicated().sum())
        df = df[~df.index.duplicated(keep="last")]
        print(f"    deduped {n} rows")
    print(f"    rows={len(df):,}  range=[{df.index[0]} .. {df.index[-1]}]")
    return df


def main() -> int:
    ap = argparse.ArgumentParser(description="Full row-level diff of volume_usd between two 1m OHLCV CSVs.")
    ap.add_argument("--prod-csv",   required=True)
    ap.add_argument("--master-csv", required=True)
    ap.add_argument("--start",      required=True, help="ISO UTC start, e.g. 2026-04-27T10:46:18")
    ap.add_argument("--end",        required=True, help="ISO UTC end")
    ap.add_argument("--out-dir",    default="experiment_volume_usd_full_diff")
    # Tolerance for "identical" — anything within this absolute USD diff is treated
    # as floating-point noise and not reported. Default 0.01 USD is well below the
    # smallest interesting size on any sane price level.
    ap.add_argument("--abs-tol", type=float, default=0.01)
    args = ap.parse_args()

    start_ts = pd.Timestamp(args.start)
    end_ts   = pd.Timestamp(args.end)
    ts_run = dt.datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out_dir) / f"run_{ts_run}"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"=== diff_volume_usd_full ===")
    print(f"=== window: {start_ts} .. {end_ts} ===")
    print(f"=== outputs: {out_dir} ===\n")

    prod   = _load(Path(args.prod_csv),   "prod")
    master = _load(Path(args.master_csv), "master")
    # Trim both to overlap window
    prod   = prod.loc[  (prod.index   >= start_ts) & (prod.index   <= end_ts)]
    master = master.loc[(master.index >= start_ts) & (master.index <= end_ts)]
    print(f"\n  after window trim: prod={len(prod):,}  master={len(master):,}")

    join_idx = prod.index.intersection(master.index)
    only_prod   = len(prod.index.difference(master.index))
    only_master = len(master.index.difference(prod.index))
    print(f"  shared minutes: {len(join_idx):,}   only_prod={only_prod}   only_master={only_master}\n")
    if len(join_idx) == 0:
        print("ERROR: no shared minutes")
        return 2

    p = prod.loc[join_idx, "volume_usd"].astype(float)
    m = master.loc[join_idx, "volume_usd"].astype(float)
    diff = p - m
    abs_diff = diff.abs()

    # Strict / loose match counts
    n = len(join_idx)
    n_strict = int((abs_diff <= 1e-9).sum())
    n_loose  = int((abs_diff <= args.abs_tol).sum())
    n_diff   = n - n_loose
    print(f"  strict_match (<=1e-9):  {n_strict}/{n}  ({n_strict/n*100:.4f}%)")
    print(f"  loose_match (<=${args.abs_tol}): {n_loose}/{n}  ({n_loose/n*100:.4f}%)")
    print(f"  DIVERGENT rows (>${args.abs_tol}): {n_diff}/{n}  ({n_diff/n*100:.4f}%)")
    print(f"  max_abs:  ${abs_diff.max():,.2f}")
    print(f"  median_abs (over divergent only):  ${abs_diff[abs_diff > args.abs_tol].median() if n_diff > 0 else 0:,.2f}")
    print(f"  total |diff| (sum of all absolute diffs): ${abs_diff.sum():,.2f}")

    # Write the divergent set in full, with context columns
    div_mask = abs_diff > args.abs_tol
    div = pd.DataFrame({
        "timestamp":          join_idx[div_mask],
        "prod_volume_usd":    p[div_mask].values,
        "master_volume_usd":  m[div_mask].values,
        "diff_abs":           diff[div_mask].values,
        "diff_pct_of_prod":   (diff[div_mask].values / p[div_mask].replace(0, np.nan).values) * 100,
        "prod_close":         prod.loc[join_idx[div_mask], "close"].values,
        "master_close":       master.loc[join_idx[div_mask], "close"].values,
        "prod_volume_coin":   prod.loc[join_idx[div_mask], "volume_coin"].values,
        "master_volume_coin": master.loc[join_idx[div_mask], "volume_coin"].values,
    }).sort_values("diff_abs", key=abs, ascending=False)
    div_path = out_dir / "divergent_volume_usd_rows.csv"
    div.to_csv(div_path, index=False)
    print(f"\n  divergent rows written: {div_path}  ({len(div)} rows)")

    # Top-20 worst (printed inline for chat)
    print("\n  --- top-20 worst divergent rows ---")
    print(div.head(20).to_string(index=False))

    # Distribution of divergent rows over time (binned by day)
    if n_diff > 0:
        div["day"] = pd.to_datetime(div["timestamp"]).dt.floor("D")
        by_day = div.groupby("day").size().sort_index()
        print("\n  --- divergent rows by day ---")
        for day, count in by_day.items():
            print(f"    {day.date()}: {count}")

    # Final verdict line
    print("\n=== VERDICT ===")
    if n_diff == 0:
        print(f"volume_usd identical within ${args.abs_tol} on all {n} shared minutes.")
        print("→ VP medium 72% mismatch cannot be explained by volume_usd source drift.")
    elif n_diff < 10:
        print(f"only {n_diff} divergent rows out of {n} — likely outliers, not systemic.")
        print("→ One divergent 1m bar affects at most 48 medium TF predict windows.")
        print(f"  If VP-medium shows ~{n_diff * 48} mismatches that's the upper bound.")
    else:
        print(f"{n_diff} divergent rows out of {n} ({n_diff/n*100:.2f}%).")
        print("→ Enough volume drift to plausibly explain VP-medium 72% mismatch via")
        print("  cascade: each divergent 1m bar feeds 48 medium-TF windows.")
        print(f"  Theoretical reach: {n_diff} × 48 = {n_diff*48} window-touches.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
