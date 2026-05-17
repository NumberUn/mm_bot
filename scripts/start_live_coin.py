#!/usr/bin/env python3
"""
Launch live main.py for a single coin.

Merges:
  live_configs/<COIN>.ini    (committed, no secrets)
  live_configs/secrets.ini   (gitignored, [TELEGRAM] + [OKX])

into a temp config at .live_pids/<COIN>_<ts>.ini, then runs:
  venv/bin/python main.py <temp_config>

Stores PID + log path under .live_pids/<COIN>.json so stop_live_multi.sh can
find and terminate the process cleanly.

Usage:
    python scripts/start_live_coin.py BTC
    python scripts/start_live_coin.py BTC --dry-run
"""
from __future__ import annotations

import argparse
import configparser
import json
import os
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LIVE_DIR = PROJECT_ROOT / "live_configs"
SECRETS = LIVE_DIR / "secrets.ini"
PID_DIR = PROJECT_ROOT / ".live_pids"
LOG_DIR = PROJECT_ROOT / "logs" / "live"


def _venv_python() -> str:
    cand = PROJECT_ROOT / "venv" / "bin" / "python"
    if cand.exists(): return str(cand)
    cand2 = PROJECT_ROOT / ".venv" / "bin" / "python"
    if cand2.exists(): return str(cand2)
    return sys.executable


def _read_ini(path: Path) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.optionxform = str
    cfg.read(path, encoding="utf-8")
    return cfg


def main() -> int:
    ap = argparse.ArgumentParser(description="Launch live main.py for one coin")
    ap.add_argument("coin", help="Coin symbol, e.g. BTC")
    ap.add_argument("--dry-run", action="store_true",
                    help="Only print the merged config + planned cmd")
    ap.add_argument("--foreground", action="store_true",
                    help="Run in foreground (default: nohup background)")
    args = ap.parse_args()

    # Try the argument as-is first (new <strategy>_<COIN>.ini convention),
    # then fall back to upper-cased (legacy <COIN>.ini for FFT configs).
    coin = args.coin
    coin_cfg_path = LIVE_DIR / f"{coin}.ini"
    if not coin_cfg_path.exists():
        coin_upper = coin.upper()
        alt = LIVE_DIR / f"{coin_upper}.ini"
        if alt.exists():
            coin = coin_upper
            coin_cfg_path = alt
        else:
            print(
                f"ERROR: neither {LIVE_DIR}/{args.coin}.ini nor "
                f"{LIVE_DIR}/{coin_upper}.ini found. Run generate_live_configs.py first.",
                file=sys.stderr,
            )
            return 1
    if not SECRETS.exists():
        print(f"ERROR: {SECRETS} missing. Copy secrets.ini.example and fill in.",
              file=sys.stderr)
        return 1

    coin_cfg = _read_ini(coin_cfg_path)
    secrets = _read_ini(SECRETS)

    # Merge: secrets sections trump (they shouldn't exist in coin_cfg, but defensive).
    merged = configparser.ConfigParser(interpolation=None)
    merged.optionxform = str
    for sec in coin_cfg.sections():
        merged[sec] = {k: v for k, v in coin_cfg[sec].items()}
    for sec in secrets.sections():
        merged[sec] = {k: v for k, v in secrets[sec].items()}

    # Sanity: must have SETTINGS, OKX, TELEGRAM
    for required in ("SETTINGS", "OKX", "TELEGRAM"):
        if required not in merged:
            print(f"ERROR: merged config missing [{required}]", file=sys.stderr)
            return 1

    # Sanity: API key not blank / placeholder
    if "CHANGE_ME" in merged["OKX"].get("api_key", ""):
        print(f"ERROR: secrets.ini still has placeholder values; refusing to launch.",
              file=sys.stderr)
        return 1

    PID_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    ts = int(time.time())
    tmp_cfg = PID_DIR / f"{coin}_{ts}.ini"
    log_path = LOG_DIR / f"{coin}_{ts}.log"
    pid_meta = PID_DIR / f"{coin}.json"

    with open(tmp_cfg, "w") as f:
        merged.write(f)
    # Restrict permissions on the temp config (it has secrets)
    os.chmod(tmp_cfg, 0o600)

    cmd = [_venv_python(), "main.py", str(tmp_cfg)]
    print(f"=== Launch {coin} ===")
    print(f"  config (tmp):  {tmp_cfg}")
    print(f"  log:           {log_path}")
    print(f"  cmd:           {' '.join(cmd)}")
    print(f"  ENV:           {merged['SETTINGS'].get('ENV')}")
    bb = merged['SETTINGS'].get('BASE_BALANCE')
    if bb and float(bb) > 0:
        print(f"  BASE_BALANCE:  ${bb} (static cap)")
    else:
        print(f"  BASE_BALANCE:  <live OKX balance>")
    print(f"  LEVERAGE:      {merged['SETTINGS'].get('LEVERAGE')}")

    if args.dry_run:
        print("[dry-run] not launched. Removing temp config.")
        tmp_cfg.unlink()
        return 0

    if args.foreground:
        return subprocess.call(cmd, cwd=str(PROJECT_ROOT))

    # Background launch: nohup, redirect stdio
    log_fh = open(log_path, "w")
    proc = subprocess.Popen(
        cmd,
        cwd=str(PROJECT_ROOT),
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    # Persist meta for stop_live_multi
    pid_meta.write_text(json.dumps({
        "coin": coin,
        "pid": proc.pid,
        "config": str(tmp_cfg),
        "log": str(log_path),
        "started_at": ts,
    }, indent=2))

    print(f"\n  pid: {proc.pid} (background)")
    print(f"  pid metadata: {pid_meta}")
    print(f"\nMonitor: tail -f {log_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
