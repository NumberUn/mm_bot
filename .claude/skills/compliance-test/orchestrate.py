#!/usr/bin/env python3
"""
Orchestrator for the compliance-test skill. Runs steps 00→07 in order,
with a gate between each step. Exits non-zero on any gate failure.

Run dir naming: automation/compliance_<YYYYMMDD_HHMMSS>_<COIN>/

Usage:
  python .claude/skills/compliance-test/orchestrate.py \
      --coin BTC --strategy classic \
      --start "2026-05-21T09:17:10" --stop "2026-05-21T10:30:00" \
      --start-balance 475.93 --start-position -0.0018 --start-pos-price 77919.6

Optional:
  --server 18.167.90.81
  --skip-steps 04             (e.g. to skip prod-db scp during dry-run)
  --resume <run_dir>          (re-use existing run dir)
"""
from __future__ import annotations
import argparse
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]  # .../mm_position_bot/
SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Compliance-test orchestrator")
    p.add_argument("--coin", required=True)
    p.add_argument("--strategy", required=True)
    p.add_argument("--start", required=True)
    p.add_argument("--stop", required=True)
    p.add_argument("--server", default="18.167.90.81")
    p.add_argument("--start-balance", required=True, type=float)
    p.add_argument("--start-position", required=True, type=float)
    p.add_argument("--start-pos-price", required=True, type=float)
    p.add_argument("--ssh-key", default="/Users/botnet/Documents/HFTLab/amakeys/my_key_hongkong.pem")
    p.add_argument("--prod-user", default="ubuntu")
    p.add_argument("--prod-db-path", default=None)
    p.add_argument("--pred-cache", default=None)
    p.add_argument("--master-short-csv", default=None,
                   help="Long-lived SHORT TF master CSV (extended in place). "
                        "Defaults to historical_<SHORT_TF>m/<SHORT_TF>m_<COIN>_150d_okx.csv")
    p.add_argument("--tolerance-seconds", default="2, 10, 60, 120")
    p.add_argument(
        "--skip-steps",
        default="",
        help="Comma-separated step numbers to skip (e.g. '04' to skip prod-db scp)",
    )
    p.add_argument(
        "--resume",
        type=Path,
        default=None,
        help="Existing run-dir to resume into (skips step 00, re-uses existing files)",
    )
    return p.parse_args()


def run_step(step_num: str, script: str, run_dir: Path, extra: list[str] | None = None) -> None:
    cmd = [sys.executable, str(SCRIPTS_DIR / script), "--run-dir", str(run_dir)]
    if extra:
        cmd.extend(extra)
    print(f"\n=== step {step_num}: {script} ===", flush=True)
    rc = subprocess.run(cmd, cwd=str(REPO_ROOT)).returncode
    if rc != 0:
        print(f"[ORCHESTRATE] step {step_num} returned {rc} — aborting", flush=True)
        sys.exit(rc)


def main() -> int:
    args = parse_args()
    skip = {s.strip() for s in args.skip_steps.split(",") if s.strip()}

    if args.resume:
        run_dir = args.resume
        if not run_dir.exists():
            print(f"[ORCHESTRATE] --resume dir does not exist: {run_dir}", flush=True)
            return 1
        print(f"[ORCHESTRATE] resuming into {run_dir}", flush=True)
    else:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        run_dir = REPO_ROOT / "automation" / f"compliance_{ts}_{args.coin}"
        run_dir.mkdir(parents=True, exist_ok=True)
        print(f"[ORCHESTRATE] run dir: {run_dir.resolve()}", flush=True)

    if "00" not in skip and not args.resume:
        run_step("00", "00_collect_init_state.py", run_dir, [
            "--coin", args.coin,
            "--strategy", args.strategy,
            "--start", args.start,
            "--stop", args.stop,
            "--server", args.server,
            "--start-balance", str(args.start_balance),
            "--start-position", str(args.start_position),
            "--start-pos-price", str(args.start_pos_price),
            "--ssh-key", args.ssh_key,
            "--prod-user", args.prod_user,
            *(["--prod-db-path", args.prod_db_path] if args.prod_db_path else []),
            *(["--pred-cache", args.pred_cache] if args.pred_cache else []),
            *(["--master-short-csv", args.master_short_csv] if args.master_short_csv else []),
            "--tolerance-seconds", args.tolerance_seconds,
        ])

    for step_num, script in [
        ("01", "01_download_candles.py"),
        ("02", "02_check_candle_integrity.py"),
        ("02b", "02b_align_window_to_grid_trace.py"),
        ("02c", "02c_trim_compute_csv_to_window.py"),
        ("03", "03_run_simulator.py"),
        ("04", "04_download_prod_db.py"),
        ("05", "05_extract_canonical.py"),
        ("06", "06_compare_three_way.py"),
        ("07", "07_generate_report.py"),
    ]:
        if step_num in skip:
            print(f"[ORCHESTRATE] skipping step {step_num}", flush=True)
            continue
        run_step(step_num, script, run_dir)

    print(f"\n[ORCHESTRATE] DONE. Report: {run_dir / 'REPORT.md'}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
