#!/usr/bin/env python3
"""
Step 01: download SHORT TF + 1s candles for the test window.

For SHORT TF: appends to the master historical CSV at
  historical_<SHORT_TF>m/<SHORT_TF>m_<COIN>_<N>d_okx.csv
(taking the largest existing N or starting fresh). Then writes the
windowed subset into <run_dir>/inputs/short_tf_window.csv.

For 1s: writes <run_dir>/inputs/sec_window.csv directly.

Uses OKXClient.get_candles. Secrets come from live_configs/secrets.ini.

Standalone usage:
  python .claude/skills/compliance-test/scripts/01_download_candles.py \
      --run-dir automation/compliance_20260521_103000_BTC
"""
from __future__ import annotations
import argparse
import configparser
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd


REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT))


def rel(path) -> str:
    try:
        return str(Path(path).resolve().resolve())
    except ValueError:
        return str(Path(path).resolve())


def gate(passed: bool, msg: str) -> None:
    label = "[GATE] step 01 " + ("passed: " if passed else "FAILED: ")
    print(label + msg, flush=True)
    if not passed:
        sys.exit(2)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Download candles for compliance test")
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument("--force", action="store_true")
    return p.parse_args()


def load_init(run_dir: Path) -> configparser.ConfigParser:
    init_path = run_dir / "compliance_init.ini"
    if not init_path.exists():
        gate(False, f"{init_path} not found — run 00_collect_init_state.py first")
    cfg = configparser.ConfigParser()
    cfg.read(init_path)
    return cfg


def load_live_settings(strategy: str, coin: str) -> tuple[int, dict, dict]:
    live_cfg_path = REPO_ROOT / "live_configs" / f"{strategy}_{coin}.ini"
    secrets_path = REPO_ROOT / "live_configs" / "secrets.ini"
    if not secrets_path.exists():
        gate(False, f"secrets file missing: {secrets_path}")
    live = configparser.ConfigParser()
    live.read(live_cfg_path)
    secrets = configparser.ConfigParser()
    secrets.read(secrets_path)
    short_tf = int(live["SETTINGS"]["SHORT_TIMEFRAME"])
    okx = dict(secrets["OKX"]) if secrets.has_section("OKX") else {}
    settings = {"COIN": coin}
    return short_tf, okx, settings


def parse_utc(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def candles_to_df(candles) -> pd.DataFrame:
    rows = []
    for c in candles:
        rows.append({
            "timestamp": pd.to_datetime(int(c.timestamp), unit="ms"),
            "open": float(c.open),
            "high": float(c.high),
            "low": float(c.low),
            "close": float(c.close),
            "volume_coin": float(c.volume_coin),
            "volume_usd": float(c.volume_usd),
        })
    df = pd.DataFrame(rows)
    df.set_index("timestamp", inplace=True)
    df.sort_index(inplace=True)
    df = df[~df.index.duplicated(keep="last")]
    return df


def download_window(client, timeframe: int, start: datetime, stop: datetime, coin: str) -> pd.DataFrame:
    days = (stop - start).total_seconds() / 86400.0
    days = max(days, 0.01)
    start_str = start.strftime("%Y-%m-%d %H:%M:%S")
    print(f"  fetching tf={timeframe} from {start_str} for {days:.4f} days", flush=True)
    candles = client.get_candles(timeframe=timeframe, days=days, start_date=start_str, symbol=coin)
    df = candles_to_df(candles)
    # Trim to exact window (API returns a bit more on the edges)
    df = df[(df.index >= pd.Timestamp(start.replace(tzinfo=None))) &
            (df.index <= pd.Timestamp(stop.replace(tzinfo=None)))]
    return df


def main() -> int:
    args = parse_args()
    run_dir: Path = args.run_dir
    cfg = load_init(run_dir)

    coin = cfg["META"]["COIN"]
    strategy = cfg["META"]["STRATEGY"]
    start = parse_utc(cfg["META"]["TEST_START_UTC"])
    stop = parse_utc(cfg["META"]["TEST_STOP_UTC"])

    short_tf, okx_creds, live_settings = load_live_settings(strategy, coin)

    short_csv = run_dir / cfg["CANDLES"]["SHORT_CANDLES_CSV"]
    sec_csv = run_dir / cfg["CANDLES"]["SEC_CANDLES_CSV"]
    if (short_csv.exists() or sec_csv.exists()) and not args.force:
        gate(False, f"candle outputs already exist in {run_dir}/inputs/. Use --force to redownload.")

    # OKXClient import (kept inside main to avoid heavy import on --help)
    from clients.okx import OKXClient  # noqa: E402

    print(f"OKX init for symbol={coin}", flush=True)
    client = OKXClient(okx_creds, live_settings, bot=None, candles=None, lite_mode=True)

    # --- SHORT TF ---
    print(f"Downloading SHORT TF ({short_tf}m) window…", flush=True)
    short_df = download_window(client, short_tf, start, stop, coin)
    if short_df.empty:
        gate(False, "SHORT TF download returned 0 candles")
    short_csv.parent.mkdir(parents=True, exist_ok=True)
    short_df.to_csv(short_csv)
    print(f"  wrote {len(short_df)} rows → {short_csv.resolve()}", flush=True)

    # Also append to master historical CSV (idempotent)
    master_dir = REPO_ROOT / f"historical_{short_tf}m"
    master_dir.mkdir(exist_ok=True)
    master_csv = master_dir / f"{short_tf}m_{coin}_window_okx.csv"
    if master_csv.exists():
        existing = pd.read_csv(master_csv, index_col=0, parse_dates=True)
        merged = pd.concat([existing, short_df])
        merged = merged[~merged.index.duplicated(keep="last")].sort_index()
        merged.to_csv(master_csv)
        print(f"  master updated: {master_csv.resolve()} now has {len(merged)} rows", flush=True)
    else:
        short_df.to_csv(master_csv)
        print(f"  master created: {master_csv.resolve()} with {len(short_df)} rows", flush=True)

    # --- 1s ---
    print("Downloading 1s window…", flush=True)
    sec_df = download_window(client, 0, start, stop, coin)  # timeframe=0 → 1s in OKXClient
    if sec_df.empty:
        gate(False, "1s download returned 0 candles")
    sec_csv.parent.mkdir(parents=True, exist_ok=True)
    sec_df.to_csv(sec_csv)
    print(f"  wrote {len(sec_df)} rows → {sec_csv.resolve()}", flush=True)

    try:
        client.close()
    except Exception:
        pass

    gate(True, f"SHORT={len(short_df)} rows, 1s={len(sec_df)} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
