#!/usr/bin/env python3
"""Append-friendly fetcher: pull 1m (or any) OHLCV bars from OKX REST and
append to an existing CSV in prod-bot's format.

Why
===
After prod was stopped, our local copy of prod's
`historical_candles_BTC_1m.csv` is frozen at the moment of last scp. For
diagnostics that need 1m bars beyond that cutoff (e.g. VP windows landing
in a compliance period later than the cutoff), we top-up from OKX
history-candles REST.

The CSV must remain compatible with what the bot wrote: prod stores
`volume_coin` in BASE COIN (sz / contract_value, i.e. BTC for BTC-USDT-
SWAP), not in raw exchange contracts. Therefore this script DIVIDES
`row[5]` (vol in contracts) by `--contract-value` (default 0.01 for
BTC-USDT-SWAP) to land in the same units.

`volume_usd` is taken from `row[7]` (volCcyQuote = quote currency volume,
i.e. USDT) — same as the bot's WS aggregator: it accumulates `sz_coin *
px` per trade, which equals exchange's volCcyQuote for the same period.
Verified in experiment 2: prod and REST volume_usd were 100% identical.

The extra `volume` column at the end (legacy duplicate of volume_coin
that main.py writes via `df['volume'] = df['volume_coin']`) is preserved
for backward-compat with prod CSV readers.

Usage
=====
    # Append fresh bars to prod CSV (resume from last ts):
    python3 scripts/fetch_okx_candles_append.py \\
        --csv experiment_2_volume_diff/inputs/prod_historical_candles_BTC_1m.csv \\
        --bar 1m \\
        --end 2026-05-25T12:00:00

    # New CSV from scratch:
    python3 scripts/fetch_okx_candles_append.py \\
        --csv historical_1m/1m_BTC_topup.csv \\
        --bar 1m \\
        --start 2026-05-23T22:58:00 \\
        --end   2026-05-25T12:00:00 \\
        --symbol BTC
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import pandas as pd
import requests


OKX_BASE = "https://www.okx.com"
HISTORY_CANDLES_PATH = "/api/v5/market/history-candles"
REQ_INTERVAL_SEC = 0.12   # ~8 req/s, safe under OKX 20/2s limit
MAX_RETRIES = 5

# prod CSV columns (in this exact order):
CSV_COLS = ["timestamp", "open", "high", "low", "close",
            "volume_coin", "volume_usd", "volume"]


def _read_last_ts(csv: Path) -> pd.Timestamp | None:
    if not csv.exists() or csv.stat().st_size < 50:
        return None
    try:
        df = pd.read_csv(csv, usecols=["timestamp"])
    except Exception as e:
        print(f"  WARN: failed to read existing CSV for resume: {e}")
        return None
    if df.empty:
        return None
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return df["timestamp"].max()


def _fetch_batch(inst_id: str, bar: str, after_ms: int) -> list[list]:
    """One paginated batch (300 rows max), oldest first. Returns raw OKX rows."""
    params = {"instId": inst_id, "bar": bar, "after": str(after_ms), "limit": "300"}
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = requests.get(OKX_BASE + HISTORY_CANDLES_PATH, params=params, timeout=20)
        except requests.RequestException as e:
            print(f"    net error attempt {attempt}: {e}", flush=True)
            time.sleep(min(2 ** attempt, 10))
            continue
        if r.status_code == 429:
            time.sleep(2 ** attempt); continue
        if r.status_code != 200:
            print(f"    HTTP {r.status_code}: {r.text[:200]}", flush=True)
            time.sleep(2 ** attempt); continue
        body = r.json()
        if body.get("code") == "50011":
            time.sleep(2 ** attempt); continue
        if body.get("code") != "0":
            print(f"    API error {body.get('code')}: {body.get('msg')}")
            return []
        rows = body.get("data") or []
        # OKX returns DESCENDING ts order — reverse to ascending
        return list(reversed(rows))
    return []


def main() -> int:
    ap = argparse.ArgumentParser(description="Top-up an OKX-format OHLCV CSV via REST history-candles.")
    ap.add_argument("--csv",   required=True, help="Target CSV (read-write, append).")
    ap.add_argument("--bar",   default="1m", help="OKX bar (1m/3m/5m/15m/30m/1H/2H/4H/1D).")
    ap.add_argument("--symbol", default="BTC", help="Coin symbol (used as <SYMBOL>-USDT-SWAP).")
    ap.add_argument("--start", help="UTC ISO start (inclusive). If omitted and CSV exists, resumes from last ts. If both omitted, errors.")
    ap.add_argument("--end",   help="UTC ISO end (inclusive). Default: now.")
    ap.add_argument("--contract-value", type=float, default=0.01,
                    help="Contract size in BASE COIN (default 0.01 = BTC-USDT-SWAP). "
                         "row[5] / contract_value = BASE COIN volume (= prod CSV format).")
    args = ap.parse_args()

    csv = Path(args.csv)
    inst_id = f"{args.symbol}-USDT-SWAP"

    # Determine fetch window
    if args.start:
        start_ts = pd.Timestamp(args.start)
    else:
        last_ts = _read_last_ts(csv)
        if last_ts is None:
            print(f"ABORT: no existing CSV at {csv} and no --start specified. Provide --start.")
            return 2
        start_ts = last_ts + pd.Timedelta(minutes=1)  # next bar after last
        print(f"  resuming from last_ts={last_ts} (start={start_ts})")

    end_ts = pd.Timestamp(args.end) if args.end else pd.Timestamp.utcnow().floor("min")
    print(f"=== fetch_okx_candles_append ===")
    print(f"  inst_id={inst_id}  bar={args.bar}  window=[{start_ts} .. {end_ts}]")
    print(f"  target CSV={csv}")
    print(f"  contract_value={args.contract_value} (volume_coin = row[5]/{args.contract_value})")

    if start_ts > end_ts:
        print(f"  ABORT: start_ts > end_ts — nothing to fetch.")
        return 0

    start_ms = int(start_ts.value // 1_000_000)
    end_ms   = int(end_ts.value   // 1_000_000)

    # OKX `after` is exclusive — but we paginate forward, starting from one
    # step before start_ts; we'll filter the returned batch to >= start_ms.
    after = start_ms  # OKX treats as "give me rows with ts < after", so we start at start and go forward
    # Actually OKX `after` returns rows with ts < after (DESC). For incremental
    # forward fetch we use `before` parameter; but the helper structure of
    # most repo scripts uses `after` walking back. Simpler approach: fetch
    # the whole window in one direction.
    # Switch to `before` for forward fetch:
    fetched: dict[int, list] = {}
    cursor_ms = end_ms + 60_000  # one min past end, OKX `after=` returns ts < after
    while True:
        params = {"instId": inst_id, "bar": args.bar, "after": str(cursor_ms), "limit": "300"}
        ok = False
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                r = requests.get(OKX_BASE + HISTORY_CANDLES_PATH, params=params, timeout=20)
            except requests.RequestException as e:
                print(f"    net error attempt {attempt}: {e}", flush=True)
                time.sleep(min(2 ** attempt, 10)); continue
            if r.status_code == 429:
                time.sleep(2 ** attempt); continue
            if r.status_code != 200:
                print(f"    HTTP {r.status_code}: {r.text[:200]}", flush=True)
                time.sleep(2 ** attempt); continue
            body = r.json()
            if body.get("code") == "50011":
                time.sleep(2 ** attempt); continue
            if body.get("code") != "0":
                print(f"    API error {body.get('code')}: {body.get('msg')}")
                break
            ok = True
            break
        if not ok:
            break
        rows = body.get("data") or []
        time.sleep(REQ_INTERVAL_SEC)
        if not rows:
            break
        # rows are DESC. Save the oldest_ts in this batch to paginate further back.
        oldest_in_batch = None
        for row in rows:
            ts_ms = int(row[0])
            if ts_ms < start_ms:
                continue
            if ts_ms > end_ms:
                continue
            if ts_ms in fetched:
                continue
            fetched[ts_ms] = row
            oldest_in_batch = ts_ms if oldest_in_batch is None else min(oldest_in_batch, ts_ms)
        if len(fetched) % 1500 == 0 and len(fetched):
            sample_ts = pd.to_datetime(min(fetched.keys()), unit="ms")
            print(f"    fetched={len(fetched):,}  oldest={sample_ts}")
        if oldest_in_batch is None:
            # this batch had nothing in window; move cursor older still
            cursor_ms -= 300 * 60 * 1000  # 300 1m bars worth
            if cursor_ms <= start_ms:
                break
            continue
        if oldest_in_batch <= start_ms:
            break
        cursor_ms = oldest_in_batch  # paginate further back (toward start_ms)

    print(f"\n  fetched {len(fetched)} new rows")
    if not fetched:
        print("  nothing to append.")
        return 0

    # Build dataframe in prod-CSV format
    rows_sorted = sorted(fetched.values(), key=lambda r: int(r[0]))
    records = []
    for r in rows_sorted:
        ts_ms = int(r[0])
        vol_contracts = float(r[5])
        vol_coin = vol_contracts * args.contract_value  # BASE COIN units (= prod CSV format)
        vol_usd  = float(r[7])
        rec = {
            "timestamp":   pd.to_datetime(ts_ms, unit="ms").strftime("%Y-%m-%d %H:%M:%S"),
            "open":        float(r[1]),
            "high":        float(r[2]),
            "low":         float(r[3]),
            "close":       float(r[4]),
            "volume_coin": vol_coin,
            "volume_usd":  vol_usd,
            "volume":      vol_coin,   # legacy duplicate column (= volume_coin)
        }
        records.append(rec)
    df_new = pd.DataFrame(records, columns=CSV_COLS)
    print(f"  new rows: first={df_new['timestamp'].iloc[0]}  last={df_new['timestamp'].iloc[-1]}")

    # Append or create
    if csv.exists() and csv.stat().st_size > 0:
        # Read existing header to confirm column compatibility (don't read full file)
        existing_cols = pd.read_csv(csv, nrows=0).columns.tolist()
        if existing_cols != CSV_COLS:
            # The user's prod CSV may have 8 cols including 'volume' OR 7 without —
            # be tolerant. If 'volume' missing in existing, drop it from new rows too.
            if "volume" in existing_cols and "volume" not in df_new.columns:
                pass  # impossible
            if "volume" not in existing_cols and "volume" in df_new.columns:
                print(f"  existing CSV has cols={existing_cols} (no 'volume' col) — dropping 'volume' from new rows")
                df_new = df_new[[c for c in CSV_COLS if c != "volume"]]
        # Dedup against any existing rows with same ts
        last_ts = _read_last_ts(csv)
        if last_ts is not None:
            df_new["__ts"] = pd.to_datetime(df_new["timestamp"])
            df_new = df_new[df_new["__ts"] > last_ts].drop(columns=["__ts"])
            print(f"  after dedup vs existing CSV's last_ts={last_ts}: {len(df_new)} new rows")
        if len(df_new) == 0:
            print("  nothing new after dedup.")
            return 0
        df_new.to_csv(csv, mode="a", header=False, index=False)
        print(f"  appended {len(df_new)} rows to {csv}")
    else:
        csv.parent.mkdir(parents=True, exist_ok=True)
        df_new.to_csv(csv, mode="w", header=True, index=False)
        print(f"  created new CSV: {csv} ({len(df_new)} rows)")

    return 0


if __name__ == "__main__":
    sys.exit(main())
