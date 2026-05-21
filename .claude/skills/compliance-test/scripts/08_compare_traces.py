#!/usr/bin/env python3
"""
Step 08: pair live and local trace JSONL by ts_ms and diff every cycle.

Inputs (paths relative to <run_dir>):
  - outputs/compliance_trace_live.jsonl    (pulled from prod via scp)
  - outputs/compliance_trace_local.jsonl   (produced by step 03 monkey-patch)

For each pair (live_event ↔ local_event) within ±TOLERANCE_SECONDS:
  - Predictions: live has them inline; local is looked up by ts_ms in the
    pred_cache_<COIN>_*.db sqlite at the repo root (table 'predictions').
  - Grid: compare first_bid_price / first_ask_price + per-level (i, price, size).
  - Regime: trend_regime bool — should match.

Outputs (in <run_dir>/analysis/):
  - trace_pair_summary.csv       one row per pair: ts_ms, dt_ms, regime_match,
                                  d_first_bid_bps, d_first_ask_bps, grid_diff_count, n_pred_fields_diff
  - trace_pred_field_stats.csv   per prediction field: n, n_diff, mean_abs_diff, max_abs_diff
  - trace_grid_per_level.csv     per (ts_ms, side, level): live_px, local_px, dpx_bps, live_sz, local_sz, dsz
  - trace_unmatched.csv          events with no pair (live-only or local-only)
  - REPORT_traces.md             top-N divergent prediction fields + a 1-line summary

Standalone usage:
  python .claude/skills/compliance-test/scripts/08_compare_traces.py \\
      --run-dir automation/compliance_20260521_103000_BTC
"""
from __future__ import annotations
import argparse
import configparser
import csv
import json
import sqlite3
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[4]


def gate(passed: bool, msg: str) -> None:
    label = "[GATE] step 08 " + ("passed: " if passed else "FAILED: ")
    print(label + msg, flush=True)
    if not passed:
        sys.exit(2)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Compare live vs local traces")
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument("--tolerance-seconds", type=int, default=60,
                   help="Max |ts_live - ts_local| (sec) for pairing. Default 60 "
                        "(live uses wall-clock ts_ms, local uses bar-open ts_ms — "
                        "can differ by up to 60s on a 1m TF).")
    p.add_argument("--exclude-fields", default="wiener_noise_short,wiener_noise_medium,"
                                              "wiener_noise_long,wiener_noise_global",
                   help="Comma-separated prediction fields to exclude from divergence "
                        "stats. Default excludes wiener_noise (known non-comparable: "
                        "batch and incremental use fundamentally different RNG schemes).")
    p.add_argument("--top-n", type=int, default=15,
                   help="Top-N divergent fields in REPORT.md. Default 15.")
    p.add_argument("--force", action="store_true")
    return p.parse_args()


def load_jsonl(path: Path):
    if not path.exists():
        return []
    out = []
    with path.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    out.sort(key=lambda d: int(d.get("ts_ms", 0)))
    return out


def pair_by_ts(live, local, tol_ms):
    """Greedy nearest-ts pairing. Live drives. Returns (pairs, only_live, only_local)."""
    used = [False] * len(local)
    pairs = []
    only_live = []
    # Two-pointer-ish: local is sorted, so we can scan a window
    j_start = 0
    for il, lv in enumerate(live):
        ts_l = int(lv["ts_ms"])
        # Advance j_start while local[j_start] is too old
        while j_start < len(local) and int(local[j_start]["ts_ms"]) < ts_l - tol_ms:
            j_start += 1
        best_j = -1
        best_dt = None
        j = j_start
        while j < len(local) and int(local[j]["ts_ms"]) <= ts_l + tol_ms:
            if not used[j]:
                dt = abs(int(local[j]["ts_ms"]) - ts_l)
                if best_dt is None or dt < best_dt:
                    best_dt = dt
                    best_j = j
            j += 1
        if best_j == -1:
            only_live.append(il)
        else:
            used[best_j] = True
            pairs.append((il, best_j, int(local[best_j]["ts_ms"]) - ts_l))
    only_local = [j for j, u in enumerate(used) if not u]
    return pairs, only_live, only_local


def load_pred_for_ts(con, ts_ms):
    """Fetch the predictions row whose ts == ts_ms (exact). Return dict or None."""
    cur = con.cursor()
    cur.execute("SELECT * FROM predictions WHERE ts = ?", (ts_ms,))
    row = cur.fetchone()
    if not row:
        return None
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row))


def find_nearest_pred(con, ts_ms, tol_ms):
    """Fallback: fetch nearest predictions row within tol."""
    cur = con.cursor()
    cur.execute(
        "SELECT * FROM predictions WHERE ts BETWEEN ? AND ? "
        "ORDER BY ABS(ts - ?) LIMIT 1",
        (ts_ms - tol_ms, ts_ms + tol_ms, ts_ms),
    )
    row = cur.fetchone()
    if not row:
        return None
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row))


