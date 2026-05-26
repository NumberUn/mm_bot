#!/usr/bin/env python3
"""Row-for-row diff of two pred_cache SQLite databases.

Why
===
After the bar-timestamp fix in _compliance_trace_log, both prod live and
local sim now write predictions to SQLite caches with identical schema
(`(ts, i, *prediction_fields)`) and identical key semantic
(`ts = bar open time`). This script does a direct apples-to-apples diff
without the JSONL/round-key complications of compare_predictions_live_vs_local.

What
====
- Loads two pred_cache_*.db files (prod live + local sim).
- Inner-joins by `ts` over the overlap window.
- Per-field strict / loose match + raw stats / normalised drift, same
  format as compare_predictions_live_vs_local.

Reuses _per_field_summary / _worst_n from compare_predictions_live_vs_local
so output format and verdict criteria stay identical.

Usage
=====
    python3 scripts/compare_pred_caches.py \\
        --prod-cache  experiment_pred_cache_diff/inputs/prod_live.db \\
        --local-cache pred_cache_BTC_1-15-60-240.db \\
        --out-dir     experiment_pred_cache_diff
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from core.enums import prediction_fields  # noqa: E402
# Reuse the proven diff/summary helpers from the JSONL comparator
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
from compare_predictions_live_vs_local import (  # noqa: E402
    NUMERIC_FIELDS,
    _per_field_summary,
    _worst_n,
)


def _load_cache(path: Path, label: str) -> pd.DataFrame:
    if not path.exists():
        raise FileNotFoundError(f"{label} cache missing: {path}")
    cols_csv = ", ".join(["ts"] + NUMERIC_FIELDS)
    with sqlite3.connect(str(path)) as conn:
        cur = conn.execute(f"SELECT {cols_csv} FROM predictions ORDER BY ts ASC")
        rows = cur.fetchall()
    if not rows:
        print(f"  {label:>5s} cache: EMPTY ({path})")
        return pd.DataFrame()
    df = pd.DataFrame(rows, columns=["ts_ms"] + NUMERIC_FIELDS).set_index("ts_ms").sort_index()
    for col in NUMERIC_FIELDS:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df[~df.index.duplicated(keep="last")]
    print(f"  {label:>5s} cache: {path}  rows={len(df):,}  "
          f"ts=[{pd.to_datetime(df.index[0], unit='ms')} .. "
          f"{pd.to_datetime(df.index[-1], unit='ms')}]")
    return df


def main() -> int:
    ap = argparse.ArgumentParser(description="Row-for-row diff of two pred_cache SQLite DBs.")
    ap.add_argument("--prod-cache",  required=True, help="Path to prod live pred_cache (scp'd locally).")
    ap.add_argument("--local-cache", required=True, help="Path to local sim pred_cache.")
    ap.add_argument("--out-dir",     default="experiment_pred_cache_diff")
    args = ap.parse_args()

    ts_run = dt.datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out_dir) / f"run_{ts_run}"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"=== compare_pred_caches ===")
    print(f"=== outputs: {out_dir} ===\n")

    prod  = _load_cache(Path(args.prod_cache),  "prod")
    local = _load_cache(Path(args.local_cache), "local")
    if prod.empty or local.empty:
        print("ERROR: empty source")
        return 2

    join_idx = prod.index.intersection(local.index)
    only_prod  = len(prod.index.difference(local.index))
    only_local = len(local.index.difference(prod.index))
    print(f"\n  shared ts: {len(join_idx):,}   only_prod={only_prod:,}   only_local={only_local:,}")
    if len(join_idx) == 0:
        print(f"  prod  ts range: {pd.to_datetime(prod.index[0],  unit='ms')} .. "
              f"{pd.to_datetime(prod.index[-1],  unit='ms')}")
        print(f"  local ts range: {pd.to_datetime(local.index[0], unit='ms')} .. "
              f"{pd.to_datetime(local.index[-1], unit='ms')}")
        return 3

    # Treat `prod` as "live" and `local` as "local" for _per_field_summary semantics
    summary = _per_field_summary(prod, local, join_idx)
    summary_df = pd.DataFrame(summary).sort_values("strict_match_pct", ascending=True)
    summary_path = out_dir / "field_summary.csv"
    summary_df.to_csv(summary_path, index=False)
    print(f"\n  field_summary written: {summary_path}")

    # Detailed worst-10 for the 5 most divergent fields
    worst_fields = summary_df["field"].head(5).tolist()
    for col in worst_fields:
        w = _worst_n(prod, local, join_idx, col, n=10)
        # Rename columns from live_/local_ to prod_/local_ for clarity
        w = w.rename(columns={
            f"live_{col}": f"prod_{col}",
        })
        w.to_csv(out_dir / f"worst10_{col}.csv", index=False)

    # Build verdict (mirrors compare_predictions_live_vs_local format)
    lines = ["=== SUMMARY ===\n"]
    n = len(join_idx)
    lines.append(f"shared timestamps: {n:,}   only_prod={only_prod:,}   only_local={only_local:,}\n")
    bad = [s for s in summary if s['strict_match_pct'] is not None and s['strict_match_pct'] < 1.0]
    perfect = [s for s in summary if s['strict_match_pct'] == 1.0]
    lines.append(f"perfect-match fields (strict 100%): {len(perfect)}/{len(summary)}")
    lines.append(f"diverging fields (strict <100%):     {len(bad)}/{len(summary)}")
    lines.append("")
    lines.append("=== DIVERGING FIELDS — RELATIVE METRICS ===")
    lines.append("")
    if bad:
        header = (f"{'field':<26s}  {'strict%':>7s}  {'loose%':>7s}  "
                  f"{'prod_mean':>14s}  {'prod_range':>14s}  "
                  f"{'mean_abs':>12s}  {'max_abs':>12s}  "
                  f"{'median_rel':>10s}  {'max_rel':>10s}  "
                  f"{'max%range':>10s}")
        lines.append(header)
        lines.append("-" * len(header))
        bad_sorted = sorted(
            bad,
            key=lambda s: (s.get('max_diff_pct_of_range') or 0),
            reverse=True,
        )
        for s in bad_sorted:
            def _fmt(v, spec):
                return "n/a" if v is None else format(v, spec)
            strict_pct = f"{(s['strict_match_pct'] or 0)*100:6.2f}"
            loose_pct  = f"{(s['loose_match_1e-4'] or 0)/n*100:6.2f}" if n else "n/a"
            lines.append(
                f"{s['field']:<26s}  {strict_pct:>7s}  {loose_pct:>7s}  "
                f"{_fmt(s['live_mean'], '14.4g'):>14s}  {_fmt(s['live_range'], '14.4g'):>14s}  "
                f"{_fmt(s['mean_abs_diff'], '12.4g'):>12s}  {_fmt(s['max_abs_diff'], '12.4g'):>12s}  "
                f"{_fmt(s['median_rel_diff'], '10.2e'):>10s}  {_fmt(s['max_rel_diff'], '10.2e'):>10s}  "
                f"{_fmt((s.get('max_diff_pct_of_range') or 0)*100, '9.2f') + '%':>10s}"
            )
    else:
        lines.append("(none — predictions identical between prod cache and local cache)")
    lines.append("")
    lines.append("=== PERFECT-MATCH FIELDS (collapsed) ===")
    lines.append("")
    if perfect:
        lines.append("  " + ", ".join(s['field'] for s in perfect))
    else:
        lines.append("  (none)")
    lines.append("")
    if not bad:
        lines.append("VERDICT: prod cache == local cache. Predictions are identical, "
                     "any sim/live trade divergence is downstream of prediction module.")
    else:
        worst5 = sorted(bad, key=lambda s: (s.get('max_diff_pct_of_range') or 0), reverse=True)[:5]
        lines.append(
            "VERDICT: real drift in "
            + ", ".join(f"{s['field']}({(s.get('max_diff_pct_of_range') or 0)*100:.2f}%/range)"
                        for s in worst5)
        )
    verdict = "\n".join(lines)
    with open(out_dir / "summary.txt", "w") as f:
        f.write(verdict + "\n")
    print()
    print(verdict)
    print(f"\nArtifacts: {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
