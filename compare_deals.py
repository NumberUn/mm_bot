#!/usr/bin/env python3
"""
Compare deals across three sources:
1. simulator_deals (DB) - Live simulator deals
2. buy_deals + sell_deals (DB) - Real trades  
3. btc_log.txt - Offline simulator deals

Reports match percentages between each pair, using relative tolerances.
Includes subsequence match analysis.
"""

import re
import sqlite3
from datetime import datetime
from pathlib import Path


def parse_log_deals(log_path: str) -> list[dict]:
    """Parse deals from btc_log.txt."""
    deals = []
    with open(log_path) as f:
        lines = f.readlines()

    i = 0
    while i < len(lines):
        line = lines[i].rstrip()

        # Limit/trend orders:
        # "... Dt 2026-03-06 23:27 CurPx 68277.5 sz -0.0034 ... limit pnl: 0"
        match = re.search(
            r'Dt (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) CurPx ([\d.]+) sz ([-\d.]+) .*? '
            r'(limit|trigger_limit|trigger_close|trigger_open) pnl',
            line
        )
        if match:
            dt_str, price_str, sz_str, order_type = match.groups()
            dt = datetime.strptime(dt_str + ":00", "%Y-%m-%d %H:%M:%S")
            ts_ms = int(dt.timestamp() * 1000)
            price = float(price_str)
            size = float(sz_str)
            side = 'sell' if size < 0 else 'buy'
            size = abs(size)
            deals.append({
                'timestamp_ms': ts_ms,
                'price': price,
                'size': size,
                'side': side,
                'order_type': order_type,
            })
            i += 1
            continue

        # stop_loss / take_profit / timeout multi-line block
        sl_tp_match = re.search(
            r'trade_simulator \d+ (stop_loss|take_profit|timeout)\s*$', line
        )
        if sl_tp_match:
            reason = sl_tp_match.group(1)
            if i + 7 >= len(lines):
                i += 1
                continue
            dt_match = re.search(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})', lines[i + 1])
            if not dt_match:
                i += 1
                continue
            dt = datetime.strptime(dt_match.group(1), "%Y-%m-%d %H:%M:%S")
            ts_ms = int(dt.timestamp() * 1000)

            sz_val = px_val = None
            for j in range(i + 1, min(i + 9, len(lines))):
                sz_m = re.search(r'^\s*sz\s+([-\d.]+)', lines[j])
                px_m = re.search(r'^\s*px\s+([\d.]+)', lines[j])
                if sz_m and sz_val is None:
                    sz_val = float(sz_m.group(1))
                if px_m and px_val is None:
                    px_val = float(px_m.group(1))

            if sz_val is not None and px_val is not None:
                side = 'buy' if sz_val < 0 else 'sell'
                otype = {'stop_loss': 'stop_loss', 'take_profit': 'take_profit',
                         'timeout': 'timeout_close'}.get(reason, reason)
                deals.append({
                    'timestamp_ms': ts_ms,
                    'price': px_val,
                    'size': abs(sz_val),
                    'side': side,
                    'order_type': otype,
                })
            i += 1
            continue

        i += 1

    return deals


def get_simulator_deals(db_path: str) -> list[dict]:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("SELECT timestamp, price, size, side, order_type FROM simulator_deals ORDER BY timestamp")
    rows = cur.fetchall()
    conn.close()
    return [{'timestamp_ms': r[0], 'price': r[1], 'size': r[2], 'side': r[3], 'order_type': r[4]}
            for r in rows]


def get_real_deals(db_path: str) -> list[dict]:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute(
        "SELECT timestamp, price, size, 'buy', order_type, reason FROM buy_deals "
        "UNION ALL SELECT timestamp, price, size, 'sell', order_type, reason FROM sell_deals "
        "ORDER BY timestamp"
    )
    rows = cur.fetchall()
    conn.close()
    return [{'timestamp_ms': r[0], 'price': r[1], 'size': r[2], 'side': r[3],
             'order_type': r[4], 'reason': r[5]}
            for r in rows]


