#!/usr/bin/env python3
"""
Step 01: extend the SHORT TF master CSV with new candles, and download
the 1s window for the test period.

CRITICAL: this script MUST NOT touch the OKX private API. The live bot is
running on the same account; importing clients/okx.OKXClient triggers
cancel_all_orders / cancel_all_algo_orders in its constructor, which would
wipe live limit orders mid-session.

So this script bypasses OKXClient entirely and uses the OKX public REST
endpoint /api/v5/market/history-candles with pure stdlib urllib. No
credentials needed. instId = "<COIN>-USDT-SWAP" (perpetual swap, matches
what the live bot trades).

Inputs (from compliance_init.ini [CANDLES]):
  - MASTER_SHORT_CSV    long-lived SHORT TF CSV at repo root
                        (e.g. historical_1m/1m_BTC_150d_okx.csv)
  - SHORT_CANDLES_CSV   per-run window slice for integrity check
  - SEC_CANDLES_CSV     per-run 1s window

Outputs:
  <REPO_ROOT>/<MASTER_SHORT_CSV>       — extended in place (idempotent)
  <run_dir>/<SHORT_CANDLES_CSV>        — master sliced to [start, stop]
  <run_dir>/<SEC_CANDLES_CSV>          — 1s for [start, stop]

Standalone usage:
  python .claude/skills/compliance-test/scripts/01_download_candles.py \
      --run-dir automation/compliance_20260521_114611_BTC
"""
from __future__ import annotations
import argparse
import configparser
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd


REPO_ROOT = Path(__file__).resolve().parents[4]

OKX_BASE = "https://www.okx.com"
OKX_HISTORY_CANDLES = "/api/v5/market/history-candles"
USER_AGENT = "compliance-test/0.1"
MAX_LIMIT_PER_REQ = 100              # OKX cap for history-candles
RATE_LIMIT_PAUSE_S = 0.12            # ~8 req/s, safely under 20 req/2s limit
MAX_RETRIES_PER_REQ = 6


def gate(passed: bool, msg: str) -> None:
    label = "[GATE] step 01 " + ("passed: " if passed else "FAILED: ")
    print(label + msg, flush=True)
    if not passed:
        sys.exit(2)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Download candles via OKX public REST")
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument("--force", action="store_true")
    p.add_argument(
        "--inst-suffix",
        default="USDT-SWAP",
        help="OKX instrument suffix after <COIN>-. Default 'USDT-SWAP' (perpetual swap).",
    )
    return p.parse_args()


def load_init(run_dir: Path) -> configparser.ConfigParser:
    init_path = run_dir / "compliance_init.ini"
    if not init_path.exists():
        gate(False, f"{init_path} not found — run 00 first")
    cfg = configparser.ConfigParser()
    cfg.read(init_path)
    return cfg


def parse_utc(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def http_get_json(url: str) -> dict:
    """GET with UA header, retry+backoff on 429/5xx/network errors."""
    last_err: Exception | None = None
    for attempt in range(MAX_RETRIES_PER_REQ):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read().decode()
            data = json.loads(body)
            if data.get("code") != "0":
                msg = f"OKX error code={data.get('code')} msg={data.get('msg')!r}"
                if data.get("code") in ("50011", "50026"):
                    last_err = RuntimeError(msg)
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise RuntimeError(msg)
            return data
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as e:
            status = getattr(e, "code", None)
            last_err = e
            if status is not None and 400 <= status < 500 and status != 429:
                raise
            time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"http_get_json: exhausted retries: {last_err!r}")


def fetch_candles(inst_id: str, bar: str, start_ms: int, stop_ms: int) -> pd.DataFrame:
    """
    Fetch all confirmed candles for inst_id in window [start_ms, stop_ms].
    Newest-first batches of up to 100; we paginate backwards via 'after'
    until oldest_ts in batch <= start_ms.
    """
    print(f"  fetching inst={inst_id} bar={bar} "
          f"window=[{datetime.fromtimestamp(start_ms/1000, tz=timezone.utc)} … "
          f"{datetime.fromtimestamp(stop_ms/1000, tz=timezone.utc)}]", flush=True)
    rows: list[list] = []
    after = stop_ms + 1
    n_requests = 0
    while True:
        url = (f"{OKX_BASE}{OKX_HISTORY_CANDLES}"
               f"?instId={inst_id}&bar={bar}&after={after}&limit={MAX_LIMIT_PER_REQ}")
        data = http_get_json(url)
        batch = data.get("data") or []
        n_requests += 1
        if not batch:
            break
        rows.extend(batch)
        oldest_ts = int(batch[-1][0])
        if oldest_ts <= start_ms:
            break
        after = oldest_ts
        if n_requests % 20 == 0:
            print(f"    …{n_requests} requests, {len(rows)} raw rows so far "
                  f"(oldest_ts={oldest_ts})", flush=True)
        time.sleep(RATE_LIMIT_PAUSE_S)

    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume_coin", "volume_usd"])

    parsed = []
    for r in rows:
        ts = int(r[0])
        if ts < start_ms or ts > stop_ms:
            continue
        if len(r) >= 9 and r[8] != "1":
            continue
        parsed.append({
            "timestamp": pd.to_datetime(ts, unit="ms"),
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
            "volume_coin": float(r[6]),
            "volume_usd": float(r[7]),
        })
    df = pd.DataFrame(parsed)
    if df.empty:
        return df
    df.set_index("timestamp", inplace=True)
    df = df[~df.index.duplicated(keep="last")]
    df.sort_index(inplace=True)
    return df


