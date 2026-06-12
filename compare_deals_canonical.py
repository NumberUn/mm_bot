#!/usr/bin/env python3
"""
3-way deal comparison over a compliance run's canonical CSVs
(local / shadow / live), with a tolerance SWEEP across time, price AND size.

Input: a compliance run dir containing analysis/canonical_{local,shadow,live}.csv
       (columns: ts_ms,side,price,size,order_subtype,position_after,balance_after,source)

Reuses the validated matching core from compare_deals.py (direction-aware match,
relative price/size convergence, per-type cross-match, subsequence ordering).
Adds: canonical-CSV loader, all 3 pairings, and a (time x price x size)
tolerance matrix so you can see how match rate responds to each axis.

Usage:
  python3 compare_deals_canonical.py runs/compliance_<ts>_BTC/
  python3 compare_deals_canonical.py runs/compliance_<ts>_BTC/ --headline-ts 60
"""
from __future__ import annotations
import argparse
import csv
import sqlite3
from pathlib import Path

from compare_deals import (
    normalize_order_type,
    deals_match_relative,
    count_matches,
    print_comparison,
    subsequence_analysis,
    print_deal_summary,
    group_into_cycles,
    print_cycle_comparison,
)


# --- tolerance grid (curated to stay readable) ---
TS_GRID_S = [2, 10, 60, 120]                       # rows
# (price_pct, size_pct) column blocks: exact -> loose -> direction+time only
PXSZ_GRID = [
    (0.0,     0.0,   "px=tick sz=exact"),
    (0.0002,  0.0,   "px<=2bp sz=exact"),
    (0.0002,  0.15,  "px<=2bp sz<=15%"),
    (0.001,   0.15,  "px<=10bp sz<=15%"),
    (0.005,   0.15,  "px<=50bp sz<=15%"),
    (1.0,     1.0,   "dir+time only"),
]


def load_canonical(path: Path) -> list[dict]:
    """Load a canonical_*.csv into the dict shape compare_deals expects."""
    deals = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            price = float(r["price"] or 0)
            size = float(r["size"] or 0)
            if price <= 0 or size <= 0:
                continue
            deals.append({
                "timestamp_ms": int(float(r["ts_ms"])),
                "side": (r["side"] or "").strip().lower(),
                "price": price,
                "size": size,
                "order_type": normalize_order_type(
                    (r.get("order_subtype") or "").strip(),
                    (r.get("reason") or "").strip(),
                ),
                "position_after": float(r.get("position_after") or 0),
                "balance_after": float(r.get("balance_after") or 0),
            })
    deals.sort(key=lambda d: d["timestamp_ms"])
    return deals


def load_real_aggregated(db_path: Path) -> list[dict]:
    """Load live deals from buy_deals/sell_deals, COLLAPSING partial fills by
    order_id into one deal (the exchange records a single limit order that
    fills in N pieces as N rows — the sims fill it atomically as one). Combined
    size = sum of partials, price = size-weighted VWAP, ts = first fill."""
    con = sqlite3.connect(str(db_path))
    cur = con.cursor()
    rows = cur.execute(
        "SELECT timestamp, price, size, 'buy'  AS side, order_id, order_type, reason FROM buy_deals "
        "UNION ALL "
        "SELECT timestamp, price, size, 'sell' AS side, order_id, order_type, reason FROM sell_deals"
    ).fetchall()
    con.close()
    groups: dict = {}
    standalone = []
    for ts, price, size, side, oid, otype, reason in rows:
        price = float(price or 0); size = float(size or 0)
        if price <= 0 or size <= 0:
            continue
        rec = (ts, price, size, side, otype, reason)
        if oid:
            groups.setdefault(str(oid), []).append(rec)
        else:
            standalone.append((None, [rec]))  # no order_id -> never merge
    out = []
    for oid, recs in list(groups.items()) + standalone:
        recs = sorted(recs, key=lambda r: float(r[0]))
        tot = sum(r[2] for r in recs)
        if tot <= 0:
            continue
        vwap = sum(r[1] * r[2] for r in recs) / tot
        ts0 = recs[0][0]
        side = recs[0][3]
        # Part B: per-order scalar attributes (order_type/reason; fee and
        # balance-style fields when present) come from the LAST partial —
        # the final fill closes the order and carries the final state.
        out.append({
            "timestamp_ms": int(float(ts0)),
            "side": (side or "").strip().lower(),
            "price": vwap,
            "size": tot,
            "order_type": normalize_order_type(
                (recs[-1][4] or "").strip(), (recs[-1][5] or "").strip()),
            "reason": (recs[-1][5] or "").strip(),
            "n_partials": len(recs),
        })
    out.sort(key=lambda d: d["timestamp_ms"])
    return out