def deals_match_relative(a: dict, b: dict, ts_tol_ms: int, price_pct: float, size_pct: float) -> bool:
    """Match deals using relative tolerances for price and size."""
    if a['side'] != b['side']:
        return False
    if abs(a['timestamp_ms'] - b['timestamp_ms']) > ts_tol_ms:
        return False
    avg_price = (a['price'] + b['price']) / 2
    if avg_price > 0 and abs(a['price'] - b['price']) / avg_price > price_pct:
        return False
    avg_size = (a['size'] + b['size']) / 2
    if avg_size > 0 and abs(a['size'] - b['size']) / avg_size > size_pct:
        return False
    return True


def count_matches(source: list[dict], target: list[dict],
                  ts_tol_ms: int, price_pct: float, size_pct: float) -> tuple[int, list]:
    """Returns (matched_count, list of (source_deal, target_deal) pairs)."""
    used = [False] * len(target)
    pairs = []
    for s in source:
        for j, t in enumerate(target):
            if used[j]:
                continue
            if deals_match_relative(s, t, ts_tol_ms, price_pct, size_pct):
                used[j] = True
                pairs.append((s, t))
                break
    return len(pairs), pairs


def lcs_length(seq_a: list, seq_b: list) -> int:
    """Longest Common Subsequence length via DP."""
    n, m = len(seq_a), len(seq_b)
    if n == 0 or m == 0:
        return 0
    prev = [0] * (m + 1)
    for i in range(1, n + 1):
        cur = [0] * (m + 1)
        for j in range(1, m + 1):
            if seq_a[i - 1] == seq_b[j - 1]:
                cur[j] = prev[j - 1] + 1
            else:
                cur[j] = max(prev[j], cur[j - 1])
        prev = cur
    return prev[m]


def subsequence_analysis(deals_a: list[dict], deals_b: list[dict], name_a: str, name_b: str):
    """Check if deals of same direction and type go in the same order."""
    def deal_key(d):
        otype = d.get('order_type', 'unknown')
        if otype in ('limit', 'trigger_limit', 'trigger_close', 'trigger_open'):
            otype_norm = 'limit'
        elif otype in ('stop_loss', 'Stop loss reached'):
            otype_norm = 'stop_loss'
        elif otype in ('take_profit',):
            otype_norm = 'take_profit'
        elif otype in ('timeout', 'timeout_close') or (isinstance(otype, str) and 'timeout' in otype.lower()):
            otype_norm = 'timeout'
        else:
            otype_norm = otype
        return (d['side'], otype_norm)

    seq_a = [deal_key(d) for d in deals_a]
    seq_b = [deal_key(d) for d in deals_b]

    lcs_len = lcs_length(seq_a, seq_b)
    max_len = max(len(seq_a), len(seq_b))
    min_len = min(len(seq_a), len(seq_b))

    print(f"  Subsequence analysis: {name_a} ({len(seq_a)} deals) vs {name_b} ({len(seq_b)} deals)")
    print(f"    LCS length: {lcs_len}")
    if max_len > 0:
        print(f"    LCS / max(len): {100.0 * lcs_len / max_len:.1f}%")
    if min_len > 0:
        print(f"    LCS / min(len): {100.0 * lcs_len / min_len:.1f}%")

    # Direction-only subsequence (ignoring type)
    dir_a = [d['side'] for d in deals_a]
    dir_b = [d['side'] for d in deals_b]
    dir_lcs = lcs_length(dir_a, dir_b)
    print(f"    Direction-only LCS: {dir_lcs} / max {max_len} = {100.0 * dir_lcs / max_len:.1f}%" if max_len > 0 else "")

    # Show where sequences first diverge
    diverge_idx = None
    for k in range(min(len(seq_a), len(seq_b))):
        if seq_a[k] != seq_b[k]:
            diverge_idx = k
            break
    if diverge_idx is not None:
        print(f"    First divergence at deal #{diverge_idx + 1}:")
        ctx_start = max(0, diverge_idx - 1)
        ctx_end = min(min(len(seq_a), len(seq_b)), diverge_idx + 3)
        for k in range(ctx_start, ctx_end):
            marker = " >>>" if k == diverge_idx else "    "
            print(f"     {marker} [{k+1}] {name_a}: {seq_a[k]}  |  {name_b}: {seq_b[k]}")
    elif len(seq_a) == len(seq_b) and len(seq_a) > 0:
        print(f"    Sequences are identical in direction+type ordering!")
    elif len(seq_a) != len(seq_b):
        shorter = name_a if len(seq_a) < len(seq_b) else name_b
        longer = name_b if len(seq_a) < len(seq_b) else name_a
        print(f"    {shorter} is a prefix of {longer} (shorter has {min_len} deals, longer has {max_len})")


