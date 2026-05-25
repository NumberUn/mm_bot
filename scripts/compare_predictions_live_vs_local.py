#!/usr/bin/env python3
"""Compare prediction values: live trace JSONL vs local pred_cache SQLite.

Why
===
Compliance run 20260524_223316 showed 0% match for local↔live and local↔
shadow on deal level. POC/cascade fill/race fixes did not close the gap.
Before chasing trade-side mechanisms further, we need to confirm whether
the PREDICTIONS themselves agree between prod-live and the local sim run
on the same compliance window. If they don't — divergence root is upstream
of trade decisions and any fill-model investigation is premature.

What
====
- LIVE source : compliance_trace_live_<...>.jsonl written by main.py
  `_compliance_trace_log` (one line per order-web cycle, contains the full
  serialised PredictionResult under "prediction" key).
- LOCAL source: pred_cache_<COIN>_<tf_label>{suffix}.db built by the local
  sim during compliance step 03. Schema is `(ts, i, *prediction_fields)`
  — same column set the live JSONL serialises.

For every ts_ms that appears in BOTH sources, diff each numeric prediction
field. Report per-field strict / loose match counts and worst-N rows.

Hard rules
==========
- No code changes to trade_simulator / prediction_module / main / clients.
- Pure read-only diff over existing artifacts.

Usage
=====
    python scripts/compare_predictions_live_vs_local.py \
        --live-trace experiment_pred_diff/live_trace.jsonl \
        --pred-cache pred_cache_BTC_1-15-60-240.db \
        --out-dir    experiment_pred_diff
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

# Numeric fields we will diff. timestamp is text and `i` (candle_index) is
# computed independently per source — skip both.
SKIP_FIELDS = {"timestamp"}
NUMERIC_FIELDS = [f for f in prediction_fields if f not in SKIP_FIELDS]


def _load_live_jsonl(path: Path) -> pd.DataFrame:
    """Live trace: one JSON object per line, prediction nested under 'prediction'."""
    rows = []
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        pred = rec.get("prediction") or {}
        if not pred:
            continue
        ts = rec.get("ts_ms")
        if ts is None:
            continue
        # pred_cache stores ts at minute boundaries; round live ts to match
        row = {"ts_ms": int(ts) // 60_000 * 60_000}
        for f in NUMERIC_FIELDS:
            v = pred.get(f)
            if v is None:
                row[f] = np.nan
            else:
                try:
                    row[f] = float(v)
                except (TypeError, ValueError):
                    row[f] = np.nan
        rows.append(row)
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows).set_index("ts_ms").sort_index()
    # dedupe by ts_ms (live writes multiple events per cycle — fill + rebuild)
    df = df[~df.index.duplicated(keep="last")]
    print(f"  live trace : {path}  rows={len(df):,}  ts=[{df.index[0]} .. {df.index[-1]}]")
    return df


def _load_pred_cache(path: Path) -> pd.DataFrame:
    """Local pred_cache: one row per prediction tick, schema (ts, i, *prediction_fields)."""
    cols_csv = ", ".join(["ts"] + NUMERIC_FIELDS)
    with sqlite3.connect(path) as conn:
        cur = conn.execute(f"SELECT {cols_csv} FROM predictions ORDER BY ts ASC")
        rows = cur.fetchall()
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows, columns=["ts_ms"] + NUMERIC_FIELDS).set_index("ts_ms").sort_index()
    for col in NUMERIC_FIELDS:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df[~df.index.duplicated(keep="last")]
    print(f"  pred_cache : {path}  rows={len(df):,}  ts=[{df.index[0]} .. {df.index[-1]}]")
    return df


def _per_field_summary(live: pd.DataFrame, local: pd.DataFrame, join_idx: pd.Index) -> list[dict]:
    """For each numeric field, count strict/loose matches + record worst diff."""
    out = []
    a = live.loc[join_idx].sort_index()
    b = local.loc[join_idx].sort_index()
    n = len(join_idx)
    for col in NUMERIC_FIELDS:
        av = a[col].values
        bv = b[col].values
        diff = av - bv
        # Treat NaN==NaN as a match (both unobserved is "agree")
        both_nan = np.isnan(av) & np.isnan(bv)
        eq_strict = int((both_nan | np.isclose(av, bv, rtol=1e-9, atol=1e-9, equal_nan=False)).sum())
        eq_loose  = int((both_nan | np.isclose(av, bv, rtol=1e-4, atol=1e-4, equal_nan=False)).sum())
        # Max abs/rel diff over rows where both are finite
        finite = np.isfinite(av) & np.isfinite(bv)
        if finite.sum() == 0:
            max_abs = None
            max_rel = None
        else:
            adf = np.abs(diff[finite])
            denom = np.where(np.abs(av[finite]) > 1e-12, av[finite], np.nan)
            rdf = np.abs(diff[finite] / denom)
            max_abs = float(np.nanmax(adf)) if len(adf) else None
            max_rel = float(np.nanmax(rdf)) if len(rdf) else None
        out.append({
            "field": col,
            "strict_match": eq_strict,
            "strict_match_pct": eq_strict / n if n else None,
            "loose_match_1e-4": eq_loose,
            "max_abs_diff": max_abs,
            "max_rel_diff": max_rel,
        })
    return out


def _worst_n(live: pd.DataFrame, local: pd.DataFrame, join_idx: pd.Index, col: str, n: int = 10) -> pd.DataFrame:
    a = live.loc[join_idx, col]
    b = local.loc[join_idx, col]
    diff = (a - b).abs()
    worst_idx = diff.sort_values(ascending=False).head(n).index
    return pd.DataFrame({
        "ts_ms": worst_idx,
        "ts_iso": pd.to_datetime(worst_idx, unit="ms"),
        f"live_{col}": a.loc[worst_idx].values,
        f"local_{col}": b.loc[worst_idx].values,
        "diff_abs": (a.loc[worst_idx] - b.loc[worst_idx]).values,
    })


def main() -> int:
    ap = argparse.ArgumentParser(description="Compare LIVE prediction trace vs LOCAL pred_cache (row-for-row by ts).")
    ap.add_argument("--live-trace", required=True, help="Path to compliance_trace_live_*.jsonl (scp'd from prod).")
    ap.add_argument("--pred-cache", required=True, help="Path to pred_cache_*.db built by the local compliance sim.")
    ap.add_argument("--out-dir",    default="experiment_pred_diff")
    args = ap.parse_args()

    ts_run = dt.datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out_dir) / f"run_{ts_run}"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"=== compare_predictions_live_vs_local ===")
    print(f"=== outputs: {out_dir} ===\n")

    live  = _load_live_jsonl(Path(args.live_trace))
    local = _load_pred_cache(Path(args.pred_cache))
    if live.empty or local.empty:
        print("ERROR: empty source")
        return 2

    join_idx = live.index.intersection(local.index)
    only_live  = len(live.index.difference(local.index))
    only_local = len(local.index.difference(live.index))
    print(f"\n  shared ts: {len(join_idx):,}   only_in_live={only_live:,}   only_in_local={only_local:,}")
    if len(join_idx) == 0:
        # Show ts ranges to help debug alignment
        print(f"  live ts range : {live.index[0]} .. {live.index[-1]}")
        print(f"  local ts range: {local.index[0]} .. {local.index[-1]}")
        return 3

    summary = _per_field_summary(live, local, join_idx)
    summary_df = pd.DataFrame(summary).sort_values("strict_match_pct", ascending=True)
    summary_path = out_dir / "field_summary.csv"
    summary_df.to_csv(summary_path, index=False)
    print(f"\n  field_summary written: {summary_path}")

    # Detailed worst-10 for the 5 most divergent fields
    worst_fields = summary_df["field"].head(5).tolist()
    for col in worst_fields:
        w = _worst_n(live, local, join_idx, col, n=10)
        w.to_csv(out_dir / f"worst10_{col}.csv", index=False)

    # Build verdict
    lines = ["=== SUMMARY ===\n"]
    n = len(join_idx)
    lines.append(f"shared timestamps: {n:,}   only_in_live={only_live:,}   only_in_local={only_local:,}\n")
    lines.append(f"{'field':<28s}  {'strict (1e-9)':>15s}  {'loose (1e-4)':>15s}  {'max_abs':>12s}  {'max_rel':>12s}")
    lines.append("-" * 95)
    for s in summary:
        strict_pct = f"{(s['strict_match_pct'] or 0)*100:6.2f}%"
        loose_n    = f"{s['loose_match_1e-4']}/{n}"
        ma = "n/a" if s['max_abs_diff'] is None else f"{s['max_abs_diff']:.4g}"
        mr = "n/a" if s['max_rel_diff'] is None else f"{s['max_rel_diff']:.2e}"
        lines.append(f"{s['field']:<28s}  {strict_pct} {s['strict_match']}/{n}  {loose_n:>15s}  {ma:>12s}  {mr:>12s}")
    lines.append("")
    # Diagnostic guidance
    perfect = [s for s in summary if s['strict_match_pct'] == 1.0]
    bad = [s for s in summary if s['strict_match_pct'] is not None and s['strict_match_pct'] < 0.99]
    lines.append(f"perfect-match fields (strict 100%): {len(perfect)}/{len(summary)}")
    if bad:
        lines.append(f"diverging fields (strict <99%): {len(bad)} → " + ", ".join(s['field'] for s in bad[:10]))
    else:
        lines.append("all fields match strictly at 100% — predictions IDENTICAL → divergence is downstream of prediction module")
    verdict = "\n".join(lines)
    with open(out_dir / "summary.txt", "w") as f:
        f.write(verdict + "\n")
    print()
    print(verdict)
    print(f"\nArtifacts: {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
