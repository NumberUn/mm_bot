#!/usr/bin/env python3
"""
Compare deals across three sources:
1. simulator_deals (DB) - Live simulator deals
2. buy_deals + sell_deals (DB) - Real trades  
3. btc_log.txt - Offline simulator deals

Reports match percentages between each pair.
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

        # Format 1: Limit/trend orders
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

        # Format 2: stop_loss / take_profit / timeout - multi-line block
        sl_tp_match = re.search(
            r'trade_simulator \d+ (stop_loss|take_profit|timeout)\s*$', line
        )
        if sl_tp_match:
            reason = sl_tp_match.group(1)
            # Next lines: datetime, sz, pnl, fee, bal, px, avpx, vol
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
                # sz sign: negative = short position closed = buy to close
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


def deals_match(a: dict, b: dict, ts_tol_ms: int, price_tol: float, size_tol: float) -> bool:
    if a['side'] != b['side']:
        return False
    if abs(a['timestamp_ms'] - b['timestamp_ms']) > ts_tol_ms:
        return False
    if abs(a['price'] - b['price']) > price_tol:
        return False
    if abs(a['size'] - b['size']) > size_tol:
        return False
    return True


def count_matches(source: list[dict], target: list[dict],
                  ts_tol_ms: int = 5_000, price_tol: float = 20.0,
                  size_tol: float = 0.002) -> tuple[int, list]:
    """Returns (matched_count, list of (source_deal, target_deal) pairs)."""
    used = [False] * len(target)
    pairs = []
    for s in source:
        for j, t in enumerate(target):
            if used[j]:
                continue
            if deals_match(s, t, ts_tol_ms, price_tol, size_tol):
                used[j] = True
                pairs.append((s, t))
                break
    return len(pairs), pairs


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


def print_comparison(name_a, deals_a, name_b, deals_b, ts_tol_ms, price_tol, size_tol):
    n_matched, pairs = count_matches(deals_a, deals_b, ts_tol_ms, price_tol, size_tol)

    pct_a = 100.0 * n_matched / len(deals_a) if deals_a else 0
    pct_b = 100.0 * n_matched / len(deals_b) if deals_b else 0

    print(f"  {name_a} ({len(deals_a)}) vs {name_b} ({len(deals_b)})")
    print(f"    Matched: {n_matched}")
    print(f"    {pct_a:.1f}% of {name_a} matched")
    print(f"    {pct_b:.1f}% of {name_b} matched")

    # Show match rate by deal type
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

    # Show sample unmatched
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

    # --- Summary ---
    print_deal_summary(log_deals, "Log (offline sim)")
    print()
    print_deal_summary(sim_deals, "simulator_deals (live sim)")
    print()
    print_deal_summary(real_deals, "Real (buy+sell_deals)")
    print()

    # --- Check time overlap ---
    def time_range(deals):
        if not deals:
            return (0, 0)
        return (min(d['timestamp_ms'] for d in deals), max(d['timestamp_ms'] for d in deals))

    log_range = time_range(log_deals)
    sim_range = time_range(sim_deals)
    real_range = time_range(real_deals)

    def overlap(r1, r2):
        return max(r1[0], r2[0]) <= min(r1[1], r2[1])

    log_sim_overlap = overlap(log_range, sim_range) if log_deals and sim_deals else False
    log_real_overlap = overlap(log_range, real_range) if log_deals and real_deals else False
    sim_real_overlap = overlap(sim_range, real_range) if sim_deals and real_deals else False

    print("Time overlap:")
    print(f"  Log vs Sim:  {'YES' if log_sim_overlap else 'NO'}")
    print(f"  Log vs Real: {'YES' if log_real_overlap else 'NO'}")
    print(f"  Sim vs Real: {'YES' if sim_real_overlap else 'NO'}")
    print()

    # --- Matching ---
    # Tolerances: timestamp ±5s (sim vs real run together), price ±$20, size ±0.002
    ts_tol_db = 5_000  # 5 seconds for sim vs real (both live)
    ts_tol_log = 600_000  # 10 minutes for log vs DB (offline vs live, minute-precision)
    price_tol = 20.0
    size_tol = 0.002

    print("=" * 80)
    print(f"MATCHING (ts_tol=±5s sim/real, ±10min log/DB, price ±${price_tol:.0f}, size ±{size_tol})")
    print("=" * 80)
    print()

    # 1. Sim vs Real
    print("1. SIMULATOR_DEALS (live) vs REAL (buy+sell_deals)")
    print_comparison("Sim", sim_deals, "Real", real_deals, ts_tol_db, price_tol, size_tol)
    print()

    # 2. Log vs Sim
    print("2. LOG (offline) vs SIMULATOR_DEALS (live)")
    if not log_sim_overlap:
        print("  ** NO TIME OVERLAP - periods don't intersect **")
        print(f"  Log:  {fmt_dt(log_range[0])} .. {fmt_dt(log_range[1])}")
        print(f"  Sim:  {fmt_dt(sim_range[0])} .. {fmt_dt(sim_range[1])}")
        print("  Match: 0 / 0 = N/A")
    else:
        print_comparison("Log", log_deals, "Sim", sim_deals, ts_tol_log, price_tol * 10, size_tol)
    print()

    # 3. Log vs Real
    print("3. LOG (offline) vs REAL (buy+sell_deals)")
    if not log_real_overlap:
        print("  ** NO TIME OVERLAP - periods don't intersect **")
        print(f"  Log:  {fmt_dt(log_range[0])} .. {fmt_dt(log_range[1])}")
        print(f"  Real: {fmt_dt(real_range[0])} .. {fmt_dt(real_range[1])}")
        print("  Match: 0 / 0 = N/A")
    else:
        print_comparison("Log", log_deals, "Real", real_deals, ts_tol_log, price_tol * 10, size_tol)
    print()

    # --- Detailed Sim vs Real side-by-side ---
    print("=" * 80)
    print("DETAILED: First 15 sim deals vs real deals (side by side)")
    print("=" * 80)
    for idx in range(min(15, len(sim_deals), len(real_deals))):
        s = sim_deals[idx]
        r = real_deals[idx]
        ts_diff = abs(s['timestamp_ms'] - r['timestamp_ms']) / 1000
        px_diff = abs(s['price'] - r['price'])
        sz_diff = abs(s['size'] - r['size'])
        match_flag = "OK" if deals_match(s, r, ts_tol_db, price_tol, size_tol) else "MISS"
        print(f"  [{match_flag:4s}] Sim: {fmt_dt(s['timestamp_ms'])} {s['side']:4s} px={s['price']:<10.1f} "
              f"sz={s['size']:.4f} {s['order_type']}")
        print(f"         Real: {fmt_dt(r['timestamp_ms'])} {r['side']:4s} px={r['price']:<10.1f} "
              f"sz={r['size']:.4f} {r.get('order_type','')} ({r.get('reason','')})")
        print(f"         Δt={ts_diff:.1f}s  Δpx=${px_diff:.1f}  Δsz={sz_diff:.5f}")
        print()

    print("=" * 80)


if __name__ == "__main__":
    main()