def fmt_dt(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000).strftime('%Y-%m-%d %H:%M:%S')


def print_deal_summary(deals: list[dict], name: str):
    if not deals:
        print(f"  {name}: 0 deals")
        return
    ts_min = min(d['timestamp_ms'] for d in deals)
    ts_max = max(d['timestamp_ms'] for d in deals)
    buy_n = sum(1 for d in deals if d['side'] == 'buy')
    sell_n = sum(1 for d in deals if d['side'] == 'sell')
    vol = sum(d['price'] * d['size'] for d in deals)

    types = {}
    for d in deals:
        ot = d['order_type']
        types[ot] = types.get(ot, 0) + 1

    print(f"  {name}: {len(deals)} deals")
    print(f"    Period: {fmt_dt(ts_min)} .. {fmt_dt(ts_max)}")
    print(f"    Buy: {buy_n}  |  Sell: {sell_n}")
    print(f"    Volume: ${vol:,.2f}")
    print(f"    By type: {types}")


def print_comparison(name_a, deals_a, name_b, deals_b, ts_tol_ms, price_pct, size_pct):
    n_matched, pairs = count_matches(deals_a, deals_b, ts_tol_ms, price_pct, size_pct)

    pct_a = 100.0 * n_matched / len(deals_a) if deals_a else 0
    pct_b = 100.0 * n_matched / len(deals_b) if deals_b else 0

    print(f"  {name_a} ({len(deals_a)}) vs {name_b} ({len(deals_b)})")
    print(f"    Matched: {n_matched}")
    print(f"    {pct_a:.1f}% of {name_a} matched")
    print(f"    {pct_b:.1f}% of {name_b} matched")

    # Match rate by deal type
    type_stats = {}
    for s, t in pairs:
        ot = s.get('order_type', 'unknown')
        type_stats[ot] = type_stats.get(ot, 0) + 1
    all_types_a = {}
    for d in deals_a:
        ot = d.get('order_type', 'unknown')
        all_types_a[ot] = all_types_a.get(ot, 0) + 1
    if type_stats:
        print(f"    By type: ", end="")
        parts = []
        for ot, total in sorted(all_types_a.items()):
            matched = type_stats.get(ot, 0)
            parts.append(f"{ot}: {matched}/{total}")
        print(", ".join(parts))

    # Delta stats for matched pairs
    if pairs:
        ts_deltas = [abs(s['timestamp_ms'] - t['timestamp_ms']) / 1000 for s, t in pairs]
        px_deltas_pct = [abs(s['price'] - t['price']) / ((s['price'] + t['price']) / 2) * 100 for s, t in pairs]
        sz_deltas_pct = []
        for s, t in pairs:
            avg_sz = (s['size'] + t['size']) / 2
            if avg_sz > 0:
                sz_deltas_pct.append(abs(s['size'] - t['size']) / avg_sz * 100)
        print(f"    Match quality (matched pairs):")
        print(f"      Timestamp: avg {sum(ts_deltas)/len(ts_deltas):.1f}s, max {max(ts_deltas):.1f}s")
        print(f"      Price: avg {sum(px_deltas_pct)/len(px_deltas_pct):.4f}%, max {max(px_deltas_pct):.4f}%")
        if sz_deltas_pct:
            print(f"      Size: avg {sum(sz_deltas_pct)/len(sz_deltas_pct):.2f}%, max {max(sz_deltas_pct):.2f}%")

    # Sample unmatched
    matched_source_set = set(id(p[0]) for p in pairs)
    unmatched = [d for d in deals_a if id(d) not in matched_source_set]
    if unmatched:
        print(f"    Sample unmatched from {name_a} (first 5):")
        for d in unmatched[:5]:
            print(f"      {fmt_dt(d['timestamp_ms'])} {d['side']:4s} px={d['price']:.1f} "
                  f"sz={d['size']:.4f} type={d['order_type']}")

    return n_matched, pct_a, pct_b


