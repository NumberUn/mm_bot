"""
compose_higher_tf.py — Aggregate short-timeframe CSV files into higher timeframes.

Usage (single source):
    python scripts/compose_higher_tf.py --src 3m_BTC_4y.csv --tfs 1H,4H,1D [--out-dir .] [--out-prefix ""] [--coin BTC] [--overwrite]

Usage (batch):
    python scripts/compose_higher_tf.py --batch-dir historical_1H/ --tfs 4H,1D --out-dir historical_aggregated/
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

# Ensure project root is on path so core imports work when called from any cwd.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from core.timeframe_candles import build_timeframe_ohlcv_dataframes_from_short_timeframe

# ---------------------------------------------------------------------------
# TF string → minutes
# ---------------------------------------------------------------------------

TF_TO_MINUTES: dict[str, int] = {
    "1m":  1,
    "3m":  3,
    "5m":  5,
    "15m": 15,
    "30m": 30,
    "1H":  60,
    "2H":  120,
    "4H":  240,
    "6H":  360,
    "8H":  480,
    "12H": 720,
    "1D":  1440,
    "3D":  4320,
    "1W":  10080,
}

# Reverse map: minutes → canonical TF string (used for filename prefix)
_MINUTES_TO_TF: dict[int, str] = {v: k for k, v in TF_TO_MINUTES.items()}


def parse_tf(tf_str: str) -> int:
    """Return minutes for a TF string, e.g. '4H' -> 240. Raises ValueError if unknown."""
    if tf_str not in TF_TO_MINUTES:
        raise ValueError(
            f"Unknown timeframe '{tf_str}'. Supported: {', '.join(TF_TO_MINUTES)}"
        )
    return TF_TO_MINUTES[tf_str]


# ---------------------------------------------------------------------------
# Source-file metadata extraction
# ---------------------------------------------------------------------------

_FILENAME_TF_RE = re.compile(r"^(\d+[mHDW])_(.+?)(_.*)?\.csv$", re.IGNORECASE)


def _extract_metadata_from_filename(filename: str) -> tuple[str | None, str | None]:
    """
    Return (tf_str, coin) from a filename like '3m_BTC_4y.csv' or '1H_DOGE_4y.csv'.
    Returns (None, None) if pattern doesn't match.
    The TF string is matched case-insensitively against TF_TO_MINUTES keys.
    """
    m = _FILENAME_TF_RE.match(filename)
    if not m:
        return None, None
    raw_tf = m.group(1)
    coin = m.group(2)

    # Normalize casing: try exact, then upper-case last char variant
    if raw_tf in TF_TO_MINUTES:
        return raw_tf, coin

    # e.g. '1h' -> '1H', '1d' -> '1D'
    candidates = [raw_tf.upper(), raw_tf[:-1] + raw_tf[-1].upper()]
    for c in candidates:
        if c in TF_TO_MINUTES:
            return c, coin

    return None, coin


def _infer_minutes_from_data(df: pd.DataFrame) -> int:
    """Estimate the timeframe in minutes from the median index delta of the first 5 rows."""
    if len(df) < 2:
        raise ValueError("Not enough rows to infer timeframe from data.")
    deltas = df.index[:5].to_series().diff().dropna()
    median_delta_minutes = int(round(deltas.median().total_seconds() / 60))
    return median_delta_minutes


def get_source_minutes(filepath: Path, df: pd.DataFrame) -> int:
    tf_str, _ = _extract_metadata_from_filename(filepath.name)
    if tf_str is not None:
        return TF_TO_MINUTES[tf_str]
    # Fallback: infer from data
    minutes = _infer_minutes_from_data(df)
    print(f"[warn] Could not parse TF from filename '{filepath.name}'; inferred {minutes}m from data.")
    return minutes


# ---------------------------------------------------------------------------
# Output path construction
# ---------------------------------------------------------------------------

def build_output_path(
    src_path: Path,
    target_tf_str: str,
    coin: str,
    out_dir: Path,
    out_prefix: str,
) -> Path:
    """
    Build output file path, e.g. '4H_BTC_4y.csv'.
    Suffix (e.g. '_4y') is taken from the source filename if possible.
    """
    # Extract suffix part: everything after <TF>_<COIN>
    m = _FILENAME_TF_RE.match(src_path.name)
    suffix = m.group(3) if (m and m.group(3)) else ""
    filename = f"{out_prefix}{target_tf_str}_{coin}{suffix}.csv"
    return out_dir / filename


# ---------------------------------------------------------------------------
# Core conversion logic
# ---------------------------------------------------------------------------

def load_source_csv(filepath: Path) -> pd.DataFrame:
    df = pd.read_csv(filepath, index_col=0, parse_dates=True)
    df = df.sort_index()
    df = df[~df.index.duplicated(keep="last")]
    return df


def convert_source(
    src_path: Path,
    target_tfs: list[str],
    coin: str,
    out_dir: Path,
    out_prefix: str,
    overwrite: bool,
) -> tuple[int, int, int]:
    """
    Convert one source CSV to the requested higher TFs.
    Returns (success_count, skip_count, fail_count).
    """
    success = skip = fail = 0

    try:
        df = load_source_csv(src_path)
    except Exception as e:
        print(f"[error] Failed to read '{src_path}': {e}")
        return 0, 0, len(target_tfs)

    try:
        src_minutes = get_source_minutes(src_path, df)
    except Exception as e:
        print(f"[error] Cannot determine source timeframe for '{src_path}': {e}")
        return 0, 0, len(target_tfs)

    # Pre-screen TFs for divisibility so we can report cleanly
    valid_tfs: list[str] = []
    for tf_str in target_tfs:
        try:
            tgt_minutes = parse_tf(tf_str)
        except ValueError as e:
            print(f"[error] {e} — skipping TF '{tf_str}' for '{src_path.name}'")
            fail += 1
            continue

        if tgt_minutes % src_minutes != 0:
            print(
                f"[error] Target TF '{tf_str}' ({tgt_minutes}m) is not a multiple of "
                f"source TF ({src_minutes}m) for '{src_path.name}' — skipping."
            )
            fail += 1
            continue

        out_path = build_output_path(src_path, tf_str, coin, out_dir, out_prefix)

        if not overwrite and out_path.exists() and out_path.stat().st_size > 1024:
            print(f"[skip] {out_path} already exists")
            skip += 1
            continue

        valid_tfs.append(tf_str)

    if not valid_tfs:
        return success, skip, fail

    # Build group dict for the reference function
    group_dict = {tf: TF_TO_MINUTES[tf] for tf in valid_tfs}

    try:
        results = build_timeframe_ohlcv_dataframes_from_short_timeframe(
            df, src_minutes, group_dict
        )
    except Exception as e:
        print(f"[error] Aggregation failed for '{src_path.name}': {e}")
        return success, skip, fail + len(valid_tfs)

    for tf_str in valid_tfs:
        out_path = build_output_path(src_path, tf_str, coin, out_dir, out_prefix)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            results[tf_str].to_csv(out_path, index_label="timestamp")
            bars = len(results[tf_str])
            print(f"[ok] {out_path}  ({bars} bars)")
            success += 1
        except Exception as e:
            print(f"[error] Failed to write '{out_path}': {e}")
            fail += 1

    return success, skip, fail


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compose higher timeframe CSVs from a shorter-timeframe source."
    )

    # Source specification (mutually exclusive: --src vs --batch-dir)
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--src", type=Path, help="Single source CSV file.")
    src_group.add_argument("--batch-dir", type=Path, help="Directory of source CSVs to process in batch.")

    parser.add_argument("--tfs", required=True, help="Comma-separated target timeframes, e.g. '1H,4H,1D'.")
    parser.add_argument("--out-dir", type=Path, default=None, help="Output directory (default: same as source).")
    parser.add_argument("--out-prefix", default="", help="Optional prefix for output filenames.")
    parser.add_argument("--coin", default=None, help="Coin symbol override (default: extracted from filename).")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing output files.")

    args = parser.parse_args()

    target_tfs = [tf.strip() for tf in args.tfs.split(",") if tf.strip()]
    if not target_tfs:
        parser.error("--tfs must contain at least one timeframe.")

    total_success = total_skip = total_fail = 0

    if args.src:
        src_path: Path = args.src.resolve()
        if not src_path.exists():
            print(f"[error] Source file not found: {src_path}")
            sys.exit(1)

        out_dir = args.out_dir.resolve() if args.out_dir else src_path.parent

        tf_str_from_name, coin_from_name = _extract_metadata_from_filename(src_path.name)
        coin = args.coin or coin_from_name or "UNKNOWN"

        s, sk, f = convert_source(src_path, target_tfs, coin, out_dir, args.out_prefix, args.overwrite)
        total_success += s; total_skip += sk; total_fail += f

    else:
        batch_dir: Path = args.batch_dir.resolve()
        if not batch_dir.is_dir():
            print(f"[error] --batch-dir is not a directory: {batch_dir}")
            sys.exit(1)

        csv_files = sorted(batch_dir.glob("*.csv"))
        if not csv_files:
            print(f"[warn] No CSV files found in '{batch_dir}'.")
            sys.exit(0)

        for src_path in csv_files:
            out_dir = args.out_dir.resolve() if args.out_dir else src_path.parent
            _, coin_from_name = _extract_metadata_from_filename(src_path.name)
            coin = args.coin or coin_from_name or "UNKNOWN"
            print(f"\n--- Processing: {src_path.name} (coin={coin}) ---")
            s, sk, f = convert_source(src_path, target_tfs, coin, out_dir, args.out_prefix, args.overwrite)
            total_success += s; total_skip += sk; total_fail += f

    print(
        f"\n=== Done: {total_success} converted, {total_skip} skipped, {total_fail} failed ==="
    )


if __name__ == "__main__":
    main()
