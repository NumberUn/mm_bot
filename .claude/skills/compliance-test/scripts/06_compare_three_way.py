#!/usr/bin/env python3
"""
Step 06: 3-way diff at multiple tolerance windows.

For each pair (local_vs_live, local_vs_shadow, shadow_vs_live) and each
tolerance N from [COMPARE] TOLERANCE_SECONDS, produces:

  diff_<pair>_tol<N>s.csv with columns:
    ts_a_ms, ts_b_ms, side, price_a, price_b, size_a, size_b,
    dt_ms, dprice_bps, dsize, match_status

  match_status ∈ {matched, only_in_a, only_in_b}

Matching rule (greedy, A→B): for each A trade in chronological order, pick
the earliest unmatched B trade where
  side_a == side_b
  AND |price_a - price_b| / price_a * 10000 <= MATCH_PRICE_EPS_BPS
  AND |size_a - size_b| <= MATCH_SIZE_EPS
  AND |ts_a_ms - ts_b_ms| <= tolerance_seconds * 1000

Also writes analysis/summary.csv aggregating:
  pair, tol_s, matched, only_a, only_b, total_a, total_b

Standalone usage:
  python .claude/skills/compliance-test/scripts/06_compare_three_way.py \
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
    label = "[GATE] step 06 " + ("passed: " if passed else "FAILED: ")
    print(label + msg, flush=True)
    if not passed:
        sys.exit(2)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="3-way trade diff")
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument("--force", action="store_true")
    return p.parse_args()


def load_canonical(path: Path):
    if not path.exists():
        return []
    out = []
    with path.open() as f:
        r = csv.DictReader(f)
        for row in r:
            out.append({
                "ts_ms": int(row["ts_ms"]),
                "side": row["side"],
                "price": float(row["price"]),
                "size": float(row["size"]),
                "subtype": row.get("order_subtype", ""),
            })
    out.sort(key=lambda d: d["ts_ms"])
    return out


def match_pair(a, b, tol_ms: int, price_eps_bps: float, size_eps: float):
    """
    Greedy match in A's chronological order. Returns:
      matches: list of (idx_a, idx_b, dt_ms, dprice_bps, dsize)
      only_a:  list of idx_a
      only_b:  list of idx_b  (unmatched after pass)
    """
    used_b = [False] * len(b)
    matches = []
    only_a = []
    for ia, ra in enumerate(a):
        candidate = -1
        best_dt = None
        for ib, rb in enumerate(b):
            if used_b[ib]:
                continue
            if rb["side"] != ra["side"]:
                continue
            dt = abs(ra["ts_ms"] - rb["ts_ms"])
            if dt > tol_ms:
                continue
            if ra["price"] == 0:
                continue
            dprice_bps = abs(ra["price"] - rb["price"]) / ra["price"] * 10000.0
            if dprice_bps > price_eps_bps:
                continue
            if abs(ra["size"] - rb["size"]) > size_eps:
                continue
            if best_dt is None or dt < best_dt:
                best_dt = dt
                candidate = ib
        if candidate == -1:
            only_a.append(ia)
        else:
            used_b[candidate] = True
            ra2, rb2 = ra, b[candidate]
            dt_signed = ra2["ts_ms"] - rb2["ts_ms"]
            dprice_bps = (ra2["price"] - rb2["price"]) / ra2["price"] * 10000.0
            dsize = ra2["size"] - rb2["size"]
            matches.append((ia, candidate, dt_signed, dprice_bps, dsize))
    only_b = [i for i, used in enumerate(used_b) if not used]
    return matches, only_a, only_b


def write_diff(path: Path, a, b, matches, only_a, only_b):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow([
            "ts_a_ms", "ts_b_ms", "side", "price_a", "price_b",
            "size_a", "size_b", "dt_ms", "dprice_bps", "dsize", "match_status",
        ])
        for ia, ib, dt_ms, dprice_bps, dsize in matches:
            ra, rb = a[ia], b[ib]
            w.writerow([
                ra["ts_ms"], rb["ts_ms"], ra["side"],
                ra["price"], rb["price"], ra["size"], rb["size"],
                dt_ms, f"{dprice_bps:.4f}", f"{dsize:.8f}", "matched",
            ])
        for ia in only_a:
            ra = a[ia]
            w.writerow([
                ra["ts_ms"], "", ra["side"], ra["price"], "",
                ra["size"], "", "", "", "", "only_in_a",
            ])
        for ib in only_b:
            rb = b[ib]
            w.writerow([
                "", rb["ts_ms"], rb["side"], "", rb["price"],
                "", rb["size"], "", "", "", "only_in_b",
            ])


def main() -> int:
    args = parse_args()
    run_dir: Path = args.run_dir
    init_path = run_dir / "compliance_init.ini"
    if not init_path.exists():
        gate(False, f"{init_path} not found")
    cfg = configparser.ConfigParser()
    cfg.read(init_path)

    tol_csv = cfg["COMPARE"]["TOLERANCE_SECONDS"]
    tols = [int(t.strip()) for t in tol_csv.split(",") if t.strip()]
    price_eps_bps = float(cfg["COMPARE"]["MATCH_PRICE_EPS_BPS"])
    size_eps = float(cfg["COMPARE"]["MATCH_SIZE_EPS"])

    analysis = run_dir / "analysis"
    local = load_canonical(analysis / "canonical_local.csv")
    live = load_canonical(analysis / "canonical_live.csv")
    shadow = load_canonical(analysis / "canonical_shadow.csv")

    pairs = [
        ("local_vs_live", local, live),
        ("local_vs_shadow", local, shadow),
        ("shadow_vs_live", shadow, live),
    ]

    summary_path = analysis / "summary.csv"
    with summary_path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["pair", "tol_s", "matched", "only_a", "only_b", "total_a", "total_b"])
        for pair_name, a, b in pairs:
            for tol_s in tols:
                tol_ms = tol_s * 1000
                matches, only_a, only_b = match_pair(a, b, tol_ms, price_eps_bps, size_eps)
                out_path = analysis / f"diff_{pair_name}_tol{tol_s}s.csv"
                if out_path.exists() and not args.force:
                    gate(False, f"{out_path} exists. Use --force.")
                write_diff(out_path, a, b, matches, only_a, only_b)
                w.writerow([
                    pair_name, tol_s, len(matches), len(only_a), len(only_b),
                    len(a), len(b),
                ])
                print(
                    f"  {pair_name:20s} tol={tol_s:3d}s  matched={len(matches):4d}  "
                    f"only_a={len(only_a):4d}  only_b={len(only_b):4d}  "
                    f"(A={len(a)}, B={len(b)})",
                    flush=True,
                )

    gate(True, f"summary → {summary_path.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
