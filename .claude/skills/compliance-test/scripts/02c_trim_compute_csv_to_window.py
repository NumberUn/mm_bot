#!/usr/bin/env python3
"""
Step 02c: trim the master 1m CSV (MASTER_SHORT_CSV) to a per-run slice
sized to the active strategy's actual lookback needs, so cache rebuild
for a short compliance run is fast instead of iterating 150 days every
time.

Why
===
`trade_simulator.compute_predictions` iterates the OUTER day loop across
every day in `compute_data_df['short']`. On a 150-day master that's
~150 days × ~50s/day ≈ 2 hours of cache rebuild even for a 15-minute
compliance window. For short runs (<= 2 days by default) we trim the
1m CSV down to `[window_start - lookback_days, window_end + buffer]`
so the outer loop only churns through `lookback_days + window_days`
days — typically ~47 days for a standard 4H global config, ~3x faster.

Lookback formula (NOT hardcoded)
================================
The maximum lookback needed by the *active* strategy comes from
`core/enums.data_timespan`, which is per-timeframe-string in days:

    short_tf_min  = settings['SHORT_TIMEFRAME']
    medium_tf_min = settings['MEDIUM_TIMEFRAME']
    long_tf_min   = settings['LONG_TIMEFRAME']
    global_tf_min = settings['GLOBAL_TIMEFRAME']

    lookback_days = max(
        data_timespan[timeframes[short_tf_min]],
        data_timespan[timeframes[medium_tf_min]],
        data_timespan[timeframes[long_tf_min]],
        data_timespan[timeframes[global_tf_min]],
    ) + buffer_days

`buffer_days` (default 2) absorbs edge-day rounding and short indicator
warm-up at the head of the slice. If the strategy is reconfigured (e.g.
1D global → 150d lookback), this formula adapts automatically.

Gate behaviour
==============
- If TEST window > `--max-trim-window-days` (default 2), SKIP with notice
  (don't bother trimming long runs — savings are marginal versus full
  master rescan).
- If MASTER_SHORT_CSV missing → fail.
- If the slice excludes the test window itself → fail (master doesn't
  cover what we need).
- If the slice is wider than the master itself → SKIP (we already have
  the smallest viable input).

Effect on downstream
====================
Sets `CANDLES.COMPUTE_CANDLES_CSV = inputs/compute_short_window.csv`
in `compliance_init.ini`. Step 03 (run_simulator) must prefer
`COMPUTE_CANDLES_CSV` over `MASTER_SHORT_CSV` when present — that
change is in 03_run_simulator.py.

Standalone usage:
  python .claude/skills/compliance-test/scripts/02c_trim_compute_csv_to_window.py \
      --run-dir runs/compliance_20260527_123456_BTC
"""
from __future__ import annotations
import argparse
import configparser
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd


REPO_ROOT = Path(__file__).resolve().parents[4]
# Make `core` importable so we can pull canonical data_timespan + timeframes.
sys.path.insert(0, str(REPO_ROOT))
from core.enums import data_timespan, timeframes  # noqa: E402


def gate(passed: bool, msg: str) -> None:
    label = "[GATE] step 02c " + ("passed: " if passed else "FAILED: ")
    print(label + msg, flush=True)
    if not passed:
        sys.exit(2)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Trim compute CSV to per-run lookback window")
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument(
        "--buffer-days", type=float, default=2.0,
        help="Extra days added to lookback. Default 2.",
    )
    p.add_argument(
        "--max-trim-window-days", type=float, default=2.0,
        help="Skip trimming if TEST window itself exceeds this many days. Default 2.",
    )
    p.add_argument(
        "--end-buffer-minutes", type=int, default=2,
        help="Extra minutes appended at end. Default 2.",
    )
    p.add_argument("--force", action="store_true",
                   help="Overwrite an existing inputs/compute_short_window.csv.")
    return p.parse_args()


