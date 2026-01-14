import argparse
import csv
import datetime as dt
from pathlib import Path
from typing import Optional


def _parse_ts(ts: str) -> dt.datetime:
    # Input timestamps are like "2025-03-02 17:39:01"
    # Assume UTC-naive (matches existing repo CSVs).
    return dt.datetime.fromisoformat(ts)


def _bucket_start(ts: dt.datetime, bucket_seconds: int) -> dt.datetime:
    # Floor to bucket boundary using epoch seconds.
    epoch = int(ts.replace(tzinfo=dt.timezone.utc).timestamp())
    floored = (epoch // bucket_seconds) * bucket_seconds
    return dt.datetime.fromtimestamp(floored, tz=dt.timezone.utc).replace(tzinfo=None)


class _Agg:
    __slots__ = ("ts", "open", "high", "low", "close", "volume", "volume_coin", "volume_usd")

    def __init__(self, bucket_ts: dt.datetime):
        self.ts = bucket_ts
        self.open = None
        self.high = None
        self.low = None
        self.close = None
        self.volume = 0.0
        self.volume_coin = 0.0
        self.volume_usd = 0.0

    def add_row(self, row: dict) -> None:
        o = float(row["open"])
        h = float(row["high"])
        l = float(row["low"])
        c = float(row["close"])
        v = float(row.get("volume", 0.0) or 0.0)
        vc = float(row.get("volume_coin", 0.0) or 0.0)
        vu = float(row.get("volume_usd", 0.0) or 0.0)

        if self.open is None:
            self.open = o
            self.high = h
            self.low = l
            self.close = c
        else:
            self.high = max(self.high, h)
            self.low = min(self.low, l)
            self.close = c

        self.volume += v
        self.volume_coin += vc
        self.volume_usd += vu

    def to_out_row(self) -> dict:
        if self.open is None:
            raise ValueError("empty bucket")
        return {
            "timestamp": self.ts.strftime("%Y-%m-%d %H:%M:%S"),
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "volume_coin": self.volume_coin,
            "volume_usd": self.volume_usd,
        }


def compose_1s_to_3m(
    in_path: Path,
    out_path: Path,
    timeframe_minutes: int = 3,
    flush_every: int = 50_000,
) -> None:
    bucket_seconds = int(timeframe_minutes) * 60
    if bucket_seconds <= 0:
        raise ValueError("timeframe_minutes must be > 0")

    # Input file in this repo sometimes has an unnamed first column (index) or "timestamp".
    # We normalize by reading the first column as the timestamp either way.
    with in_path.open("r", newline="") as f_in, out_path.open("w", newline="") as f_out:
        reader = csv.reader(f_in)
        header = next(reader, None)
        if not header:
            raise ValueError(f"Empty input CSV: {in_path}")

        # Build an index for columns. If first cell is empty, treat it as timestamp column.
        # Examples:
        #   ,open,high,low,close,volume,volume_coin,volume_usd
        #   timestamp,open,high,low,close,volume,volume_coin,volume_usd
        if header[0] in ("", "timestamp"):
            col_names = ["timestamp"] + header[1:]
        else:
            # Unexpected header: still assume first column is timestamp.
            col_names = ["timestamp"] + header[1:]

        out_fieldnames = ["timestamp", "open", "high", "low", "close", "volume", "volume_coin", "volume_usd"]
        writer = csv.DictWriter(f_out, fieldnames=out_fieldnames)
        writer.writeheader()

        cur: Optional[_Agg] = None
        last_ts: Optional[dt.datetime] = None
        written = 0
        read_rows = 0

        for raw in reader:
            if not raw:
                continue
            read_rows += 1
            # Pad row if it's shorter than header (rare malformed line)
            if len(raw) < len(col_names):
                raw = raw + [""] * (len(col_names) - len(raw))
            row = dict(zip(col_names, raw))

            ts_str = row.get("timestamp", "")
            if not ts_str:
                continue
            ts = _parse_ts(ts_str)
            if last_ts is not None and ts < last_ts:
                raise ValueError(
                    f"Input is not sorted by timestamp. "
                    f"Got {ts_str} after {last_ts.strftime('%Y-%m-%d %H:%M:%S')}."
                )
            last_ts = ts

            bucket_ts = _bucket_start(ts, bucket_seconds)
            if cur is None:
                cur = _Agg(bucket_ts)
            elif bucket_ts != cur.ts:
                writer.writerow(cur.to_out_row())
                written += 1
                cur = _Agg(bucket_ts)
                if flush_every and written % flush_every == 0:
                    f_out.flush()

            cur.add_row(row)

        if cur is not None and cur.open is not None:
            writer.writerow(cur.to_out_row())
            written += 1

    print(f"Composed {written} x {timeframe_minutes}m candles from {read_rows} rows")
    print(f"Input:  {in_path}")
    print(f"Output: {out_path}")


def main() -> None:
    p = argparse.ArgumentParser(description="Compose 1s candles CSV into 3m candles CSV (streaming, low RAM).")
    p.add_argument("--input", required=True, help="Path to 1s CSV (e.g. historical_1s_BTC_4y.csv)")
    p.add_argument("--output", required=True, help="Path to output 3m CSV (e.g. historical_3m_BTC_4y_composed.csv)")
    p.add_argument("--minutes", type=int, default=3, help="Target timeframe minutes (default: 3)")
    p.add_argument("--flush-every", type=int, default=50_000, help="Flush output every N candles (default: 50000)")
    args = p.parse_args()

    compose_1s_to_3m(
        in_path=Path(args.input),
        out_path=Path(args.output),
        timeframe_minutes=args.minutes,
        flush_every=args.flush_every,
    )


if __name__ == "__main__":
    main()

