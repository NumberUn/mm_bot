#!/usr/bin/env python3
"""
Step 00: collect init state into compliance_init.ini.

Inputs come from CLI args. The script:
  - validates them
  - reads current HEAD-sha from git
  - writes <run_dir>/compliance_init.ini with [META], [INIT], [CANDLES], [PROD], [COMPARE] sections
  - copies live_configs/<strategy>_<COIN>.ini into <run_dir>/live_config_snapshot.ini
  - writes <run_dir>/META.md with a human-readable summary

Standalone usage:
  python .claude/skills/compliance-test/scripts/00_collect_init_state.py \
      --run-dir automation/compliance_20260521_103000_BTC \
      --coin BTC --strategy classic \
      --start 2026-05-21T09:17:10 --stop 2026-05-21T10:30:00 \
      --server 18.167.90.81 \
      --start-balance 475.93 --start-position -0.0018 --start-pos-price 77919.6
"""
from __future__ import annotations
import argparse
import configparser
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[4]  # .../mm_position_bot/


def rel(path) -> str:
    """Return path relative to REPO_ROOT if possible, else absolute."""
    try:
        return str(Path(path).resolve().resolve())
    except ValueError:
        return str(Path(path).resolve())


def gate(passed: bool, msg: str) -> None:
    label = "[GATE] step 00 " + ("passed: " if passed else "FAILED: ")
    print(label + msg, flush=True)
    if not passed:
        sys.exit(2)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Collect compliance-test init state")
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument("--coin", required=True)
    p.add_argument("--strategy", required=True)
    p.add_argument("--start", required=True, help="UTC start, YYYY-MM-DDTHH:MM:SS")
    p.add_argument("--stop", required=True, help="UTC stop, YYYY-MM-DDTHH:MM:SS")
    p.add_argument("--server", default="18.167.90.81")
    p.add_argument("--start-balance", required=True, type=float)
    p.add_argument("--start-position", required=True, type=float)
    p.add_argument("--start-pos-price", required=True, type=float)
    p.add_argument(
        "--ssh-key",
        default="/Users/botnet/Documents/HFTLab/amakeys/my_key_hongkong.pem",
    )
    p.add_argument("--prod-user", default="ubuntu")
    p.add_argument(
        "--prod-db-path",
        default=None,
        help="Defaults to /home/ubuntu/mm_position_bot/orders_<COIN>.db",
    )
    p.add_argument(
        "--pred-cache",
        default=None,
        help="Defaults to pred_cache_<COIN>_1-15-60-240_okx_verify.db",
    )
    p.add_argument(
        "--master-short-csv",
        default=None,
        help="Long-lived SHORT TF master CSV (extended in place). "
             "Defaults to historical_<SHORT_TF>m/<SHORT_TF>m_<COIN>_150d_okx.csv",
    )
    p.add_argument(
        "--tolerance-seconds",
        default="2, 10, 60, 120",
        help="Comma-separated tolerance windows in seconds",
    )
    p.add_argument("--force", action="store_true", help="Overwrite existing init file")
    return p.parse_args()


def head_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, text=True
        ).strip()
    except subprocess.CalledProcessError:
        return "UNKNOWN"


def validate_utc(label: str, value: str) -> str:
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        gate(False, f"{label} not parseable as YYYY-MM-DDTHH:MM:SS: {value!r}")
    return value


def main() -> int:
    args = parse_args()
    run_dir: Path = args.run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "inputs").mkdir(exist_ok=True)
    (run_dir / "outputs").mkdir(exist_ok=True)
    (run_dir / "analysis").mkdir(exist_ok=True)

    init_path = run_dir / "compliance_init.ini"
    if init_path.exists() and not args.force:
        gate(False, f"{init_path} already exists. Use --force to overwrite.")

    validate_utc("--start", args.start)
    validate_utc("--stop", args.stop)
    if args.stop <= args.start:
        gate(False, f"--stop ({args.stop}) must be > --start ({args.start})")

    live_cfg = REPO_ROOT / "live_configs" / f"{args.strategy}_{args.coin}.ini"
    if not live_cfg.exists():
        gate(False, f"Live config not found: {live_cfg}")
    shutil.copy(live_cfg, run_dir / "live_config_snapshot.ini")

    pred_cache = args.pred_cache or f"pred_cache_{args.coin}_1-15-60-240_okx_verify.db"
    prod_db = args.prod_db_path or f"/home/ubuntu/mm_position_bot/orders_{args.coin}.db"

    # Master SHORT TF: prefer existing 150d_okx, fall back to bare default.
    # The actual SHORT_TIMEFRAME minutes is read from live_config_snapshot
    # by downstream steps; here we just pick a default master path consistent
    # with the existing 1m/15m/etc. naming convention used by other configs.
    live_snap = configparser.ConfigParser()
    live_snap.read(live_cfg)
    short_tf_min = int(live_snap["SETTINGS"]["SHORT_TIMEFRAME"])
    default_master = f"historical_{short_tf_min}m/{short_tf_min}m_{args.coin}_150d_okx.csv"
    master_short_csv = args.master_short_csv or default_master

    cfg = configparser.ConfigParser()
    cfg["META"] = {
        "HEAD_SHA": head_sha(),
        "TEST_START_UTC": args.start,
        "TEST_STOP_UTC": args.stop,
        "COIN": args.coin,
        "STRATEGY": args.strategy,
        "SERVER_IP": args.server,
    }
    cfg["INIT"] = {
        "START_BALANCE": f"{args.start_balance}",
        "START_POSITION": f"{args.start_position}",
        "START_POS_PRICE": f"{args.start_pos_price}",
    }
    cfg["CANDLES"] = {
        "MASTER_SHORT_CSV": master_short_csv,
        "SHORT_CANDLES_CSV": "inputs/short_tf_window.csv",
        "SEC_CANDLES_CSV": "inputs/sec_window.csv",
        "PRED_CACHE_PATH": pred_cache,
    }
    cfg["PROD"] = {
        "SSH_KEY": args.ssh_key,
        "PROD_USER": args.prod_user,
        "PROD_DB_PATH": prod_db,
    }
    cfg["COMPARE"] = {
        "TOLERANCE_SECONDS": args.tolerance_seconds,
        "MATCH_PRICE_EPS_BPS": "1",
        "MATCH_SIZE_EPS": "0.0",
    }
    with init_path.open("w") as f:
        cfg.write(f)

    meta_md = run_dir / "META.md"
    meta_md.write_text(
        f"# Compliance test {args.coin} {args.strategy}\n\n"
        f"- HEAD: `{cfg['META']['HEAD_SHA']}`\n"
        f"- Window: `{args.start}` → `{args.stop}` (UTC)\n"
        f"- Server: `{args.server}`\n"
        f"- Init: balance=`{args.start_balance}`, pos=`{args.start_position}`, "
        f"pos_price=`{args.start_pos_price}`\n"
        f"- Generated by: `00_collect_init_state.py`\n"
    )

    gate(True, f"wrote {rel(init_path)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