def parse_utc(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def tf_minutes_to_str(tf_min: int) -> str:
    """Map e.g. 240 -> '4H' via core.enums.timeframes; raise on unknown."""
    if tf_min not in timeframes:
        raise ValueError(
            f"TF={tf_min}m not in core.enums.timeframes — extend the dict or fix the config"
        )
    return timeframes[tf_min]


def compute_lookback_days(snapshot_settings: dict, buffer_days: float) -> tuple[float, dict]:
    """Return (lookback_days, per_tf_breakdown). Pure function."""
    keys = ("SHORT_TIMEFRAME", "MEDIUM_TIMEFRAME", "LONG_TIMEFRAME", "GLOBAL_TIMEFRAME")
    breakdown: dict[str, dict] = {}
    max_days = 0.0
    for k in keys:
        if k not in snapshot_settings:
            raise KeyError(f"live_config_snapshot.ini missing [SETTINGS] {k}")
        tf_min = int(snapshot_settings[k])
        tf_str = tf_minutes_to_str(tf_min)
        if tf_str not in data_timespan:
            raise KeyError(
                f"core.enums.data_timespan missing entry for {tf_str!r} "
                f"(needed by {k}={tf_min}m)"
            )
        days = float(data_timespan[tf_str])
        breakdown[k] = {"tf_min": tf_min, "tf_str": tf_str, "data_timespan_days": days}
        if days > max_days:
            max_days = days
    # Extremes parity floor (M1, 2026-06-12): trade_simulator's per-day
    # extremes block masks compute data to [first_day - 60d, first_day]
    # (trade_simulator.py `_ext_lower_ts`, = 45d global data_timespan window
    # + recursive-indicator warm-up margin). Trimming to only
    # max(data_timespan)+buffer (47d) starved that warm-up: the 45d global
    # percentile window then starts on cold MACD/RSI/EMA values -> global
    # extremes baselines shift -> constant trend_strength_global offset
    # (+0.0232 across the whole 2026-06-12 window, see
    # runs/compliance_20260612_184107_BTC/DIFF_60S.md + test_extremes_parity.py:
    # diffs concentrate in *.global.* keys, relD up to 1e3). Floor the
    # lookback at those 60d so the replay reproduces prod extremes exactly.
    EXTREMES_LOOKBACK_DAYS = 60.0  # mirror trade_simulator.py _ext_lower_ts
    if max_days < EXTREMES_LOOKBACK_DAYS:
        breakdown["EXTREMES_FLOOR"] = {
            "tf_min": "-", "tf_str": "extremes warm-up floor (trade_simulator _ext_lower_ts)",
            "data_timespan_days": EXTREMES_LOOKBACK_DAYS,
        }
        max_days = EXTREMES_LOOKBACK_DAYS
    return max_days + float(buffer_days), breakdown


def main() -> int:
    args = parse_args()
    run_dir: Path = args.run_dir
    init_path = run_dir / "compliance_init.ini"
    if not init_path.exists():
        gate(False, f"{init_path} not found — run step 00 first")

    cfg = configparser.ConfigParser()
    cfg.read(init_path)

    if not cfg.has_section("META") or "TEST_START_UTC" not in cfg["META"]:
        gate(False, "compliance_init.ini missing [META] TEST_START_UTC")

    snap_path = run_dir / "live_config_snapshot.ini"
    if not snap_path.exists():
        gate(False, f"{snap_path} not found")
    snap = configparser.ConfigParser()
    snap.read(snap_path)
    if not snap.has_section("SETTINGS"):
        gate(False, f"{snap_path} missing [SETTINGS]")

    window_start = parse_utc(cfg["META"]["TEST_START_UTC"])
    window_end = parse_utc(cfg["META"]["TEST_STOP_UTC"])
    window_days = (window_end - window_start).total_seconds() / 86400.0
    if window_days <= 0:
        gate(False, f"degenerate window: {window_start} → {window_end}")

    if window_days > args.max_trim_window_days:
        gate(True,
             f"window={window_days:.3f}d > max_trim_window_days={args.max_trim_window_days}d "
             "— skipping trim, compute will use full MASTER_SHORT_CSV")
        return 0

    try:
        # NB: configparser keys are case-insensitive but dict() lowercases them.
        # Pass the section object so lookback_days can use ALLCAPS keys as written.
        lookback_days, breakdown = compute_lookback_days(
            snap["SETTINGS"], args.buffer_days)
    except (KeyError, ValueError) as e:
        gate(False, f"lookback derivation failed: {e}")
        return 2

    print(f"window:          {window_start} → {window_end}  ({window_days:.3f}d)", flush=True)
    print(f"lookback derivation per TF:", flush=True)
    for k, v in breakdown.items():
        print(f"    {k:18s} = {v['tf_min']:>4}m ({v['tf_str']:<3}) "
              f"→ data_timespan = {v['data_timespan_days']}d", flush=True)
    print(f"  max(data_timespan) + buffer({args.buffer_days}d) "
          f"= {lookback_days}d", flush=True)

    trim_start = window_start - timedelta(days=lookback_days)
    trim_end = window_end + timedelta(minutes=args.end_buffer_minutes)

    print(f"trim slice:      {trim_start} → {trim_end}  "
          f"({(trim_end - trim_start).total_seconds() / 86400.0:.3f}d)", flush=True)

    master_rel = cfg["CANDLES"]["MASTER_SHORT_CSV"]
    master_path = (REPO_ROOT / master_rel).resolve()
    if not master_path.exists():
        gate(False, f"MASTER_SHORT_CSV not found: {master_path}")

    print(f"loading master:  {master_path}", flush=True)
    df = pd.read_csv(master_path)
    if "timestamp" not in df.columns:
        gate(False, f"master missing 'timestamp' column; got {list(df.columns)}")
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    if df["timestamp"].dt.tz is None:
        df["timestamp_utc"] = df["timestamp"].dt.tz_localize("UTC")
    else:
        df["timestamp_utc"] = df["timestamp"]

    rows_in = len(df)
    master_start = df["timestamp_utc"].min()
    master_end = df["timestamp_utc"].max()
    print(f"master coverage: {master_start} → {master_end} ({rows_in} bars)", flush=True)

    # Sanity: master must cover the trim_start (else lookback insufficient)
    if master_start > pd.Timestamp(trim_start):
        gate(False,
             f"master starts at {master_start} > required trim_start {trim_start} "
             f"(lookback_days={lookback_days}). Extend master or shrink lookback.")
    # Sanity: master must cover at least up to window_end
    if master_end < pd.Timestamp(window_end):
        gate(False,
             f"master ends at {master_end} < window_end {window_end} "
             "— top up master first (scripts/fetch_okx_candles_append.py).")

    mask = (df["timestamp_utc"] >= pd.Timestamp(trim_start)) & \
           (df["timestamp_utc"] <= pd.Timestamp(trim_end))
    keep = df.loc[mask].drop(columns=["timestamp_utc"]).copy()
    rows_out = len(keep)

    if rows_out == 0:
        gate(False, "after trim, 0 rows kept — check master coverage vs trim slice")

    # Bail out cheap if slice >= 95% of master (negligible savings)
    if rows_out >= rows_in * 0.95:
        gate(True,
             f"trim would keep {rows_out}/{rows_in} bars (>=95%) — skipping. "
             "Compute will use full MASTER_SHORT_CSV.")
        return 0

    dst_csv = run_dir / "inputs" / "compute_short_window.csv"
    if dst_csv.exists() and not args.force:
        gate(False, f"{dst_csv} already exists. Use --force.")
    dst_csv.parent.mkdir(parents=True, exist_ok=True)
    keep.to_csv(dst_csv, index=False)

    rel_dst = dst_csv.relative_to(run_dir)
    cfg["CANDLES"]["COMPUTE_CANDLES_CSV"] = str(rel_dst)
    if "TRIM_COMPUTE_CSV" not in cfg:
        cfg["TRIM_COMPUTE_CSV"] = {}
    cfg["TRIM_COMPUTE_CSV"]["BUFFER_DAYS"] = str(args.buffer_days)
    cfg["TRIM_COMPUTE_CSV"]["LOOKBACK_DAYS"] = str(lookback_days)
    cfg["TRIM_COMPUTE_CSV"]["TRIM_START_UTC"] = trim_start.strftime("%Y-%m-%dT%H:%M:%S")
    cfg["TRIM_COMPUTE_CSV"]["TRIM_END_UTC"] = trim_end.strftime("%Y-%m-%dT%H:%M:%S")
    cfg["TRIM_COMPUTE_CSV"]["ROWS_IN"] = str(rows_in)
    cfg["TRIM_COMPUTE_CSV"]["ROWS_OUT"] = str(rows_out)
    cfg["TRIM_COMPUTE_CSV"]["MASTER_SHORT_CSV_USED"] = str(master_path)
    for k, v in breakdown.items():
        cfg["TRIM_COMPUTE_CSV"][f"TF_{k}"] = (
            f"{v['tf_min']}m={v['tf_str']}, data_timespan={v['data_timespan_days']}d"
        )

    with init_path.open("w") as f:
        cfg.write(f)

    speedup = rows_in / max(rows_out, 1)
    gate(True,
         f"trimmed {rows_in} → {rows_out} bars "
         f"({rows_out / rows_in * 100:.1f}% of master, ~{speedup:.1f}x faster outer loop). "
         f"COMPUTE_CANDLES_CSV → {rel_dst}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
