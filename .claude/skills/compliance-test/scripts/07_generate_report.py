#!/usr/bin/env python3
"""
Step 07: write minimal REPORT.md.

No narrative. Just metadata + summary table + paths to per-pair-per-tolerance
diff CSVs. Interpretation is the user's job.

Standalone usage:
  python .claude/skills/compliance-test/scripts/07_generate_report.py \
      --run-dir automation/compliance_20260521_103000_BTC
"""
from __future__ import annotations
import argparse
import configparser
import csv
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[4]


def gate(passed: bool, msg: str) -> None:
    label = "[GATE] step 07 " + ("passed: " if passed else "FAILED: ")
    print(label + msg, flush=True)
    if not passed:
        sys.exit(2)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Generate REPORT.md")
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

    report_path = run_dir / "REPORT.md"
    if report_path.exists() and not args.force:
        gate(False, f"{report_path} exists. Use --force.")

    summary_csv = run_dir / "analysis" / "summary.csv"
    if not summary_csv.exists():
        gate(False, f"{summary_csv} not found — run 06 first")

    rows = []
    with summary_csv.open() as f:
        r = csv.DictReader(f)
        for row in r:
            rows.append(row)

    lines = []
    lines.append(f"# Compliance test {cfg['META']['COIN']} {cfg['META']['STRATEGY']}\n")
    lines.append("## Metadata\n")
    lines.append(f"- HEAD: `{cfg['META']['HEAD_SHA']}`")
    lines.append(f"- Window UTC: `{cfg['META']['TEST_START_UTC']}` → `{cfg['META']['TEST_STOP_UTC']}`")
    lines.append(f"- Server: `{cfg['META']['SERVER_IP']}`")
    lines.append(f"- Init: balance=`{cfg['INIT']['START_BALANCE']}`, "
                 f"position=`{cfg['INIT']['START_POSITION']}`, "
                 f"pos_price=`{cfg['INIT']['START_POS_PRICE']}`\n")
    lines.append("## Match summary\n")
    lines.append("| pair | tol_s | matched | only_a | only_b | total_a | total_b |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for r in rows:
        lines.append(
            f"| {r['pair']} | {r['tol_s']} | {r['matched']} | "
            f"{r['only_a']} | {r['only_b']} | {r['total_a']} | {r['total_b']} |"
        )
    lines.append("")
    lines.append("## Files\n")
    lines.append("Canonical CSVs:")
    lines.append("- `analysis/canonical_local.csv`")
    lines.append("- `analysis/canonical_live.csv`")
    lines.append("- `analysis/canonical_shadow.csv`")
    lines.append("")
    lines.append("Per-pair-per-tolerance diff CSVs (columns: "
                 "`ts_a_ms, ts_b_ms, side, price_a, price_b, size_a, size_b, "
                 "dt_ms, dprice_bps, dsize, match_status`):")
    seen = set()
    for r in rows:
        name = f"diff_{r['pair']}_tol{r['tol_s']}s.csv"
        if name in seen:
            continue
        seen.add(name)
        lines.append(f"- `analysis/{name}`")
    lines.append("")
    lines.append("Aggregate:")
    lines.append("- `analysis/summary.csv`")
    lines.append("")
    lines.append("## Inputs (for reproducibility)\n")
    lines.append(f"- `compliance_init.ini`")
    lines.append(f"- `live_config_snapshot.ini`")
    lines.append(f"- `runtime_sim_config.ini`")
    lines.append(f"- `inputs/short_tf_window.csv`")
    lines.append(f"- `inputs/sec_window.csv`")
    lines.append(f"- `inputs/orders_{cfg['META']['COIN']}.db`")

    report_path.write_text("\n".join(lines) + "\n")
    gate(True, f"{report_path.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