def diff_predictions(live_pred, local_pred):
    """Return list of (field, live_val, local_val, abs_diff_or_None)."""
    if not live_pred or not local_pred:
        return []
    out = []
    keys = set(live_pred.keys()) | set(local_pred.keys())
    keys.discard("ts")
    keys.discard("timestamp")
    for k in sorted(keys):
        lv = live_pred.get(k)
        lc = local_pred.get(k)
        if lv is None and lc is None:
            continue
        try:
            d = abs(float(lv) - float(lc)) if (lv is not None and lc is not None) else None
        except (TypeError, ValueError):
            d = None if lv == lc else float("nan")
        out.append((k, lv, lc, d))
    return out


def grid_per_level_rows(live_ev, local_ev):
    """For each side and level, build a comparison row. Pad missing levels with empties."""
    rows = []
    for side, key in (("BID", "bid_orders"), ("ASK", "ask_orders")):
        live_orders = live_ev.get(key) or []
        local_orders = local_ev.get(key) or []
        # Index by 'i' (grid level) so we compare same-level rather than same-position-in-list.
        def by_level(arr):
            d = {}
            for o in arr:
                d[int(o.get("i", -1))] = o
            return d
        L = by_level(live_orders)
        C = by_level(local_orders)
        levels = sorted(set(L.keys()) | set(C.keys()))
        for lv in levels:
            lo = L.get(lv)
            co = C.get(lv)
            live_px = float(lo["price"]) if lo else None
            live_sz = float(lo["size"]) if lo else None
            local_px = float(co["price"]) if co else None
            local_sz = float(co["size"]) if co else None
            dpx_bps = None
            if live_px and local_px and live_px > 0:
                dpx_bps = (local_px - live_px) / live_px * 10000.0
            dsz = (local_sz - live_sz) if (live_sz is not None and local_sz is not None) else None
            rows.append({
                "ts_ms": int(live_ev["ts_ms"]),
                "side": side,
                "level": lv,
                "live_price": live_px,
                "local_price": local_px,
                "dpx_bps": dpx_bps,
                "live_size": live_sz,
                "local_size": local_sz,
                "dsize": dsz,
            })
    return rows


