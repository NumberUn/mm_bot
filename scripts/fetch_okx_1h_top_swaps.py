#!/usr/bin/env python3
"""
Fetch up to N years of OHLCV candles for the top-N USDT-perp instruments on OKX.

For each instrument, saves CSV at:
    <out_dir>/<bar>_<COIN>_<years>y.csv

Format matches the project's existing OHLCV CSVs:
    timestamp (datetime, UTC, ISO),open,high,low,close,volume_coin,volume_usd

Resume-friendly: re-running skips files that already exist with non-trivial size.

Usage:
    python scripts/fetch_okx_1h_top_swaps.py \
        [--bar 1H|1m|3m|5m|15m|30m|2H|4H|1D] \
        [--top N] [--years Y] [--out DIR]

Defaults: --bar 1H, --top 100, --years 4, --out historical_<bar>
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import pandas as pd
import requests


OKX_BASE = "https://www.okx.com"
TICKERS_PATH = "/api/v5/market/tickers"
HISTORY_CANDLES_PATH = "/api/v5/market/history-candles"

# OKX rate limit for history-candles is 20 req / 2s per IP. Stay under that.
REQ_INTERVAL_SEC = 0.12  # ~8 req/s
MAX_RETRIES = 5


def fetch_top_usdt_swaps(top_n: int) -> list[dict]:
    """Return top_n USDT-SWAP tickers sorted by 24h quote volume."""
    print(f"Fetching ticker universe from {TICKERS_PATH} ...")
    r = requests.get(OKX_BASE + TICKERS_PATH, params={"instType": "SWAP"}, timeout=15)
    r.raise_for_status()
    body = r.json()
    if body.get("code") != "0":
        raise RuntimeError(f"OKX tickers error: {body}")

    rows = body["data"]
    usdt_swaps = [t for t in rows if t["instId"].endswith("-USDT-SWAP")]
    usdt_swaps.sort(key=lambda t: float(t.get("volCcy24h") or 0), reverse=True)
    top = usdt_swaps[:top_n]
    print(f"Selected top {len(top)} USDT-SWAP by 24h volume.")
    for i, t in enumerate(top[:10], 1):
        print(f"  {i:>3}. {t['instId']:<20s} volCcy24h={float(t.get('volCcy24h') or 0):,.0f}")
    if len(top) > 10:
        print(f"  ... and {len(top)-10} more.")
    return top


def _read_oldest_ts_from_csv(csv_path: Path) -> int | None:
    """Return the smallest timestamp (ms epoch) already in CSV, or None if empty.
    Used by fetch_history_to_csv to resume from where the previous run left off.
    """
    if not csv_path.exists() or csv_path.stat().st_size < 100:
        return None
    try:
        df = pd.read_csv(csv_path, usecols=["timestamp"])
    except Exception:
        return None
    if df.empty:
        return None
    ts = pd.to_datetime(df["timestamp"]).min()
    return int(ts.value // 1_000_000)


def _flush_batch_to_csv(rows: list[dict], csv_path: Path) -> int:
    """Append a batch of candle dicts to CSV (creates with header if missing).
    Returns count of rows written. Sorts by ts ascending — caller is
    responsible for in-memory dedup (see seen_ts in fetch_history_to_csv).

    Previously this function re-read the entire on-disk CSV on every batch
    to dedupe against existing rows, producing O(N²) total work and a
    linearly degrading fetch rate (225K → 141K → ~20K rows/h at 7.8M rows).
    Resume safety is preserved by pre-loading existing timestamps into
    seen_ts ONCE at fetch_history_to_csv start, then dedupe is purely
    in-memory.
    """
    if not rows:
        return 0
    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True).dt.tz_localize(None)
    for col in ("open", "high", "low", "close", "volume_coin", "volume_usd"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"]).drop_duplicates("timestamp").sort_values("timestamp")

    if csv_path.exists() and csv_path.stat().st_size > 0:
        df.to_csv(csv_path, mode="a", header=False, index=False)
    else:
        df.to_csv(csv_path, mode="w", header=True, index=False)
    return len(df)


def fetch_history_to_csv(inst_id: str, bar: str, start_ms: int, end_ms: int,
                          csv_path: Path, progress_every_sec: float = 10.0) -> int:
    """Fetch <bar> candles into csv_path INCREMENTALLY (after each batch).

    Resume-friendly:
      - If csv_path already contains rows, fetch only ts < oldest existing ts.
      - Process can be killed at any moment — already-written rows survive.

    Periodic progress is printed every `progress_every_sec` seconds.

    Returns total number of rows newly written.
    """
    seen_ts: set[int] = set()
    written = 0
    consecutive_empty = 0
    last_progress_t = time.time()

    # If the CSV exists, resume by walking BACKWARD from the oldest existing row.
    # (We always paginate from end → start; resuming means start a new tail before
    # the existing oldest.)
    oldest_existing = _read_oldest_ts_from_csv(csv_path)
    if oldest_existing is not None and oldest_existing > start_ms:
        # Pre-load all existing timestamps into seen_ts ONCE so the per-batch
        # flush no longer needs to read the CSV. Without this, resume sessions
        # would re-fetch already-on-disk rows. With this, dedup is purely
        # in-memory (O(1) set lookup per row) and fetch rate stays constant
        # regardless of file size.
        try:
            existing = pd.read_csv(csv_path, usecols=["timestamp"])
            existing_ms = (pd.to_datetime(existing["timestamp"]).astype("int64") // 1_000_000)
            seen_ts.update(int(x) for x in existing_ms)
            print(f"  resume: pre-loaded {len(seen_ts):,} existing timestamps into in-memory dedup")
        except Exception as e:
            print(f"  resume: failed to pre-load existing timestamps ({e}); continuing without")
        after = oldest_existing  # OKX `after` is exclusive — starts at this ts moving back
        print(f"  resume: oldest existing ts = {pd.to_datetime(oldest_existing, unit='ms')}, "
              f"continuing further back to {pd.to_datetime(start_ms, unit='ms')}")
    else:
        after = end_ms

    while True:
        params = {
            "instId": inst_id,
            "bar": bar,
            "after": str(after),
            "limit": "300",
        }

        ok = False
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                r = requests.get(OKX_BASE + HISTORY_CANDLES_PATH,
                                 params=params, timeout=20)
            except requests.RequestException as e:
                print(f"  net error (attempt {attempt}): {e}", flush=True)
                time.sleep(min(2 ** attempt, 10))
                continue

            if r.status_code == 429:
                print(f"  HTTP 429 rate-limited; sleeping {2 ** attempt}s", flush=True)
                time.sleep(2 ** attempt)
                continue
            if r.status_code != 200:
                print(f"  HTTP {r.status_code}: {r.text[:200]}", flush=True)
                time.sleep(2 ** attempt)
                continue

            body = r.json()
            if body.get("code") == "50011":  # rate limit
                time.sleep(2 ** attempt)
                continue
            if body.get("code") != "0":
                print(f"  API error {body.get('code')}: {body.get('msg')}", flush=True)
                return written

            ok = True
            break

        if not ok:
            print(f"  giving up on {inst_id} after retries", flush=True)
            break

        rows = body.get("data") or []
        time.sleep(REQ_INTERVAL_SEC)

        if not rows:
            consecutive_empty += 1
            if consecutive_empty >= 2:
                break
            after -= 300 * 60 * 60 * 1000
            continue
        consecutive_empty = 0

        # rows are in DESCENDING ts order. Each row:
        # [ts, o, h, l, c, vol_coin, vol_quote, vol_quote_ccy, confirmed]
        batch: list[dict] = []
        oldest_in_batch: int | None = None
        for row in rows:
            ts = int(row[0])
            if ts < start_ms:
                continue
            if ts in seen_ts:
                continue
            seen_ts.add(ts)
            batch.append({
                "timestamp": ts,
                "open": row[1],
                "high": row[2],
                "low": row[3],
                "close": row[4],
                "volume_coin": row[5],
                "volume_usd": row[7],
            })
            oldest_in_batch = ts if oldest_in_batch is None else min(oldest_in_batch, ts)

        # Flush this batch to disk immediately.
        written += _flush_batch_to_csv(batch, csv_path)

        # Periodic progress print.
        now = time.time()
        if now - last_progress_t >= progress_every_sec:
            tail_ts = pd.to_datetime(oldest_in_batch, unit="ms") if oldest_in_batch else "?"
            pct = max(0.0, min(100.0, (end_ms - after) / (end_ms - start_ms) * 100))
            print(f"  [{inst_id}] written={written:,}  reached={tail_ts}  "
                  f"~{pct:.1f}% of window", flush=True)
            last_progress_t = now

        if oldest_in_batch is None:
            break
        if oldest_in_batch <= start_ms:
            break
        after = oldest_in_batch  # paginate further into the past

    return written


def candles_to_dataframe(candles: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(candles)
    if df.empty:
        return df
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True).dt.tz_localize(None)
    for col in ("open", "high", "low", "close", "volume_coin", "volume_usd"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"])
    df = df.drop_duplicates(subset=["timestamp"]).sort_values("timestamp")
    df = df.set_index("timestamp")
    return df


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bar", type=str, default="1H",
                    help="OKX bar size: 1m, 3m, 5m, 15m, 30m, 1H, 2H, 4H, 1D")
    ap.add_argument("--top", type=int, default=100, help="Top N by 24h volume")
    ap.add_argument("--coins", type=str, default=None,
                    help="Explicit comma-separated coin list (e.g. 'BTC,ETH'). "
                         "Overrides --top — fetch only these coins instead of top-N.")
    ap.add_argument("--years", type=float, default=4.0, help="History depth, years")
    ap.add_argument("--out", type=str, default=None,
                    help="Output dir (default: historical_<bar>)")
    args = ap.parse_args()
    if args.out is None:
        args.out = f"historical_{args.bar}"

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    end_ms = int(time.time() * 1000)
    start_ms = end_ms - int(args.years * 365 * 24 * 60 * 60 * 1000)

    print(f"Time window: {pd.to_datetime(start_ms, unit='ms')}  ->  "
          f"{pd.to_datetime(end_ms, unit='ms')}")

    if args.coins:
        # Explicit coin list — skip volume ranking, build instId directly
        wanted = [c.strip().upper() for c in args.coins.split(",") if c.strip()]
        top = [{"instId": f"{c}-USDT-SWAP", "volCcy24h": "0"} for c in wanted]
        print(f"Explicit coin list: {len(top)} instruments — {' '.join(wanted)}")
    else:
        try:
            top = fetch_top_usdt_swaps(args.top)
        except Exception as e:
            print(f"FATAL: {e}", file=sys.stderr)
            return 1

    successes = 0
    skipped = 0
    failures = 0
    for i, t in enumerate(top, 1):
        inst_id = t["instId"]
        coin = inst_id.split("-")[0]
        out_path = out_dir / f"{args.bar}_{coin}_{int(args.years)}y.csv"

        # If file looks fully populated for the requested window, skip.
        # Heuristic: for most bars 1MB ≈ ~10k rows, full 4y has 35k+ rows.
        # If the file already covers start_ms within tolerance, skip.
        if out_path.exists() and out_path.stat().st_size > 5_000:
            existing_oldest = _read_oldest_ts_from_csv(out_path)
            if existing_oldest is not None and existing_oldest <= start_ms + 24*60*60*1000:
                print(f"[{i:>3}/{len(top)}] {coin}: cached at {out_path} "
                      f"(oldest={pd.to_datetime(existing_oldest, unit='ms')}), skip.",
                      flush=True)
                skipped += 1
                continue
            else:
                print(f"[{i:>3}/{len(top)}] {coin}: partial CSV at {out_path}, "
                      f"resuming from oldest={pd.to_datetime(existing_oldest, unit='ms') if existing_oldest else 'unknown'}",
                      flush=True)

        print(f"[{i:>3}/{len(top)}] {coin} ({inst_id}, {args.bar}): fetching...", flush=True)
        t0 = time.time()
        try:
            written = fetch_history_to_csv(inst_id, args.bar, start_ms, end_ms, out_path)
        except KeyboardInterrupt:
            print(f"\nInterrupted by user. Partial CSV preserved at {out_path}.")
            return 130
        except Exception as e:
            print(f"  ERROR fetching {inst_id}: {e}", flush=True)
            failures += 1
            continue

        if written == 0 and not out_path.exists():
            print(f"  WARN: no candles received for {inst_id}, skipping save", flush=True)
            failures += 1
            continue

        elapsed = time.time() - t0
        # Final summary for this coin — re-read to get accurate range.
        try:
            df = pd.read_csv(out_path, parse_dates=["timestamp"], usecols=["timestamp"])
            period = f"{df['timestamp'].min()} -> {df['timestamp'].max()}"
            total_rows = len(df)
        except Exception:
            period = "?"
            total_rows = written
        print(f"  saved {written:,} new rows (total {total_rows:,}) to {out_path}  "
              f"(period {period}, {elapsed:.1f}s)", flush=True)
        successes += 1

    print(f"\nDone. saved={successes}  skipped={skipped}  failed={failures}")
    return 0 if failures == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
