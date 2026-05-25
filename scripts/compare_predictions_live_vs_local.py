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


_TS_REPR_RE = None  # lazy-compiled


def _parse_prediction_timestamp(raw) -> int | None:
    """Extract epoch-ms from prediction.timestamp serialised value.

    `_compliance_trace_log._ser_pred` walks PredictionResult attributes and
    if the value isn't (int/float/bool/str/None) and can't be `float(v)`'d,
    it stores `repr(v)[:200]`. pd.Timestamp objects therefore land in JSONL
    as strings of the form `Timestamp('2026-05-24 17:37:00')` (or with
    explicit tz/freq). Some patch paths may have already converted it to an
    ISO string. Accept both shapes.
    """
    if raw is None:
        return None
    s = str(raw)
    # Form 1: "Timestamp('2026-05-24 17:37:00')"
    global _TS_REPR_RE
    if _TS_REPR_RE is None:
        import re as _re
        _TS_REPR_RE = _re.compile(r"Timestamp\(['\"]([^'\"]+)['\"]")
    m = _TS_REPR_RE.search(s)
    if m:
        try:
            return int(pd.Timestamp(m.group(1)).value // 1_000_000)
        except Exception:
            return None
    # Form 2: ISO-ish string
    try:
        return int(pd.Timestamp(s).value // 1_000_000)
    except Exception:
        return None


def _load_live_jsonl(path: Path, join_key: str = "wall_minute") -> pd.DataFrame:
    """Live trace: one JSON object per line, prediction nested under 'prediction'.

    join_key:
      - "wall_minute"        — legacy: round event ts_ms down to the minute.
                               Beware: ts_ms is wall-clock of the trace event
                               (~ X seconds after the bar closed), so rounding
                               down to the minute aligns with the NEXT bar's
                               open ts in pred_cache — off-by-one bar shift.
      - "prediction_timestamp" — read prediction.timestamp from the row;
                               that's the bar OPEN ts (set in
                               prediction_module._predict_single_candle:763
                               from compute_data_df['short'].index[candle_index]).
                               Same semantic as pred_cache's `ts` column.
    """
    rows = []
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        pred = rec.get("prediction") or {}
        if not pred:
            continue
        if join_key == "prediction_timestamp":
            ts_join = _parse_prediction_timestamp(pred.get("timestamp"))
            if ts_join is None:
                continue
        else:  # wall_minute (legacy)
            ts_wall = rec.get("ts_ms")
            if ts_wall is None:
                continue
            ts_join = int(ts_wall) // 60_000 * 60_000
        row = {"ts_ms": ts_join}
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
    print(f"  live trace : {path}  rows={len(df):,}  ts=[{df.index[0]} .. {df.index[-1]}]  join_key={join_key}")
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
    """For each numeric field, compute strict/loose match counts, abs/rel
    diff statistics (mean, median, max), raw-value statistics (mean, std,
    min, max, range), and a normalised divergence ratio
    `max_abs_diff / max(|range|, epsilon)`.

    Why relative+range metrics:
      Some fields (e.g. trend_strength) live on an open scale that can hit
      30-40. Bounding their diff against a hardcoded [-1,1] is misleading.
      max_abs / live_range gives a unitless "how big is this drift compared
      to the field's own natural spread" measurement.

      median_rel uses |diff / max(|a|,|b|,eps)| — robust against zero-
      crossing artefacts where a single near-zero denominator can blow up
      a mean-rel computation.
    """
    out = []
    a = live.loc[join_idx].sort_index()
    b = local.loc[join_idx].sort_index()
    n = len(join_idx)
    EPS = 1e-12
    for col in NUMERIC_FIELDS:
        av = a[col].values
        bv = b[col].values
        diff = av - bv
        # Treat NaN==NaN as a match (both unobserved is "agree")
        both_nan = np.isnan(av) & np.isnan(bv)
        eq_strict = int((both_nan | np.isclose(av, bv, rtol=1e-9, atol=1e-9, equal_nan=False)).sum())
        eq_loose  = int((both_nan | np.isclose(av, bv, rtol=1e-4, atol=1e-4, equal_nan=False)).sum())
        # Rows where both are finite — basis for diff statistics
        finite = np.isfinite(av) & np.isfinite(bv)
        diff_f = diff[finite]
        adf = np.abs(diff_f)
        # Symmetric scale for relative diff: max(|a|, |b|, eps) per row
        scale = np.maximum.reduce([np.abs(av[finite]), np.abs(bv[finite]),
                                    np.full_like(av[finite], EPS)])
        rdf = adf / scale if len(adf) else np.array([])
        # Raw value statistics (from live side — by convention the "ground truth")
        av_f = av[finite]
        bv_f = bv[finite]
        live_mean = float(np.nanmean(av_f)) if len(av_f) else None
        live_std  = float(np.nanstd(av_f))  if len(av_f) else None
        live_min  = float(np.nanmin(av_f))  if len(av_f) else None
        live_max  = float(np.nanmax(av_f))  if len(av_f) else None
        live_range = (live_max - live_min) if (live_max is not None and live_min is not None) else None
        local_mean = float(np.nanmean(bv_f)) if len(bv_f) else None
        # Normalised drift — max_abs as percentage of natural range
        if live_range and live_range > EPS and len(adf) > 0:
            max_diff_pct_of_range = float(np.nanmax(adf) / live_range)
        else:
            max_diff_pct_of_range = None
        out.append({
            "field": col,
            "strict_match": eq_strict,
            "strict_match_pct": eq_strict / n if n else None,
            "loose_match_1e-4": eq_loose,
            # Absolute diff stats
            "max_abs_diff":    float(np.nanmax(adf)) if len(adf) else None,
            "mean_abs_diff":   float(np.nanmean(adf)) if len(adf) else None,
            "median_abs_diff": float(np.nanmedian(adf)) if len(adf) else None,
            # Relative diff stats (symmetric-scale)
            "max_rel_diff":    float(np.nanmax(rdf)) if len(rdf) else None,
            "mean_rel_diff":   float(np.nanmean(rdf)) if len(rdf) else None,
            "median_rel_diff": float(np.nanmedian(rdf)) if len(rdf) else None,
            # Raw value context (live side)
            "live_mean":  live_mean,
            "live_std":   live_std,
            "live_min":   live_min,
            "live_max":   live_max,
            "live_range": live_range,
            "local_mean": local_mean,
            # Normalised drift — most useful single number for "is this big?"
            "max_diff_pct_of_range": max_diff_pct_of_range,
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
    ap.add_argument("--join-key",   default="prediction_timestamp",
                    choices=["wall_minute", "prediction_timestamp"],
                    help=("How to align live JSONL rows with pred_cache rows. "
                          "'prediction_timestamp' (default) joins on bar OPEN ts, "
                          "which is the semantically correct apples-to-apples "
                          "comparison. 'wall_minute' is the legacy ts_ms-rounded-"
                          "to-minute key — it superficially aligns but compares "
                          "predictions one bar apart due to live trace ts being "
                          "wall-clock event time, not bar ts."))
    args = ap.parse_args()

    ts_run = dt.datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out_dir) / f"run_{ts_run}"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"=== compare_predictions_live_vs_local ===")
    print(f"=== outputs: {out_dir} ===\n")

    live  = _load_live_jsonl(Path(args.live_trace), join_key=args.join_key)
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
    # Compact one-line header (only fields with detectable drift)
    bad = [s for s in summary if s['strict_match_pct'] is not None and s['strict_match_pct'] < 1.0]
    perfect = [s for s in summary if s['strict_match_pct'] == 1.0]
    lines.append(f"perfect-match fields (strict 100%): {len(perfect)}/{len(summary)}")
    lines.append(f"diverging fields (strict <100%):     {len(bad)}/{len(summary)}")
    lines.append("")
    lines.append("=== DIVERGING FIELDS — RELATIVE METRICS ===")
    lines.append("")
    if bad:
        # Header
        header = (f"{'field':<26s}  {'strict%':>7s}  {'loose%':>7s}  "
                  f"{'live_mean':>14s}  {'live_range':>14s}  "
                  f"{'mean_abs':>12s}  {'max_abs':>12s}  "
                  f"{'median_rel':>10s}  {'max_rel':>10s}  "
                  f"{'max%range':>10s}")
        lines.append(header)
        lines.append("-" * len(header))
        # Sort by max_diff_pct_of_range desc (biggest normalised drift first)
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
        lines.append("(none — predictions identical, divergence is downstream of prediction module)")
    lines.append("")
    lines.append("=== PERFECT-MATCH FIELDS (collapsed) ===")
    lines.append("")
    if perfect:
        lines.append("  " + ", ".join(s['field'] for s in perfect))
    else:
        lines.append("  (none)")
    lines.append("")
    # Diagnostic summary line
    if not bad:
        lines.append("VERDICT: all fields strict-match — divergence is downstream of prediction module.")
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