def tag_only_live(deals_live: list[dict], matched_idx: set, storm_windows_ms: list[tuple]) -> dict:
    """Part B: categorize unmatched live deals.
    Tags: sync-echo (reason 'Sim stop_loss'/'Sim take_profit' — duplicate
    closes from the removed [SYNC] mechanism), storm (within a ±120s window
    around a 51016 storm), v3-SL (reason 'Stop loss reached' — SL fill
    semantics differ between v2 prod code and v3 local replay), untagged.
    Returns {tag: [deal, ...]}."""
    buckets = {"sync-echo": [], "storm": [], "v3-SL": [], "untagged": []}
    for i, d in enumerate(deals_live):
        if i in matched_idx:
            continue
        reason = (d.get("reason") or "")
        ts = d["timestamp_ms"]
        if reason in ("Sim stop_loss", "Sim take_profit"):
            buckets["sync-echo"].append(d)
        elif any(a - 120_000 <= ts <= b + 120_000 for a, b in storm_windows_ms):
            buckets["storm"].append(d)
        elif reason == "Stop loss reached":
            buckets["v3-SL"].append(d)
        else:
            buckets["untagged"].append(d)
    return buckets


def sweep_matrix(name_a: str, deals_a: list[dict], name_b: str, deals_b: list[dict]):
    """Print a (time x [price,size]) matrix of match counts for one pair.
    Cell = matched / min(len_a,len_b) so 100% means the smaller leg is fully
    explained by the larger."""
    denom = min(len(deals_a), len(deals_b)) or 1
    print(f"  {name_a}({len(deals_a)}) vs {name_b}({len(deals_b)})  "
          f"[cell = matched ; %% of smaller leg ({denom})]")
    header = "    ts\\(px,sz) | " + " | ".join(f"{lbl:>16}" for *_, lbl in PXSZ_GRID)
    print(header)
    print("    " + "-" * (len(header) - 4))
    for ts_s in TS_GRID_S:
        cells = []
        for px, sz, _ in PXSZ_GRID:
            n, _pairs = count_matches(deals_a, deals_b, ts_s * 1000, px, sz)
            cells.append(f"{n:>3} ({100.0*n/denom:>4.0f}%)")
        print(f"    {ts_s:>3}s       | " + " | ".join(f"{c:>16}" for c in cells))
    print()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir", type=Path,
                    help="compliance run dir (expects analysis/canonical_*.csv)")
    ap.add_argument("--headline-ts", type=int, default=60,
                    help="ts tolerance (s) for the detailed per-pair report")
    ap.add_argument("--headline-px", type=float, default=0.001)
    ap.add_argument("--headline-sz", type=float, default=0.15)
    ap.add_argument("--live-db", type=Path, default=None,
                    help="if set, load the LIVE leg from this orders DB with "
                         "order_id partial-fill aggregation (recommended — the "
                         "canonical_live.csv counts each partial as a deal)")
    ap.add_argument("--storm-ts", type=str, default="",
                    help="comma-separated epoch-ms of 51016 storm events; "
                         "only_live deals within ±120s get tag 'storm'")
    ap.add_argument("--window", type=str, default="",
                    help="epoch-ms 'start,stop' — clip the --live-db leg to the "
                         "test window (the DB may span multiple sessions)")
    a = ap.parse_args()

    adir = a.run_dir / "analysis"
    legs = {}
    for name in ("local", "shadow", "live"):
        p = adir / f"canonical_{name}.csv"
        if not p.exists():
            print(f"ERROR: missing {p}")
            return 2
        legs[name] = load_canonical(p)
    if a.live_db:
        raw_n = len(legs["live"])
        legs["live"] = load_real_aggregated(a.live_db)
        if a.window:
            w0, w1 = (int(x) for x in a.window.split(","))
            pre = len(legs["live"])
            legs["live"] = [d for d in legs["live"] if w0 <= d["timestamp_ms"] <= w1]
            print(f"[live] window clip {w0}..{w1}: {pre} -> {len(legs['live'])} orders")
        merged = sum(d.get("n_partials", 1) for d in legs["live"])
        print(f"[live] partial-fill aggregation: {raw_n} canonical rows -> "
              f"{len(legs['live'])} orders by order_id "
              f"({merged} underlying fills collapsed)\n")

    print("=" * 80)
    print(f"3-WAY CANONICAL COMPARISON  {a.run_dir}")
    print("=" * 80 + "\n")
    for name in ("local", "shadow", "live"):
        print_deal_summary(legs[name], name)
        print()

    pairs = [("local", "shadow"), ("shadow", "live"), ("local", "live")]

    print("=" * 80)
    print("TOLERANCE SWEEP  (time x price x size)")
    print("=" * 80 + "\n")
    for na, nb in pairs:
        sweep_matrix(na, legs[na], nb, legs[nb])

    print("=" * 80)
    print(f"DETAILED  (headline tol: time +-{a.headline_ts}s, "
          f"price +-{a.headline_px*100:.2f}%, size +-{a.headline_sz*100:.0f}%)")
    print("=" * 80 + "\n")
    for na, nb in pairs:
        print(f"--- {na} vs {nb} ---")
        print_comparison(na, legs[na], nb, legs[nb],
                         a.headline_ts * 1000, a.headline_px, a.headline_sz)
        print()

    # ---- Part B: only_live tagging + raw/clean match-rate (live vs local) ----
    print("=" * 80)
    print("ONLY-LIVE TAGS + RAW/CLEAN MATCH-RATE  (live vs local, headline tol)")
    print("=" * 80 + "\n")
    storms = [(int(x), int(x)) for x in a.storm_ts.split(",") if x.strip()]
    n_m, pairs_ll = count_matches(legs["live"], legs["local"],
                                  a.headline_ts * 1000, a.headline_px, a.headline_sz)
    matched_ids = {id(s) for s, _t in pairs_ll}
    matched_idx = {i for i, d in enumerate(legs["live"]) if id(d) in matched_ids}
    buckets = tag_only_live(legs["live"], matched_idx, storms)
    n_live = len(legs["live"])
    n_tagged = sum(len(v) for k, v in buckets.items() if k != "untagged")
    clean_total = n_live - n_tagged
    print(f"  live deals: {n_live}; matched (raw): {n_m} "
          f"({n_m / n_live * 100:.1f}% raw match-rate)" if n_live else "  live deals: 0")
    for tag, items in buckets.items():
        print(f"  only_live[{tag}]: {len(items)}")
        for d in items[:10]:
            import datetime as _dt
            t = _dt.datetime.fromtimestamp(d['timestamp_ms'] / 1000, _dt.timezone.utc)
            print(f"      {t:%H:%M:%S} {d['side']} px={d['price']:.1f} "
                  f"sz={d['size']} type={d['order_type']} reason={d.get('reason','')}")
    if clean_total > 0:
        print(f"  CLEAN match-rate (excl. tagged): {n_m}/{clean_total} "
              f"= {n_m / clean_total * 100:.1f}%")
    # B-criterion price convention (FIXED, do not report abs()):
    #   dprice_bps = (live_px − sim_px) / sim_px × 1e4
    # Negative = live filled below sim. Sign history: the 06-11 18:39 report
    # (−1.39) was signed; an interim report printed abs() (+2.00) — same
    # direction, convention drift only.
    tb = sorted((l["price"] - c["price"]) / c["price"] * 1e4
                for l, c in pairs_ll if c["order_type"] == "trigger_open")
    if tb:
        import statistics as _st
        print(f"  B) trigger dprice_bps (live−sim)/sim: n={len(tb)} "
              f"median {_st.median(tb):+.2f} | p90 {tb[max(0, int(len(tb)*0.9)-1)]:+.2f} "
              f"| mean {sum(tb)/len(tb):+.2f}")
    print()

    print("=" * 80)
    print("SUBSEQUENCE  (direction + type ordering)")
    print("=" * 80 + "\n")
    for na, nb in pairs:
        subsequence_analysis(legs[na], legs[nb], na, nb)
        print()

    print("=" * 80)
    print("CYCLES  (open->close)")
    print("=" * 80 + "\n")
    for na, nb in pairs:
        print_cycle_comparison(group_into_cycles(legs[na]),
                               group_into_cycles(legs[nb]), na, nb)
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
