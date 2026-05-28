#!/usr/bin/env python3
"""
Step 02b: align compliance window to the actual prod-bot grid trace.

The prod bot, when run with COMPLIANCE_GRID_TRACE_DIR=<path>, emits a
JSONL record into <path>/grid_trace_live.jsonl on every successful
create_order_web rebuild. The FIRST record's ts_ms is the precise (to
1s) moment the bot placed its first order grid; the LAST record's ts_ms
is the moment of the last rebuild before stop.

This step uses those two timestamps to:
  1. Tighten the compliance window: update TEST_START_UTC / TEST_STOP_UTC
     in compliance_init.ini so downstream tooling works over the *actual*
     live trading window, not the user-specified superset.
  2. Trim the 1s candle CSV (SEC_CANDLES_CSV) to exactly that window.
     Step 03 (run_simulator) feeds this CSV bar-by-bar into
     simulate_market_making(); aligning it means the local sim starts
     and stops on the same wall-clock seconds as the prod bot did.

When to run: between step 02 (integrity check) and step 03 (sim).
Requires <run_dir>/outputs/grid_trace_live.jsonl to exist - copy it from
prod after the live run, or use COMPLIANCE_GRID_TRACE_DIR=<run_dir>/outputs
when launching the prod bot in the first place.

If grid_trace_live.jsonl is missing or empty, the step PASSES with a
notice (skips alignment). Backward-compatible with existing runs that
don't use grid tracing.

Idempotent: writes the trimmed CSV to a new path
(`inputs/sec_window_aligned.csv`) and updates SEC_CANDLES_CSV in the ini
to point at it. The original raw CSV is preserved.

Standalone usage:
  python .claude/skills/compliance-test/scripts/02b_align_window_to_grid_trace.py \
      --run-dir automation/compliance_20260527_123456_BTC
"""
from __future__ import annotations
import argparse
import configparser
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd


def gate(passed: bool, msg: str) -> None:
    label = "[GATE] step 02b " + ("passed: " if passed else "FAILED: ")
    print(label + msg, flush=True)
    if not passed:
        sys.exit(2)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Align window to grid_trace_live.jsonl")
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument(
        "--grid-trace",
        type=Path,
        default=None,
        help="Path to grid_trace_live.jsonl. Defaults to <run_dir>/outputs/grid_trace_live.jsonl.",
    )
    p.add_argument(
        "--no-trim-candles",
        action="store_true",
        help="Update only TEST_START_UTC/TEST_STOP_UTC; leave sec_candles CSV as-is.",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing inputs/sec_window_aligned.csv.",
    )
    return p.parse_args()


def read_grid_trace_bounds(path: Path) -> tuple[int, int, int]:
    """Return (first_ts_ms, last_ts_ms, n_records). Raises if unusable."""
    if not path.exists():
        raise FileNotFoundError(f"grid trace not found: {path}")
    ts_values: list[int] = []
    with path.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                ts_values.append(int(rec["ts_ms"]))
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
                raise RuntimeError(f"malformed line in {path}: {e!r}: {line[:120]!r}")
    if not ts_values:
        raise RuntimeError(f"grid trace is empty: {path}")
    return min(ts_values), max(ts_values), len(ts_values)


