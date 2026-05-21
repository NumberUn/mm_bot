#!/usr/bin/env python3
"""
Step 05: convert all 3 sources to canonical CSV format.

Canonical schema (one row per executed trade):
  ts_ms, side, price, size, order_subtype, position_after, balance_after, source

Sources:
  - local:  <run_dir>/outputs/local_sim_deals.csv   (written by 03 monkey-patch)
  - live:   buy_deals UNION sell_deals from inputs/orders_<COIN>.db
  - shadow: simulator_deals from inputs/orders_<COIN>.db

Outputs:
  <run_dir>/analysis/canonical_local.csv
  <run_dir>/analysis/canonical_live.csv
  <run_dir>/analysis/canonical_shadow.csv

Standalone usage:
  python .claude/skills/compliance-test/scripts/05_extract_canonical.py \
      --run-dir automation/compliance_20260521_103000_BTC
"""
from __future__ import annotations
import argparse
import configparser
import csv
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[4]

CANONICAL_HEADER = [
    "ts_ms", "side", "price", "size", "order_subtype",
    "position_after", "balance_after", "source",
]


def gate(passed: bool, msg: str) -> None:
    label = "[GATE] step 05 " + ("passed: " if passed else "FAILED: ")
    print(label + msg, flush=True)
    if not passed:
        sys.exit(2)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Extract canonical trade CSVs")
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument("--force", action="store_true")
    return p.parse_args()


def parse_utc(s: str) -> int:
    """UTC ISO → ms since epoch."""
    dt = datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def write_canonical(rows, path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(CANONICAL_HEADER)
        n = 0
        for r in rows:
            w.writerow(r)
            n += 1
    return n


def extract_local(local_csv: Path, source_label: str):
    if not local_csv.exists():
        return []
    with local_csv.open() as f:
        r = csv.DictReader(f)
        out = []
        for row in r:
            out.append([
                int(row["ts_ms"]),
                row["side"],
                float(row["price"]),
                float(row["size"]),
                row["order_subtype"],
                float(row["position_after"]),
                float(row["balance_after"]),
                source_label,
            ])
    return out


def extract_live(db_path: Path, source_label: str, ts_min: int, ts_max: int):
    con = sqlite3.connect(db_path)
    cur = con.cursor()
    out = []
    for table, side in (("buy_deals", "buy"), ("sell_deals", "sell")):
        try:
            q = (
                f"SELECT timestamp, price, size, order_type, position_after, balance "
                f"FROM {table} WHERE timestamp BETWEEN ? AND ? ORDER BY timestamp"
            )
            for ts, price, size, order_type, pos_after, bal in cur.execute(q, (ts_min, ts_max)):
                out.append([
                    int(ts), side, float(price), float(size),
                    order_type or "", float(pos_after) if pos_after is not None else 0.0,
                    float(bal) if bal is not None else 0.0,
                    source_label,
                ])
        except sqlite3.OperationalError as e:
            print(f"  WARN: {table}: {e}", flush=True)
    con.close()
    return sorted(out, key=lambda r: r[0])


def extract_shadow(db_path: Path, source_label: str, ts_min: int, ts_max: int):
    con = sqlite3.connect(db_path)
    cur = con.cursor()
    out = []
    try:
        q = (
            "SELECT timestamp, side, price, size, order_type, position_after, balance "
            "FROM simulator_deals WHERE timestamp BETWEEN ? AND ? ORDER BY timestamp"
        )
        for ts, side, price, size, order_type, pos_after, bal in cur.execute(q, (ts_min, ts_max)):
            out.append([
                int(ts), side, float(price), float(size),
                order_type or "", float(pos_after) if pos_after is not None else 0.0,
                float(bal) if bal is not None else 0.0,
                source_label,
            ])
    except sqlite3.OperationalError as e:
        print(f"  WARN: simulator_deals: {e}", flush=True)
    con.close()
    return out


def main() -> int:
    args = parse_args()
    run_dir: Path = args.run_dir
    init_path = run_dir / "compliance_init.ini"
    if not init_path.exists():
        gate(False, f"{init_path} not found")
    cfg = configparser.ConfigParser()
    cfg.read(init_path)

    coin = cfg["META"]["COIN"]
    ts_min = parse_utc(cfg["META"]["TEST_START_UTC"])
    ts_max = parse_utc(cfg["META"]["TEST_STOP_UTC"])

    analysis = run_dir / "analysis"
    local_out = analysis / "canonical_local.csv"
    live_out = analysis / "canonical_live.csv"
    shadow_out = analysis / "canonical_shadow.csv"
    if any(p.exists() for p in (local_out, live_out, shadow_out)) and not args.force:
        gate(False, f"canonical CSVs already exist in {analysis}. Use --force.")

    local_csv = run_dir / "outputs" / "local_sim_deals.csv"
    db_path = run_dir / "inputs" / f"orders_{coin}.db"
    if not db_path.exists():
        gate(False, f"prod DB missing: {db_path} — run 04 first")

    n_local = write_canonical(extract_local(local_csv, "local"), local_out)
    n_live = write_canonical(extract_live(db_path, "live", ts_min, ts_max), live_out)
    n_shadow = write_canonical(extract_shadow(db_path, "shadow", ts_min, ts_max), shadow_out)

    if n_local == 0 and n_live == 0 and n_shadow == 0:
        gate(False, "all three sources are empty")
    print(f"  local={n_local}, live={n_live}, shadow={n_shadow}", flush=True)
    gate(True, f"canonical CSVs written ({n_local}+{n_live}+{n_shadow} rows)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
