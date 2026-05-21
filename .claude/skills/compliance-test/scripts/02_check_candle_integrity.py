#!/usr/bin/env python3
"""
Step 02: pre-flight check that downloaded SHORT TF + 1s candle series have
no gaps and no duplicates inside the test window.

Pure read-only. STOPS (exit 2) if any gap or duplicate exists.
Surface to the user — DO NOT auto-fix.

Standalone usage:
  python .claude/skills/compliance-test/scripts/02_check_candle_integrity.py \
      --run-dir automation/compliance_20260521_103000_BTC
"""
from __future__ import annotations
import argparse
import configparser
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd


REPO_ROOT = Path(__file__).resolve().parents[4]


def gate(passed: bool, msg: str) -> None:
    label = "[GATE] step 02 " + ("passed: " if passed else "FAILED: ")
    print(label + msg, flush=True)
    if not passed:
        sys.exit(2)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Verify candle integrity")
    p.add_argument("--run-dir", required=True, type=Path)
    return p.parse_args()


def parse_utc(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def check_series(label: str, csv_path: Path, period_seconds: int,
                 start: datetime, stop: datetime) -> tuple[int, int, int]:
    if not csv_path.exists():
        gate(False, f"{label} CSV missing: {csv_path}")
    df = pd.read_csv(csv_path, index_col=0, parse_dates=True)
    df = df.sort_index()
    duplicates = int(df.index.duplicated().sum())
    df = df[~df.index.duplicated(keep="last")]
    df = df[(df.index >= pd.Timestamp(start.replace(tzinfo=None))) &
            (df.index <= pd.Timestamp(stop.replace(tzinfo=None)))]
    if df.empty:
        gate(False, f"{label} window is empty in {csv_path}")
    expected_index = pd.date_range(
        start=df.index[0],
        end=df.index[-1],
        freq=f"{period_seconds}s",
    )
    actual = set(df.index)
    missing = sorted(set(expected_index) - actual)
    n_missing = len(missing)
    n_rows = len(df)
    print(
        f"  {label:6s} rows={n_rows} duplicates={duplicates} gaps={n_missing} "
        f"range=[{df.index[0]} … {df.index[-1]}]",
        flush=True,
    )
    if n_missing > 0:
        head = missing[:5]
        print(f"  first missing timestamps: {head}", flush=True)
    return n_rows, duplicates, n_missing


def main() -> int:
    args = parse_args()
    run_dir: Path = args.run_dir
    init_path = run_dir / "compliance_init.ini"
    if not init_path.exists():
        gate(False, f"{init_path} not found — run 00 first")
    cfg = configparser.ConfigParser()
    cfg.read(init_path)

    start = parse_utc(cfg["META"]["TEST_START_UTC"])
    stop = parse_utc(cfg["META"]["TEST_STOP_UTC"])
    coin = cfg["META"]["COIN"]
    strategy = cfg["META"]["STRATEGY"]

    live_cfg = configparser.ConfigParser()
    live_cfg.read(REPO_ROOT / "live_configs" / f"{strategy}_{coin}.ini")
    short_tf_min = int(live_cfg["SETTINGS"]["SHORT_TIMEFRAME"])

    short_csv = run_dir / cfg["CANDLES"]["SHORT_CANDLES_CSV"]
    sec_csv = run_dir / cfg["CANDLES"]["SEC_CANDLES_CSV"]

    n_short, dup_short, gap_short = check_series(
        "SHORT", short_csv, short_tf_min * 60, start, stop
    )
    n_sec, dup_sec, gap_sec = check_series("1s", sec_csv, 1, start, stop)

    total_gaps = gap_short + gap_sec
    total_dups = dup_short + dup_sec
    if total_gaps > 0 or total_dups > 0:
        gate(
            False,
            f"SHORT gaps={gap_short} dups={dup_short}, 1s gaps={gap_sec} dups={dup_sec} "
            "— manual review required, do NOT auto-fix",
        )
    gate(True, f"SHORT={n_short}, 1s={n_sec}, 0 gaps, 0 duplicates")
    return 0


if __name__ == "__main__":
    sys.exit(main())
