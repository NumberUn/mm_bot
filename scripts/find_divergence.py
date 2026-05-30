#!/usr/bin/env python3
"""
Find the FIRST point where the local replay and the prod shadow simulator
diverge, using the per-cycle divergence traces emitted by trade_simulator
(gated by env DIVERGENCE_TRACE_DIR).

Inputs:
  divergence_trace_local.jsonl   (local offline sim)
  divergence_trace_shadow.jsonl  (prod shadow sim, live_mode)

Method:
  - index both by ts_ms
  - for each shared ts (chronological), flatten the record into scalar fields
    in CAUSAL order (inputs -> prediction -> df_tails -> trade_params ->
    calc_chain/anchor -> state_out -> grid) and compare field by field
  - the first field that differs (beyond tolerance) is the upstream cause for
    that cycle; the EARLIEST cycle with any difference is the divergence point.

Usage:
  python3 scripts/find_divergence.py --dir <DIVERGENCE_TRACE_DIR>
  python3 scripts/find_divergence.py --local a.jsonl --shadow b.jsonl
Options:
  --rtol 1e-6     relative tolerance for numeric compare
  --atol 1e-9     absolute tolerance
  --max-report 20 how many diverging cycles to print
"""
from __future__ import annotations
import argparse
import json
import math
import re
from collections import defaultdict
from pathlib import Path


def load(path):
    out = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            ts = d.get("ts_ms")
            if ts is None:
                continue
            # last write for a ts wins (rebuild emits once per cycle anyway)
            out[ts] = d
    return out