def load_short_tf_from_snapshot(run_dir: Path) -> int:
    snap = configparser.ConfigParser()
    snap.read(run_dir / "live_config_snapshot.ini")
    return int(snap["SETTINGS"]["SHORT_TIMEFRAME"])


def extend_master(master_path: Path, inst_id: str, short_tf_min: int, stop_ms: int) -> pd.DataFrame:
    """
    Append candles to master up through stop_ms. If master is missing,
    fail loudly with a helpful message — bootstrapping a long-history
    master is the user's job (use fetch_historical_data.py etc.).
    """
    if not master_path.exists():
        gate(False,
             f"master not found: {master_path}\n"
             f"  Bootstrap it first via the existing fetch tooling, e.g.:\n"
             f"  python fetch_historical_data.py  # writes historical_<TF>m/<TF>m_<COIN>_<N>d_okx.csv\n"
             f"  Then re-run this step.")
    existing = pd.read_csv(master_path, index_col=0, parse_dates=True)
    existing.sort_index(inplace=True)
    existing = existing[~existing.index.duplicated(keep="last")]

    last_ts = int(existing.index[-1].timestamp() * 1000)
    period_ms = short_tf_min * 60 * 1000
    fetch_from = last_ts + period_ms
    if fetch_from > stop_ms:
        print(f"  master already covers stop ({datetime.fromtimestamp(last_ts/1000, tz=timezone.utc)} "
              f">= {datetime.fromtimestamp(stop_ms/1000, tz=timezone.utc)}), nothing to fetch", flush=True)
        return existing

    print(f"  master last={datetime.fromtimestamp(last_ts/1000, tz=timezone.utc)}, "
          f"extending to {datetime.fromtimestamp(stop_ms/1000, tz=timezone.utc)}", flush=True)
    new = fetch_candles(inst_id, f"{short_tf_min}m", fetch_from, stop_ms)
    if new.empty:
        print(f"  fetch returned 0 new bars (already up-to-date or window in the future)", flush=True)
        return existing
    merged = pd.concat([existing, new])
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
    merged.to_csv(master_path)
    print(f"  master extended: +{len(merged) - len(existing)} bars → {len(merged)} total "
          f"({master_path.resolve()})", flush=True)
    return merged


def main() -> int:
    args = parse_args()
    run_dir: Path = args.run_dir
    cfg = load_init(run_dir)

    coin = cfg["META"]["COIN"]
    start = parse_utc(cfg["META"]["TEST_START_UTC"])
    stop = parse_utc(cfg["META"]["TEST_STOP_UTC"])
    start_ms = int(start.timestamp() * 1000)
    stop_ms = int(stop.timestamp() * 1000)

    short_tf = load_short_tf_from_snapshot(run_dir)
    inst_id = f"{coin}-{args.inst_suffix}"

    master_rel = cfg["CANDLES"]["MASTER_SHORT_CSV"]
    master_path = (REPO_ROOT / master_rel).resolve()
    short_csv = run_dir / cfg["CANDLES"]["SHORT_CANDLES_CSV"]
    sec_csv = run_dir / cfg["CANDLES"]["SEC_CANDLES_CSV"]
    if (short_csv.exists() or sec_csv.exists()) and not args.force:
        gate(False, f"per-run candle outputs already exist in {run_dir}/inputs/. Use --force.")
    short_csv.parent.mkdir(parents=True, exist_ok=True)

    # --- SHORT TF: extend master + slice window ---
    print(f"Extending master SHORT TF ({short_tf}m) for {inst_id}…", flush=True)
    master = extend_master(master_path, inst_id, short_tf, stop_ms)

    window_slice = master[(master.index >= pd.Timestamp(start.replace(tzinfo=None))) &
                          (master.index <= pd.Timestamp(stop.replace(tzinfo=None)))]
    if window_slice.empty:
        gate(False, f"after extending master, window slice is empty — check timestamps")
    window_slice.to_csv(short_csv)
    print(f"  window slice ({len(window_slice)} bars) → {short_csv.resolve()}", flush=True)

    # --- 1s window ---
    print(f"Downloading 1s for {inst_id}…", flush=True)
    sec_df = fetch_candles(inst_id, "1s", start_ms, stop_ms)
    if sec_df.empty:
        gate(False, f"1s returned 0 candles for {inst_id}")
    sec_df.to_csv(sec_csv)
    print(f"  wrote {len(sec_df)} rows → {sec_csv.resolve()}", flush=True)

    gate(True, f"master={len(master)} bars, window={len(window_slice)} bars, "
               f"1s={len(sec_df)} rows (public REST, no private API)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
