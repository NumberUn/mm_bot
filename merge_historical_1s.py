from __future__ import annotations

import csv
import heapq
import glob
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, Tuple


TIMESTAMP_COLUMN_CANDIDATES = ("timestamp", "time", "datetime", "Unnamed: 0")
TIMESTAMP_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S.%f",
)


def find_timestamp_column_index(header: list[str]) -> int:
    header_lower = [h.strip().lower() for h in header]
    for candidate in TIMESTAMP_COLUMN_CANDIDATES:
        if candidate.lower() in header_lower:
            return header_lower.index(candidate.lower())
    # Fallback: assume first column is timestamp if it looks like one in the next rows
    return 0


def parse_timestamp(value: str) -> Optional[datetime]:
    if not value:
        return None
    v = value.strip().rstrip("Z")
    for fmt in TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(v, fmt)
        except Exception:
            continue
    # Try integer epoch seconds
    try:
        if v.isdigit():
            return datetime.fromtimestamp(int(v))
    except Exception:
        pass
    return None


def extract_days_from_filename(path: str) -> int:
    m = re.search(r"_(\d+)d\.csv$", os.path.basename(path))
    if m:
        try:
            return int(m.group(1))
        except Exception:
            return -1
    return -1


def iter_csv_rows(path: Path) -> Tuple[list[str], Iterable[list[str]]]:
    f = path.open("r", newline="", encoding="utf-8")
    reader = csv.reader(f)
    try:
        header = next(reader)
    except StopIteration:
        f.close()
        return [], []

    def row_iter():
        try:
            for row in reader:
                yield row
        finally:
            f.close()

    return header, row_iter()


def merge_historical_csvs(
    directory: Path, symbol: str = "BTC", output_prefix: str | None = None
) -> Path:
    pattern = str(directory / f"historical_1s_{symbol}_*d.csv")
    files = glob.glob(pattern)
    files = [f for f in files if os.path.isfile(f)]
    if not files:
        raise FileNotFoundError(f"No files found matching {pattern}")
    print(f"Found {len(files)} files to merge")
    print(f"Files: {files}")
    # Process larger-span files first to keep the dominant order and minimize writes
    files.sort(key=lambda p: extract_days_from_filename(p), reverse=True)

    output_prefix = output_prefix or f"historical_1s_{symbol}"
    tmp_out = directory / f"{output_prefix}_merged_tmp.csv"

    seen_timestamps: set[str] = set()
    seen_days: set[str] = set()

    wrote_header = False
    written_rows = 0

    # Prepare per-file readers and a k-way merge heap (assumes each file is time-ascending)
    readers: list[tuple[Path, csv.reader, list[str], int, object]] = []
    for p in files:
        f = Path(p).open("r", newline="", encoding="utf-8")
        reader = csv.reader(f)
        try:
            header = next(reader)
        except StopIteration:
            f.close()
            continue
        ts_idx = find_timestamp_column_index(header)
        readers.append((Path(p), reader, header, ts_idx, f))

    with tmp_out.open("w", newline="", encoding="utf-8") as fout:
        writer = csv.writer(fout)

        # Write header from the first non-empty file
        for _, _, header, _, _ in readers:
            writer.writerow(header)
            wrote_header = True
            break

        # Build initial heap
        # heap items: (ts_dt, reader_index, row)
        heap: list[tuple[datetime, int, list[str]]] = []

        def advance_reader(i: int) -> None:
            path_i, reader_i, _, ts_idx_i, _fh = readers[i]
            while True:
                try:
                    row = next(reader_i)
                except StopIteration:
                    return
                if not row or len(row) <= ts_idx_i:
                    continue
                ts_dt = parse_timestamp(row[ts_idx_i])
                if ts_dt is None:
                    continue
                heapq.heappush(heap, (ts_dt, i, row))
                return

        for i in range(len(readers)):
            advance_reader(i)

        # Merge
        while heap:
            ts_dt, i, row = heapq.heappop(heap)
            ts_key = ts_dt.strftime("%Y-%m-%d %H:%M:%S")
            if ts_key not in seen_timestamps:
                seen_timestamps.add(ts_key)
                seen_days.add(ts_dt.strftime("%Y-%m-%d"))
                writer.writerow(row)
                written_rows += 1
            # advance from the same reader
            advance_reader(i)

    # Close all file handles
    for _, _, _, _, fh in readers:
        try:
            fh.close()
        except Exception:
            pass

    num_days = len(seen_days)
    final_name = f"{output_prefix}_{num_days}d.csv"
    final_path = directory / final_name

    # Replace if exists
    try:
        if final_path.exists():
            final_path.unlink()
    except Exception:
        pass
    tmp_out.replace(final_path)

    print(
        f"Merged {len(files)} files into {final_name}: {written_rows} rows, {num_days} unique days."
    )
    return final_path


def main(argv: list[str]) -> None:
    # Usage: python merge_historical_1s.py [SYMBOL]
    symbol = argv[1] if len(argv) > 1 else "BTC"
    directory = Path(__file__).resolve().parent
    merge_historical_csvs(directory=directory, symbol=symbol)


if __name__ == "__main__":
    main(sys.argv)