def _flatten(prefix, obj, out):
    if isinstance(obj, dict):
        for k in obj:
            _flatten(f"{prefix}.{k}" if prefix else str(k), obj[k], out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _flatten(f"{prefix}[{i}]", v, out)
    else:
        out.append((prefix, obj))


# Causal section order — first mismatch in this order is the upstream cause.
SECTION_ORDER = [
    "state_in",
    "trigger_candle_1s",
    "recent_1s",
    "prediction",
    "df_tails",
    "trade_params",
    "calc_chain",
    "state_out",
    "grid_bids",
    "grid_asks",
]


def ordered_fields(rec):
    """Yield (key, value) for a record in causal section order."""
    fields = []
    for sec in SECTION_ORDER:
        if sec in rec:
            sub = []
            _flatten(sec, rec[sec], sub)
            fields.extend(sub)
    return fields


def differ(a, b, rtol, atol):
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) != bool(b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if a is None or b is None:
            return a is not b
        if math.isnan(a) or math.isnan(b):
            return not (math.isnan(a) and math.isnan(b))
        return abs(a - b) > (atol + rtol * max(abs(a), abs(b)))
    return a != b


def reldiff(a, b):
    try:
        if a in (None, 0):
            return float("inf") if b not in (None, 0) else 0.0
        return abs(b - a) / abs(a) * 100.0
    except Exception:
        return float("nan")


def _norm_key(k):
    # collapse array indices so recent_1s[0..59].close aggregates into one row
    return re.sub(r"\[\d+\]", "[*]", k)


def full_report(L, S, common, rtol, atol):
    """Full field-by-field reconciliation across ALL cycles (not just first
    divergence). For every field (arrays collapsed) reports match/diff counts
    and drift, grouped by causal section."""
    agg = {}  # norm_key -> stats
    for ts in common:
        lf = dict(ordered_fields(L[ts]))
        sf = dict(ordered_fields(S[ts]))
        for key, lv in lf.items():
            if key not in sf:
                continue
            sv = sf[key]
            nk = _norm_key(key)
            a = agg.setdefault(nk, {"n": 0, "ndiff": 0, "maxrel": 0.0, "sumrel": 0.0, "ex": None})
            a["n"] += 1
            if differ(lv, sv, rtol, atol):
                a["ndiff"] += 1
                rd = reldiff(lv, sv) if isinstance(lv, (int, float)) and isinstance(sv, (int, float)) else float("nan")
                if isinstance(rd, float) and rd == rd and rd != float("inf"):
                    a["maxrel"] = max(a["maxrel"], rd)
                    a["sumrel"] += rd
                if a["ex"] is None:
                    a["ex"] = (ts, lv, sv)

    def section_of(nk):
        return nk.split(".")[0].split("[")[0]

    order = {s: i for i, s in enumerate(SECTION_ORDER)}
    keys = sorted(agg, key=lambda k: (order.get(section_of(k), 99), k))
    n_match = sum(1 for k in agg if agg[k]["ndiff"] == 0)
    n_diff = len(agg) - n_match
    print(f"\n=== FULL RECONCILIATION ({len(agg)} fields; {n_match} match, {n_diff} diverge) ===")
    cur = None
    for k in keys:
        sec = section_of(k)
        if sec != cur:
            cur = sec
            print(f"\n--- {sec} ---")
        a = agg[k]
        if a["ndiff"] == 0:
            print(f"  MATCH  {k:42} {a['n']}/{a['n']}")
        else:
            mean = a["sumrel"] / a["ndiff"] if a["ndiff"] else 0.0
            ex = a["ex"]
            exs = f"  e.g. ts={ex[0]} {ex[1]} vs {ex[2]}" if ex else ""
            print(f"  DIFF   {k:42} {a['ndiff']}/{a['n']} cyc  max {a['maxrel']:.4f}%  mean {mean:.4f}%{exs}")
    print("\n--- diverging fields, by section (summary) ---")
    bysec = defaultdict(list)
    for k in agg:
        if agg[k]["ndiff"]:
            bysec[section_of(k)].append(k)
    for s in SECTION_ORDER:
        if bysec.get(s):
            print(f"  {s:16} {len(bysec[s])}: {', '.join(sorted(x.split('.',1)[-1] for x in bysec[s]))}")
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--dir", type=Path, default=None)
    p.add_argument("--local", type=Path, default=None)
    p.add_argument("--shadow", type=Path, default=None)
    p.add_argument("--rtol", type=float, default=1e-6)
    p.add_argument("--atol", type=float, default=1e-9)
    p.add_argument("--max-report", type=int, default=20)
    p.add_argument("--full", action="store_true",
                   help="full field-by-field reconciliation across all cycles")
    a = p.parse_args()

    if a.dir:
        local_p = a.dir / "divergence_trace_local.jsonl"
        shadow_p = a.dir / "divergence_trace_shadow.jsonl"
    else:
        local_p, shadow_p = a.local, a.shadow
    if not local_p or not shadow_p or not Path(local_p).exists() or not Path(shadow_p).exists():
        print(f"ERROR: need both traces. local={local_p} shadow={shadow_p}")
        return 2

    L, S = load(local_p), load(shadow_p)
    common = sorted(set(L) & set(S))
    only_l = sorted(set(L) - set(S))
    only_s = sorted(set(S) - set(L))
    print(f"local cycles={len(L)} shadow cycles={len(S)} common={len(common)} "
          f"only_local={len(only_l)} only_shadow={len(only_s)}")
    if not common:
        print("No shared ts_ms — windows don't overlap. Check the run window.")
        return 1

    if a.full:
        return full_report(L, S, common, a.rtol, a.atol)

    first_div_ts = None
    first_div_field = None
    section_hist = {}
    reported = 0
    print("\n--- per-cycle first divergence (causal order) ---")
    for ts in common:
        lf = ordered_fields(L[ts])
        sf = dict(ordered_fields(S[ts]))
        hit = None
        for key, lv in lf:
            if key not in sf:
                continue
            sv = sf[key]
            if differ(lv, sv, a.rtol, a.atol):
                hit = (key, lv, sv)
                break
        if hit is None:
            continue
        key, lv, sv = hit
        sec = key.split(".")[0].split("[")[0]
        section_hist[sec] = section_hist.get(sec, 0) + 1
        if first_div_ts is None:
            first_div_ts = ts
            first_div_field = hit
        if reported < a.max_report:
            rd = reldiff(lv, sv) if isinstance(lv, (int, float)) and isinstance(sv, (int, float)) else ""
            rd = f"  Δ={rd:.4f}%" if isinstance(rd, float) else ""
            print(f"ts={ts}  [{sec}]  {key}\n    local ={lv}\n    shadow={sv}{rd}")
            reported += 1

    print("\n--- summary ---")
    if first_div_ts is None:
        print("NO DIVERGENCE on shared cycles — local and shadow grids are identical.")
        return 0
    k, lv, sv = first_div_field
    print(f"EARLIEST divergence: ts_ms={first_div_ts}")
    print(f"  first divergent field: {k}")
    print(f"  local ={lv}")
    print(f"  shadow={sv}")
    print("\nFirst-divergent-field by section (how many cycles each layer led):")
    for sec, n in sorted(section_hist.items(), key=lambda kv: -kv[1]):
        print(f"  {sec:16} {n}")
    print("\nRead this top-down: the section of the EARLIEST divergence is the "
          "root layer; everything downstream is cascade.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
