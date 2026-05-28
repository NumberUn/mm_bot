"""3-way grid trace comparison V2: live vs shadow vs local.

Reads grid_trace_{live,shadow,local}.jsonl, bins by ts_ms (nearest minute),
computes position / anchor / grid deltas for each pair with strict tolerances.

Usage:
    python scripts/compare_three_way_grids.py <dir>
    # reads grid_trace_{live,shadow,local}.jsonl from <dir>
"""
from __future__ import annotations
import json
import sys
from pathlib import Path
from datetime import datetime, timezone

EPS_POSITION = 1e-9
EPS_ANCHOR_REL = 1e-6
EPS_GRID_PRICE_ABS = 0.05  # half-tick
EPS_GRID_SIZE_REL = 1e-6


def load_jsonl(path: str) -> list[dict]:
    rows = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def bin_by_ts(records: list[dict]) -> dict[int, dict]:
    binned = {}
    for r in records:
        ts_bin = (r["ts_ms"] // 60_000) * 60_000
        binned[ts_bin] = r
    return binned


def ts_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def rel_diff(a: float, b: float) -> float:
    denom = max(abs(a), abs(b), 1e-30)
    return abs(a - b) / denom


def compare_pair(a_name: str, b_name: str,
                 a_bins: dict[int, dict], b_bins: dict[int, dict]) -> dict:
    shared_ts = sorted(set(a_bins.keys()) & set(b_bins.keys()))
    n_pos_match = 0
    n_anchor_match = 0
    n_grid_match = 0
    bid0_px_drifts = []
    ask0_px_drifts = []
    bid0_size_diffs = []
    diverging = []

    for ts in shared_ts:
        a = a_bins[ts]
        b = b_bins[ts]
        diffs = {}

        # --- Position ---
        pos_a = float(a.get("position", 0) or 0)
        pos_b = float(b.get("position", 0) or 0)
        pos_ok = abs(pos_a - pos_b) <= EPS_POSITION
        if not pos_ok:
            diffs["position"] = (pos_a, pos_b, abs(pos_a - pos_b))

        # --- Anchors (first_bid_price, first_ask_price) ---
        fbp_a = float(a.get("first_bid_price", 0) or 0)
        fbp_b = float(b.get("first_bid_price", 0) or 0)
        fap_a = float(a.get("first_ask_price", 0) or 0)
        fap_b = float(b.get("first_ask_price", 0) or 0)
        anchor_ok = (rel_diff(fbp_a, fbp_b) <= EPS_ANCHOR_REL and
                     rel_diff(fap_a, fap_b) <= EPS_ANCHOR_REL)
        if not anchor_ok:
            diffs["first_bid_price"] = (fbp_a, fbp_b, f"{rel_diff(fbp_a, fbp_b)*1e6:.1f}ppm")
            diffs["first_ask_price"] = (fap_a, fap_b, f"{rel_diff(fap_a, fap_b)*1e6:.1f}ppm")

        # --- Grid (top-3 bids/asks: price abs≤0.05, size rel≤1e-6) ---
        grid_ok = True
        grid_diffs = {}
        for side in ("bids", "asks"):
            a_orders = a.get(side, [])[:3]
            b_orders = b.get(side, [])[:3]
            if len(a_orders) != len(b_orders):
                grid_ok = False
                grid_diffs[f"{side}_count"] = (len(a_orders), len(b_orders))
                continue
            for i, (ao, bo) in enumerate(zip(a_orders, b_orders)):
                p_a, p_b = float(ao.get("price", 0)), float(bo.get("price", 0))
                s_a, s_b = float(ao.get("size", 0)), float(bo.get("size", 0))
                if abs(p_a - p_b) > EPS_GRID_PRICE_ABS:
                    grid_ok = False
                    grid_diffs[f"{side}[{i}].price"] = (p_a, p_b, f"Δ={abs(p_a-p_b):.2f}")
                if rel_diff(s_a, s_b) > EPS_GRID_SIZE_REL:
                    grid_ok = False
                    grid_diffs[f"{side}[{i}].size"] = (s_a, s_b, f"rel={rel_diff(s_a, s_b):.2e}")
        if grid_diffs:
            diffs["grid"] = grid_diffs

        if pos_ok:
            n_pos_match += 1
        if anchor_ok:
            n_anchor_match += 1
        if pos_ok and anchor_ok and grid_ok:
            n_grid_match += 1

        # Drift metrics for bid0/ask0
        a_bids = a.get("bids", [])
        b_bids = b.get("bids", [])
        a_asks = a.get("asks", [])
        b_asks = b.get("asks", [])
        if a_bids and b_bids:
            bp_a, bp_b = float(a_bids[0]["price"]), float(b_bids[0]["price"])
            bid0_px_drifts.append(abs(bp_a - bp_b) / max(bp_a, 1) * 10000)
            bid0_size_diffs.append(abs(float(a_bids[0]["size"]) - float(b_bids[0]["size"])))
        if a_asks and b_asks:
            ap_a, ap_b = float(a_asks[0]["price"]), float(b_asks[0]["price"])
            ask0_px_drifts.append(abs(ap_a - ap_b) / max(ap_a, 1) * 10000)

        if diffs:
            diverging.append({
                "ts_ms": ts,
                "ts_iso": ts_iso(ts),
                "pos_ok": pos_ok,
                "anchor_ok": anchor_ok,
                "grid_ok": grid_ok,
                "diffs": diffs,
                "a": a,
                "b": b,
            })

    def median(xs):
        if not xs:
            return 0.0
        s = sorted(xs)
        return s[len(s) // 2]

    return {
        "pair": f"{a_name}↔{b_name}",
        "n_compared": len(shared_ts),
        "n_position_match": n_pos_match,
        "n_anchor_match": n_anchor_match,
        "n_grid_match": n_grid_match,
        "median_bid0_px_drift_bps": round(median(bid0_px_drifts), 4),
        "median_ask0_px_drift_bps": round(median(ask0_px_drifts), 4),
        "median_bid0_size_diff": round(median(bid0_size_diffs), 8),
        "diverging_top5": diverging[:5],
        "only_a": len(set(a_bins.keys()) - set(b_bins.keys())),
        "only_b": len(set(b_bins.keys()) - set(a_bins.keys())),
    }


def main():
    trace_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("automation/grid_trace_v2/final")

    sources = {}
    for name in ("live", "shadow", "local"):
        path = trace_dir / f"grid_trace_{name}.jsonl"
        if path.exists():
            sources[name] = load_jsonl(str(path))
            print(f"  {name}: {len(sources[name])} records")
        else:
            print(f"  {name}: NOT FOUND ({path})")

    if len(sources) < 2:
        print("ERROR: need at least 2 sources for comparison")
        sys.exit(1)

    binned = {name: bin_by_ts(recs) for name, recs in sources.items()}

    pairs = []
    names = list(sources.keys())
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            pairs.append(compare_pair(names[i], names[j], binned[names[i]], binned[names[j]]))

    out = []
    out.append("=" * 78)
    out.append("3-WAY GRID TRACE COMPARISON  V2 — Clean Slate")
    out.append("=" * 78)
    out.append("")
    for name, recs in sources.items():
        ts_list = [r["ts_ms"] for r in recs]
        out.append(f"  {name}: {len(recs)} records  "
                   f"[{ts_iso(min(ts_list))} .. {ts_iso(max(ts_list))}]")
    out.append("")

    out.append(f"{'pair':<18} {'n_cmp':>5} {'pos_match':>10} {'anc_match':>10} "
               f"{'grid_match':>11} {'bid0_bps':>9} {'ask0_bps':>9} {'bid0_sz':>10}")
    out.append("-" * 90)
    for p in pairs:
        nc = p["n_compared"]
        out.append(f"{p['pair']:<18} {nc:>5} "
                   f"{p['n_position_match']:>5}/{nc:<4} "
                   f"{p['n_anchor_match']:>5}/{nc:<4} "
                   f"{p['n_grid_match']:>5}/{nc:<5} "
                   f"{p['median_bid0_px_drift_bps']:>8.4f} "
                   f"{p['median_ask0_px_drift_bps']:>8.4f} "
                   f"{p['median_bid0_size_diff']:>10.8f}")
    out.append("")

    for p in pairs:
        divs = p["diverging_top5"]
        if not divs:
            out.append(f"=== {p['pair']}: ALL RECORDS MATCH ===")
            out.append("")
            continue
        out.append(f"=== {p['pair']}: TOP {len(divs)} DIVERGING RECORDS ===")
        for d in divs:
            out.append(f"\n  ts={d['ts_iso']}  pos_ok={d['pos_ok']}  "
                       f"anchor_ok={d['anchor_ok']}  grid_ok={d['grid_ok']}")
            for dk, dv in d["diffs"].items():
                if dk == "grid":
                    for gk, gv in dv.items():
                        out.append(f"    {gk}: {gv}")
                else:
                    out.append(f"    {dk}: {dv}")
            for src_key in ("a", "b"):
                r = d[src_key]
                label = p["pair"].split("↔")[0 if src_key == "a" else 1]
                bids = r.get("bids", [])[:3]
                asks = r.get("asks", [])[:3]
                bid_str = " | ".join(f"{o['price']:.1f}x{o['size']}" for o in bids)
                ask_str = " | ".join(f"{o['price']:.1f}x{o['size']}" for o in asks)
                pos = r.get("position", "?")
                fbp = r.get("first_bid_price", "?")
                fap = r.get("first_ask_price", "?")
                out.append(f"    {label:>8}: pos={pos}  fbp={fbp}  fap={fap}")
                out.append(f"             bids=[{bid_str}]  asks=[{ask_str}]")
        out.append("")

    txt = "\n".join(out)
    print(txt)

    txt_path = trace_dir / "three_way_compare.txt"
    with open(txt_path, "w") as f:
        f.write(txt)
    print(f"\nWrote {txt_path}")

    json_path = trace_dir / "three_way_compare.json"
    json_out = []
    for p in pairs:
        p_clean = dict(p)
        p_clean["diverging_top5"] = p["diverging_top5"][:5]
        json_out.append(p_clean)
    with open(json_path, "w") as f:
        json.dump(json_out, f, indent=2, default=str)
    print(f"Wrote {json_path}")


if __name__ == "__main__":
    main()