def main() -> int:
    args = parse_args()
    run_dir: Path = args.run_dir
    init_path = run_dir / "compliance_init.ini"
    if not init_path.exists():
        gate(False, f"{init_path} not found")
    cfg = configparser.ConfigParser()
    cfg.read(init_path)

    live_jsonl = run_dir / "outputs" / "compliance_trace_live.jsonl"
    local_jsonl = run_dir / "outputs" / "compliance_trace_local.jsonl"
    if not live_jsonl.exists():
        gate(False, f"{live_jsonl} not found — pull from prod via scp into outputs/")
    if not local_jsonl.exists():
        gate(False, f"{local_jsonl} not found — re-run step 03 with the grid trace patch")

    pred_cache_rel = cfg["CANDLES"]["PRED_CACHE_PATH"]
    pred_db_path = (REPO_ROOT / pred_cache_rel).resolve()
    if not pred_db_path.exists():
        gate(False, f"pred cache not found: {pred_db_path}")

    analysis = run_dir / "analysis"
    pair_csv = analysis / "trace_pair_summary.csv"
    field_csv = analysis / "trace_pred_field_stats.csv"
    grid_csv = analysis / "trace_grid_per_level.csv"
    unmatched_csv = analysis / "trace_unmatched.csv"
    report_md = run_dir / "REPORT_traces.md"
    if any(p.exists() for p in (pair_csv, field_csv, grid_csv)) and not args.force:
        gate(False, f"trace outputs exist in {analysis}/. Use --force.")
    analysis.mkdir(parents=True, exist_ok=True)

    live_events = load_jsonl(live_jsonl)
    local_events = load_jsonl(local_jsonl)
    print(f"  live events: {len(live_events)}", flush=True)
    print(f"  local events: {len(local_events)}", flush=True)

    tol_ms = args.tolerance_seconds * 1000
    exclude_fields = {f.strip() for f in (args.exclude_fields or "").split(",") if f.strip()}
    if exclude_fields:
        print(f"  excluded prediction fields: {sorted(exclude_fields)}", flush=True)
    pairs, only_live, only_local = pair_by_ts(live_events, local_events, tol_ms)
    print(f"  pairs: {len(pairs)}  only_live: {len(only_live)}  only_local: {len(only_local)}", flush=True)

    con = sqlite3.connect(pred_db_path)

    # --- per-pair summary + accumulate per-field stats ---
    field_stats: dict[str, dict] = {}  # field → {n, n_diff, sum_abs, max_abs}
    grid_rows: list[dict] = []
    with pair_csv.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow([
            "ts_live_ms", "ts_local_ms", "dt_ms",
            "regime_match", "d_first_bid_bps", "d_first_ask_bps",
            "grid_diff_count", "n_pred_fields_diff",
        ])
        for il, ic, dt_ms in pairs:
            lv = live_events[il]
            lc = local_events[ic]
            ts_ms = int(lv["ts_ms"])
            # Pred lookup: use ts_ms from LOCAL (it's keyed to compute_data),
            # try exact first then nearest within tol.
            local_ts = int(lc.get("prediction_cache_key_ms", lc["ts_ms"]))
            local_pred = load_pred_for_ts(con, local_ts) or find_nearest_pred(con, local_ts, tol_ms)
            live_pred = lv.get("prediction") or {}
            # Drop non-prediction-comparable keys from live
            live_pred_cmp = {k: v for k, v in live_pred.items()
                             if k not in ("ts", "timestamp", "i") and not k.startswith("_")}
            diffs = diff_predictions(live_pred_cmp, local_pred or {})
            # Drop excluded fields (e.g. wiener_noise — known non-comparable algos)
            diffs = [t for t in diffs if t[0] not in exclude_fields]
            n_diff = sum(1 for (_, lv2, lc2, d) in diffs if (d is None or d > 0))
            for field, lv2, lc2, d in diffs:
                rec = field_stats.setdefault(field, {"n": 0, "n_diff": 0, "sum_abs": 0.0, "max_abs": 0.0})
                rec["n"] += 1
                if d is None:
                    if lv2 != lc2:
                        rec["n_diff"] += 1
                elif d > 0:
                    rec["n_diff"] += 1
                    rec["sum_abs"] += d
                    if d > rec["max_abs"]:
                        rec["max_abs"] = d
            # Regime
            regime_match = bool(lv.get("trend_regime")) == bool(lc.get("trend_regime"))
            # Grid anchors
            d_bid_bps = None
            if lv.get("first_bid_price") and lv["first_bid_price"] > 0:
                d_bid_bps = (lc.get("first_bid_price", 0) - lv["first_bid_price"]) / lv["first_bid_price"] * 10000.0
            d_ask_bps = None
            if lv.get("first_ask_price") and lv["first_ask_price"] > 0:
                d_ask_bps = (lc.get("first_ask_price", 0) - lv["first_ask_price"]) / lv["first_ask_price"] * 10000.0
            # Grid per-level
            this_grid = grid_per_level_rows(lv, lc)
            grid_rows.extend(this_grid)
            grid_diff_count = sum(
                1 for r in this_grid
                if (r["dpx_bps"] is not None and abs(r["dpx_bps"]) > 1.0)
                or (r["dsize"] is not None and abs(r["dsize"]) > 0)
                or r["live_price"] is None or r["local_price"] is None
            )
            w.writerow([
                ts_ms, int(lc["ts_ms"]), dt_ms,
                regime_match,
                f"{d_bid_bps:.4f}" if d_bid_bps is not None else "",
                f"{d_ask_bps:.4f}" if d_ask_bps is not None else "",
                grid_diff_count, n_diff,
            ])

    con.close()

    # --- per-field stats ---
    with field_csv.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["field", "n", "n_diff", "mean_abs_diff", "max_abs_diff"])
        rows_sorted = sorted(field_stats.items(),
                             key=lambda kv: (-(kv[1]["sum_abs"]), -kv[1]["n_diff"]))
        for field, rec in rows_sorted:
            mean_abs = rec["sum_abs"] / rec["n_diff"] if rec["n_diff"] > 0 else 0.0
            w.writerow([field, rec["n"], rec["n_diff"], f"{mean_abs:.6g}", f"{rec['max_abs']:.6g}"])

    # --- grid per level ---
    with grid_csv.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=[
            "ts_ms", "side", "level", "live_price", "local_price",
            "dpx_bps", "live_size", "local_size", "dsize",
        ])
        w.writeheader()
        for r in grid_rows:
            r2 = dict(r)
            r2["dpx_bps"] = f"{r['dpx_bps']:.4f}" if r["dpx_bps"] is not None else ""
            r2["dsize"] = f"{r['dsize']:.8f}" if r["dsize"] is not None else ""
            w.writerow(r2)

    # --- df_tails diff (diagnostic for higher-TF series mismatch) ---
    df_tails_csv = analysis / "trace_df_tails_diff.csv"
    with df_tails_csv.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow([
            "live_ts_ms", "tf", "tail_pos", "bar_ts_ms",
            "live_o", "local_o", "do",
            "live_h", "local_h", "dh",
            "live_l", "local_l", "dl",
            "live_c", "local_c", "dc",
            "live_v", "local_v", "dv",
            "live_vah", "local_vah", "dvah",
            "live_poc", "local_poc", "dpoc",
        ])
        for il, ic, _dt in pairs:
            lv_ev = live_events[il]
            lc_ev = local_events[ic]
            lv_tails = (lv_ev.get("df_tails") or {})
            lc_tails = (lc_ev.get("df_tails") or {})
            for tf in ("short", "medium", "long", "global"):
                lv_arr = lv_tails.get(tf) or []
                lc_arr = lc_tails.get(tf) or []
                # Index by bar_ts_ms so same-bar rows align even if tail lengths differ
                lv_by_ts = {int(b["ts_ms"]): b for b in lv_arr}
                lc_by_ts = {int(b["ts_ms"]): b for b in lc_arr}
                all_ts = sorted(set(lv_by_ts.keys()) | set(lc_by_ts.keys()))
                for tail_pos, bar_ts in enumerate(all_ts):
                    lv_b = lv_by_ts.get(bar_ts) or {}
                    lc_b = lc_by_ts.get(bar_ts) or {}
                    def _d(k):
                        a, b = lv_b.get(k), lc_b.get(k)
                        if a is None or b is None:
                            return ""
                        try:
                            return f"{float(b) - float(a):.4f}"
                        except (TypeError, ValueError):
                            return ""
                    w.writerow([
                        int(lv_ev["ts_ms"]), tf, tail_pos, bar_ts,
                        lv_b.get("o", ""), lc_b.get("o", ""), _d("o"),
                        lv_b.get("h", ""), lc_b.get("h", ""), _d("h"),
                        lv_b.get("l", ""), lc_b.get("l", ""), _d("l"),
                        lv_b.get("c", ""), lc_b.get("c", ""), _d("c"),
                        lv_b.get("v", ""), lc_b.get("v", ""), _d("v"),
                        lv_b.get("vah", ""), lc_b.get("vah", ""), _d("vah"),
                        lv_b.get("poc", ""), lc_b.get("poc", ""), _d("poc"),
                    ])

    # --- unmatched ---
    with unmatched_csv.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["which", "ts_ms", "trend_regime", "first_bid_price", "first_ask_price"])
        for il in only_live:
            ev = live_events[il]
            w.writerow(["only_live", ev["ts_ms"], ev.get("trend_regime"),
                        ev.get("first_bid_price"), ev.get("first_ask_price")])
        for ic in only_local:
            ev = local_events[ic]
            w.writerow(["only_local", ev["ts_ms"], ev.get("trend_regime"),
                        ev.get("first_bid_price"), ev.get("first_ask_price")])

    # --- REPORT.md ---
    rows_sorted = sorted(field_stats.items(),
                         key=lambda kv: (-(kv[1]["sum_abs"]), -kv[1]["n_diff"]))
    top = rows_sorted[:args.top_n]
    lines = []
    lines.append(f"# Trace comparison — {cfg['META']['COIN']} {cfg['META']['STRATEGY']}\n")
    lines.append(f"- Window: `{cfg['META']['TEST_START_UTC']}` → `{cfg['META']['TEST_STOP_UTC']}` (UTC)")
    lines.append(f"- live events: **{len(live_events)}**, local events: **{len(local_events)}**, paired: **{len(pairs)}**")
    lines.append(f"- unmatched live: {len(only_live)}, unmatched local: {len(only_local)}")
    lines.append(f"- pred cache: `{pred_db_path}`\n")
    lines.append("## Top divergent prediction fields\n")
    lines.append("| field | n | n_diff | mean_abs_diff | max_abs_diff |")
    lines.append("|---|---:|---:|---:|---:|")
    for field, rec in top:
        mean_abs = rec["sum_abs"] / rec["n_diff"] if rec["n_diff"] > 0 else 0.0
        lines.append(f"| `{field}` | {rec['n']} | {rec['n_diff']} | {mean_abs:.6g} | {rec['max_abs']:.6g} |")
    lines.append("")
    lines.append("## Files\n")
    lines.append("- `analysis/trace_pair_summary.csv` — one row per paired cycle")
    lines.append("- `analysis/trace_pred_field_stats.csv` — full per-field stats")
    lines.append("- `analysis/trace_grid_per_level.csv` — per-(ts,side,level) grid diff")
    lines.append("- `analysis/trace_unmatched.csv` — cycles with no pair")
    report_md.write_text("\n".join(lines) + "\n")

    gate(True, f"{report_md.resolve()} | top divergent: {[k for k,_ in top[:3]]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
