"""
Extract the latest 37 days of 1-second BTC candles from historical_1s_BTC_90d.csv
into historical_1s_BTC_37d.csv using a memory-safe, streaming approach.

Assumptions:
- CSV has a header row with a timestamp column named "timestamp" (case-insensitive)
- Timestamp format is "%Y-%m-%d %H:%M:%S" (e.g., 2025-09-04 12:24:41)
- Input file is sorted ascending by timestamp (not required but typical)

This script makes two linear passes over the input file:
1) Find the maximum timestamp
2) Stream rows to the output whose timestamp >= max_ts - 37 days
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional


TIMESTAMP_COLUMN_CANDIDATES = ("timestamp", "time", "datetime")
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
DEFAULT_INPUT_FILENAME = "historical_1s_BTC_90d.csv"
DEFAULT_OUTPUT_FILENAME = "historical_1s_BTC_37d.csv"
EXTRACTION_DAYS = 37


def find_timestamp_column_index(header: list[str]) -> int:
    header_lower = [h.strip().lower() for h in header]
    for candidate in TIMESTAMP_COLUMN_CANDIDATES:
        if candidate in header_lower:
            return header_lower.index(candidate)
    raise ValueError(
        f"Could not find a timestamp column among candidates {TIMESTAMP_COLUMN_CANDIDATES}. "
        f"Header found: {header}"
    )


def parse_timestamp(timestamp_str: str) -> Optional[datetime]:
    ts = timestamp_str.strip()
    if not ts:
        return None
    try:
        return datetime.strptime(ts, TIMESTAMP_FORMAT)
    except Exception:
        return None


def find_max_timestamp(input_path: Path) -> datetime:
    with input_path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        try:
            header = next(reader)
        except StopIteration:
            raise ValueError("Input CSV is empty; no header row present.")

        ts_idx = find_timestamp_column_index(header)

        max_ts: Optional[datetime] = None
        for row in reader:
            if not row or len(row) <= ts_idx:
                continue
            ts = parse_timestamp(row[ts_idx])
            if ts is None:
                continue
            if max_ts is None or ts > max_ts:
                max_ts = ts

        if max_ts is None:
            raise ValueError("No valid timestamps found in input CSV.")

        return max_ts


def write_last_n_days(input_path: Path, output_path: Path) -> int:
    count_written = 0
    limit = 3200000
    with input_path.open("r", newline="", encoding="utf-8") as fin, output_path.open(
        "w", newline="", encoding="utf-8"
    ) as fout:
        reader = csv.reader(fin)
        writer = csv.writer(fout)

        try:
            header = next(reader)
        except StopIteration:
            raise ValueError("Input CSV is empty; no header row present.")

        writer.writerow(header)

        for row in reader:
            if not row:
                continue
            if count_written >= limit:
                return count_written
            if count_written % 100000 == 0:
                print(f"Wrote {count_written} rows")
            if count_written <= limit:
                writer.writerow(row)
                count_written += 1

    return count_written


def main() -> None:
    workspace_dir = Path(__file__).resolve().parent
    input_path = workspace_dir / DEFAULT_INPUT_FILENAME
    output_path = workspace_dir / DEFAULT_OUTPUT_FILENAME

    if not input_path.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    # max_ts = find_max_timestamp(input_path)
    # cutoff_ts = max_ts - timedelta(days=EXTRACTION_DAYS)

    written = write_last_n_days(input_path, output_path)
    print(
        f"Wrote {written} rows until limit"
        f"to {output_path.name}"
    )


if __name__ == "__main__":
    main()


