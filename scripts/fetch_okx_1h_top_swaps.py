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


def fetch_history(inst_id: str, bar: str, start_ms: int, end_ms: int) -> list[dict]:
    """Fetch <bar> candles in [start_ms, end_ms]. Paginates backward via 'after'."""
    candles: list[dict] = []
    seen_ts: set[int] = set()
    after = end_ms
    consecutive_empty = 0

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
                print(f"  net error (attempt {attempt}): {e}")
                time.sleep(min(2 ** attempt, 10))
                continue

            if r.status_code == 429:
                print(f"  HTTP 429 rate-limited; sleeping {2 ** attempt}s")
                time.sleep(2 ** attempt)
                continue
            if r.status_code != 200:
                print(f"  HTTP {r.status_code}: {r.text[:200]}")
                time.sleep(2 ** attempt)
                continue

            body = r.json()
            if body.get("code") == "50011":  # rate limit
                time.sleep(2 ** attempt)
                continue
            if body.get("code") != "0":
                print(f"  API error {body.get('code')}: {body.get('msg')}")
                return candles

            ok = True
            break

        if not ok:
            print(f"  giving up on {inst_id} after retries")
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
        oldest_in_batch = None
        for row in rows:
            ts = int(row[0])
            if ts < start_ms:
                continue
            if ts in seen_ts:
                continue
            seen_ts.add(ts)
            candles.append({
                "timestamp": ts,
                "open": row[1],
                "high": row[2],
                "low": row[3],
                "close": row[4],
                "volume_coin": row[5],
                "volume_usd": row[7],
            })
            oldest_in_batch = ts if oldest_in_batch is None else min(oldest_in_batch, ts)

        if oldest_in_batch is None:
            break
        if oldest_in_batch <= start_ms:
            break
        after = oldest_in_batch  # paginate further into the past

    return candles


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

        if out_path.exists() and out_path.stat().st_size > 5_000:
            print(f"[{i:>3}/{len(top)}] {coin}: cached at {out_path}, skip.")
            skipped += 1
            continue

        print(f"[{i:>3}/{len(top)}] {coin} ({inst_id}, {args.bar}): fetching...")
        t0 = time.time()
        try:
            candles = fetch_history(inst_id, args.bar, start_ms, end_ms)
        except Exception as e:
            print(f"  ERROR fetching {inst_id}: {e}")
            failures += 1
            continue

        if not candles:
            print(f"  WARN: no candles received for {inst_id}, skipping save")
            failures += 1
            continue

        df = candles_to_dataframe(candles)
        if df.empty:
            print(f"  WARN: empty dataframe after parsing {inst_id}")
            failures += 1
            continue

        df.to_csv(out_path, index_label="timestamp")
        elapsed = time.time() - t0
        print(f"  saved {len(df):,} bars to {out_path}  "
              f"(period {df.index[0]} -> {df.index[-1]}, {elapsed:.1f}s)")
        successes += 1

    print(f"\nDone. saved={successes}  skipped={skipped}  failed={failures}")
    return 0 if failures == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