def ms_to_iso(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def trim_sec_candles(src_csv: Path, dst_csv: Path,
                     start_ms: int, stop_ms: int) -> tuple[int, int]:
    """Trim src_csv to [start_ms, stop_ms] inclusive. Returns (in, out)."""
    df = pd.read_csv(src_csv)
    rows_in = len(df)
    if "timestamp" not in df.columns:
        raise RuntimeError(f"{src_csv} missing 'timestamp' column; got {list(df.columns)}")

    # CSV may store ts as ms-int or ISO string. Handle both.
    # NB: numpy.int64 is NOT a subclass of int on recent numpy/Python combos —
    # use pandas' own dtype check, not isinstance() on a sampled value.
    col = df["timestamp"]
    if pd.api.types.is_numeric_dtype(col):
        df["__ts_ms"] = col.astype("int64")
    elif pd.api.types.is_string_dtype(col) and rows_in and str(col.iloc[0]).strip().isdigit():
        df["__ts_ms"] = col.astype("int64")
    else:
        df["__ts_ms"] = (pd.to_datetime(col).astype("int64") // 1_000_000).astype("int64")

    keep = df[(df["__ts_ms"] >= start_ms) & (df["__ts_ms"] <= stop_ms)].copy()
    keep.drop(columns=["__ts_ms"], inplace=True)
    rows_out = len(keep)
    if rows_out == 0:
        raise RuntimeError(
            f"after trim [{ms_to_iso(start_ms)} .. {ms_to_iso(stop_ms)}] "
            f"0 of {rows_in} rows kept from {src_csv} - check that the CSV covers the grid-trace window"
        )
    keep.to_csv(dst_csv, index=False)
    return rows_in, rows_out


def main() -> int:
    args = parse_args()
    run_dir: Path = args.run_dir
    init_path = run_dir / "compliance_init.ini"
    if not init_path.exists():
        gate(False, f"{init_path} not found - run step 00 first")

    cfg = configparser.ConfigParser()
    cfg.read(init_path)

    grid_path = args.grid_trace or (run_dir / "outputs" / "grid_trace_live.jsonl")
    if not grid_path.exists() or grid_path.stat().st_size == 0:
        # Backward-compatible no-op: downstream uses user-specified window.
        gate(True,
             f"no grid trace at {grid_path} - skipping alignment "
             "(downstream uses the CLI-provided window)")
        return 0

    try:
        first_ms, last_ms, n = read_grid_trace_bounds(grid_path)
    except Exception as e:
        gate(False, f"grid trace unreadable: {e}")
        return 2  # unreachable, gate(False) exits

    if last_ms <= first_ms:
        gate(False, f"degenerate window: first_ts_ms={first_ms} last_ts_ms={last_ms} (n={n})")
        return 2

    new_start = ms_to_iso(first_ms)
    new_stop = ms_to_iso(last_ms)
    prev_start = cfg["META"].get("TEST_START_UTC", "")
    prev_stop = cfg["META"].get("TEST_STOP_UTC", "")

    print(f"grid trace: {grid_path}", flush=True)
    print(f"  records:       {n}", flush=True)
    print(f"  first ts:      {new_start}  (ms={first_ms})", flush=True)
    print(f"  last  ts:      {new_stop}   (ms={last_ms})", flush=True)
    print(f"  prev window:   {prev_start} -> {prev_stop}", flush=True)
    print(f"  aligned to:    {new_start} -> {new_stop}", flush=True)

    cfg["META"]["TEST_START_UTC"] = new_start
    cfg["META"]["TEST_STOP_UTC"] = new_stop
    # Audit trail
    if "ALIGN_FROM_GRID_TRACE" not in cfg:
        cfg["ALIGN_FROM_GRID_TRACE"] = {}
    cfg["ALIGN_FROM_GRID_TRACE"]["GRID_TRACE_PATH"] = str(grid_path.resolve())
    cfg["ALIGN_FROM_GRID_TRACE"]["FIRST_TS_MS"] = str(first_ms)
    cfg["ALIGN_FROM_GRID_TRACE"]["LAST_TS_MS"] = str(last_ms)
    cfg["ALIGN_FROM_GRID_TRACE"]["N_RECORDS"] = str(n)
    cfg["ALIGN_FROM_GRID_TRACE"]["PREV_TEST_START_UTC"] = prev_start
    cfg["ALIGN_FROM_GRID_TRACE"]["PREV_TEST_STOP_UTC"] = prev_stop

    if args.no_trim_candles:
        with init_path.open("w") as f:
            cfg.write(f)
        gate(True, f"window aligned to grid trace ({n} records). Candles NOT trimmed (--no-trim-candles).")
        return 0

    sec_rel = cfg["CANDLES"]["SEC_CANDLES_CSV"]
    src_csv = (run_dir / sec_rel).resolve()
    if not src_csv.exists():
        gate(False, f"SEC_CANDLES_CSV not found: {src_csv}. Run step 01 first.")

    dst_csv = run_dir / "inputs" / "sec_window_aligned.csv"
    if dst_csv.exists() and not args.force:
        gate(False, f"{dst_csv} already exists. Use --force to regenerate.")

    try:
        rows_in, rows_out = trim_sec_candles(src_csv, dst_csv, first_ms, last_ms)
    except Exception as e:
        gate(False, f"trim failed: {e}")
        return 2

    rel_dst = dst_csv.relative_to(run_dir)
    cfg["CANDLES"]["SEC_CANDLES_CSV"] = str(rel_dst)
    cfg["ALIGN_FROM_GRID_TRACE"]["TRIMMED_SEC_CANDLES_CSV"] = str(rel_dst)
    cfg["ALIGN_FROM_GRID_TRACE"]["ROWS_IN"] = str(rows_in)
    cfg["ALIGN_FROM_GRID_TRACE"]["ROWS_OUT"] = str(rows_out)

    with init_path.open("w") as f:
        cfg.write(f)

    gate(True,
         f"window aligned ({n} grid-trace records, {new_start} -> {new_stop}). "
         f"sec_candles trimmed: {rows_in} -> {rows_out} rows. "
         f"SEC_CANDLES_CSV now points at {rel_dst}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