def main():
    base = Path(__file__).parent
    db_path = base / "orders_BTC.db"
    log_path = base / "btc_log.txt"

    if not db_path.exists():
        print(f"ERROR: DB not found: {db_path}")
        return
    if not log_path.exists():
        print(f"ERROR: Log not found: {log_path}")
        return

    log_deals = parse_log_deals(str(log_path))
    sim_deals = get_simulator_deals(str(db_path))
    real_deals = get_real_deals(str(db_path))

    print("=" * 80)
    print("DEAL COMPARISON: Log (offline) vs simulator_deals (live) vs Real")
    print("=" * 80)
    print()

    print_deal_summary(log_deals, "Log (offline sim)")
    print()
    print_deal_summary(sim_deals, "simulator_deals (live sim)")
    print()
    print_deal_summary(real_deals, "Real (buy+sell_deals)")
    print()

    # Relative tolerances
    price_pct = 0.0005   # 0.05% price tolerance
    size_pct = 0.10      # 10% size tolerance
    ts_tol_db = 5_000    # 5s for sim vs real (both live, nearly synced)
    ts_tol_log = 120_000 # 2 min for log vs DB (offline has minute-precision timestamps)

    print("=" * 80)
    print(f"MATCHING (relative tolerances: price ±{price_pct*100:.2f}%, size ±{size_pct*100:.0f}%, "
          f"time ±{ts_tol_db/1000:.0f}s sim/real, ±{ts_tol_log/1000:.0f}s log/DB)")
    print("=" * 80)
    print()

    # 1. Sim vs Real
    print("1. SIMULATOR_DEALS (live) vs REAL (buy+sell_deals)")
    print_comparison("Sim", sim_deals, "Real", real_deals, ts_tol_db, price_pct, size_pct)
    print()

    # 2. Log vs Sim
    print("2. LOG (offline) vs SIMULATOR_DEALS (live)")
    print_comparison("Log", log_deals, "Sim", sim_deals, ts_tol_log, price_pct, size_pct)
    print()

    # 3. Log vs Real
    print("3. LOG (offline) vs REAL (buy+sell_deals)")
    print_comparison("Log", log_deals, "Real", real_deals, ts_tol_log, price_pct, size_pct)
    print()

    # --- Subsequence Analysis ---
    print("=" * 80)
    print("SUBSEQUENCE ANALYSIS (direction + type ordering)")
    print("=" * 80)
    print()
    subsequence_analysis(sim_deals, real_deals, "Sim", "Real")
    print()
    subsequence_analysis(log_deals, sim_deals, "Log", "Sim")
    print()
    subsequence_analysis(log_deals, real_deals, "Log", "Real")
    print()

    # --- Side-by-side first 15 deals ---
    print("=" * 80)
    print("DETAILED: First 15 sim deals vs real deals (side by side)")
    print("=" * 80)
    for idx in range(min(15, len(sim_deals), len(real_deals))):
        s = sim_deals[idx]
        r = real_deals[idx]
        ts_diff = abs(s['timestamp_ms'] - r['timestamp_ms']) / 1000
        avg_px = (s['price'] + r['price']) / 2
        px_diff_pct = abs(s['price'] - r['price']) / avg_px * 100 if avg_px > 0 else 0
        avg_sz = (s['size'] + r['size']) / 2
        sz_diff_pct = abs(s['size'] - r['size']) / avg_sz * 100 if avg_sz > 0 else 0
        match_flag = "OK" if deals_match_relative(s, r, ts_tol_db, price_pct, size_pct) else "MISS"
        print(f"  [{match_flag:4s}] Sim: {fmt_dt(s['timestamp_ms'])} {s['side']:4s} px={s['price']:<10.1f} "
              f"sz={s['size']:.4f} {s['order_type']}")
        print(f"         Real: {fmt_dt(r['timestamp_ms'])} {r['side']:4s} px={r['price']:<10.1f} "
              f"sz={r['size']:.4f} {r.get('order_type','')} ({r.get('reason','')})")
        print(f"         Δt={ts_diff:.1f}s  Δpx={px_diff_pct:.4f}%  Δsz={sz_diff_pct:.2f}%")
        print()

    print("=" * 80)


if __name__ == "__main__":
    main()
