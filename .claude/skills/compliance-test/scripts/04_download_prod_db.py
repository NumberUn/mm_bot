#!/usr/bin/env python3
"""
Step 04: scp orders_<COIN>.db from prod into <run_dir>/inputs/.

The exact command (variables: SERVER_IP, COIN, SSH_KEY, PROD_USER, PROD_DB_PATH):
  scp -i <SSH_KEY> <PROD_USER>@<SERVER_IP>:<PROD_DB_PATH> <run_dir>/inputs/orders_<COIN>.db

Standalone usage:
  python .claude/skills/compliance-test/scripts/04_download_prod_db.py \
      --run-dir automation/compliance_20260521_103000_BTC
"""
from __future__ import annotations
import argparse
import configparser
import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[4]


def gate(passed: bool, msg: str) -> None:
    label = "[GATE] step 04 " + ("passed: " if passed else "FAILED: ")
    print(label + msg, flush=True)
    if not passed:
        sys.exit(2)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Download prod orders DB")
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument("--force", action="store_true")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    run_dir: Path = args.run_dir
    init_path = run_dir / "compliance_init.ini"
    if not init_path.exists():
        gate(False, f"{init_path} not found")
    cfg = configparser.ConfigParser()
    cfg.read(init_path)

    coin = cfg["META"]["COIN"]
    server = cfg["META"]["SERVER_IP"]
    ssh_key = cfg["PROD"]["SSH_KEY"]
    user = cfg["PROD"]["PROD_USER"]
    remote_db = cfg["PROD"]["PROD_DB_PATH"]

    dst = run_dir / "inputs" / f"orders_{coin}.db"
    if dst.exists() and not args.force:
        gate(False, f"{dst} already exists. Use --force to redownload.")
    dst.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "scp",
        "-i", ssh_key,
        "-o", "StrictHostKeyChecking=accept-new",
        f"{user}@{server}:{remote_db}",
        str(dst),
    ]
    print(f"running: {' '.join(cmd)}", flush=True)
    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError as e:
        gate(False, f"scp failed: exit={e.returncode}")
    except FileNotFoundError:
        gate(False, "scp binary not found on PATH")

    if not dst.exists() or dst.stat().st_size == 0:
        gate(False, f"{dst} missing or empty after scp")
    gate(True, f"{dst.resolve()} ({dst.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
