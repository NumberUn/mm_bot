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


REASON_TO_TYPE = {
    'Trigger price reached': 'trigger_open',
    'take_profit': 'take_profit',
    'Sim take_profit': 'take_profit',
    'Stop loss reached': 'stop_loss',
    'Sim stop_loss': 'stop_loss',
    'limit order': 'limit',
    'limit closing': 'limit',
    'timeout': 'timeout_close',
}


def normalize_order_type(order_type: str, reason: str = '') -> str:
    """Normalize order_type across sources to a common vocabulary."""
    if reason and reason in REASON_TO_TYPE:
        return REASON_TO_TYPE[reason]
    mapping = {
        'trigger_open': 'trigger_open',
        'trigger_close': 'trigger_close',
        'trigger_limit': 'trigger_limit',
        'take_profit': 'take_profit',
        'stop_loss': 'stop_loss',
        'timeout_close': 'timeout_close',
        'timeout': 'timeout_close',
        'limit': 'limit',
    }
    return mapping.get(order_type, order_type)


def parse_log_deals(log_path: str) -> list[dict]:
    """Parse deals from btc_log.txt."""
    deals = []
    with open(log_path) as f:
        lines = f.readlines()

    i = 0
    while i < len(lines):
        line = lines[i].rstrip()

        # Limit/trigger orders:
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
                'order_type': normalize_order_type(order_type),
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
                otype = normalize_order_type(reason)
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


def _safe_float(val, default=0.0) -> float:
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def get_simulator_deals(db_path: str) -> list[dict]:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("SELECT timestamp, price, size, side, order_type FROM simulator_deals ORDER BY timestamp")
    rows = cur.fetchall()
    conn.close()
    return [{'timestamp_ms': r[0], 'price': _safe_float(r[1]), 'size': _safe_float(r[2]),
             'side': r[3], 'order_type': normalize_order_type(r[4])}
            for r in rows if _safe_float(r[1]) > 0]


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
    deals = []
    for r in rows:
        price = _safe_float(r[1])
        size = _safe_float(r[2])
        if price <= 0 or size <= 0:
            continue
        deals.append({
            'timestamp_ms': r[0],
            'price': price,
            'size': size,
            'side': r[3],
            'order_type': normalize_order_type(r[4], r[5]),
            'raw_order_type': r[4],
            'reason': r[5],
        })
    return deals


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
        return (d['side'], d['order_type'])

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
    if max_len > 0:
        print(f"    Direction-only LCS: {dir_lcs} / max {max_len} = {100.0 * dir_lcs / max_len:.1f}%")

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
    if all_types_a:
        print(f"    By type: ", end="")
        parts = []
        for ot, total in sorted(all_types_a.items()):
            matched = type_stats.get(ot, 0)
            parts.append(f"{ot}: {matched}/{total}")
        print(", ".join(parts))

    # Type cross-match: what types matched what
    if pairs:
        cross = {}
        for s, t in pairs:
            key = (s['order_type'], t['order_type'])
            cross[key] = cross.get(key, 0) + 1
        if any(k[0] != k[1] for k in cross):
            print(f"    Type cross-match:")
            for (st, tt), cnt in sorted(cross.items()):
                label = "  OK " if st == tt else " DIFF"
                print(f"      {label} {name_a}:{st} ↔ {name_b}:{tt} = {cnt}")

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


def group_into_cycles(deals: list[dict]) -> list[dict]:
    """Group deals into open→close cycles based on position accumulation."""
    cycles = []
    current_pos = 0.0
    cycle_deals = []
    for d in deals:
        delta = d['size'] if d['side'] == 'buy' else -d['size']
        prev_pos = current_pos
        current_pos += delta

        cycle_deals.append(d)

        if abs(current_pos) < 1e-9 and abs(prev_pos) > 1e-9:
            open_deals = [x for x in cycle_deals if x['order_type'] in ('trigger_open', 'limit')]
            close_deals = [x for x in cycle_deals if x['order_type'] in ('take_profit', 'stop_loss', 'trigger_close', 'timeout_close')]
            close_type = close_deals[-1]['order_type'] if close_deals else 'unknown'

            open_vol = sum(x['price'] * x['size'] for x in open_deals)
            close_vol = sum(x['price'] * x['size'] for x in close_deals)

            cycles.append({
                'n_deals': len(cycle_deals),
                'n_opens': len(open_deals),
                'close_type': close_type,
                'direction': 'long' if any(x['side'] == 'buy' for x in open_deals) else 'short',
                'open_vol': open_vol,
                'close_vol': close_vol,
                'ts_start': cycle_deals[0]['timestamp_ms'],
                'ts_end': cycle_deals[-1]['timestamp_ms'],
            })
            cycle_deals = []

    return cycles


def print_cycle_comparison(cycles_a: list[dict], cycles_b: list[dict], name_a: str, name_b: str):
    """Compare trade cycles between two sources."""
    print(f"  {name_a}: {len(cycles_a)} cycles  |  {name_b}: {len(cycles_b)} cycles")

    if not cycles_a or not cycles_b:
        return

    for name, cycles in [(name_a, cycles_a), (name_b, cycles_b)]:
        tp = sum(1 for c in cycles if c['close_type'] == 'take_profit')
        sl = sum(1 for c in cycles if c['close_type'] == 'stop_loss')
        other = len(cycles) - tp - sl
        long_n = sum(1 for c in cycles if c['direction'] == 'long')
        short_n = len(cycles) - long_n
        avg_opens = sum(c['n_opens'] for c in cycles) / len(cycles) if cycles else 0
        durations = [(c['ts_end'] - c['ts_start']) / 60000 for c in cycles]
        avg_dur = sum(durations) / len(durations) if durations else 0
        print(f"    {name}: TP={tp} SL={sl} other={other} | long={long_n} short={short_n} | "
              f"avg_opens={avg_opens:.1f} avg_dur={avg_dur:.1f}min")

    # Match cycles by timestamp overlap
    matched = 0
    dir_match = 0
    close_match = 0
    used_b = [False] * len(cycles_b)
    for ca in cycles_a:
        for j, cb in enumerate(cycles_b):
            if used_b[j]:
                continue
            if abs(ca['ts_start'] - cb['ts_start']) < 120_000:
                matched += 1
                used_b[j] = True
                if ca['direction'] == cb['direction']:
                    dir_match += 1
                if ca['close_type'] == cb['close_type']:
                    close_match += 1
                break

    if matched > 0:
        print(f"    Matched cycles (by start time ±2min): {matched}")
        print(f"      Direction match: {dir_match}/{matched} ({100*dir_match/matched:.0f}%)")
        print(f"      Close type match: {close_match}/{matched} ({100*close_match/matched:.0f}%)")


def main():
    base = Path(__file__).parent
    db_path = base / "orders_BTC.db"
    log_path = base / "btc_log.txt"

    if not db_path.exists():
        print(f"ERROR: DB not found: {db_path}")
        return

    log_deals = parse_log_deals(str(log_path)) if log_path.exists() else []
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
    price_pct = 0.001    # 0.1% price tolerance (trigger orders have market slippage)
    size_pct = 0.15      # 15% size tolerance
    ts_tol_db = 10_000   # 10s for sim vs real (trigger orders may have delay)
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
    if log_deals:
        print("2. LOG (offline) vs SIMULATOR_DEALS (live)")
        print_comparison("Log", log_deals, "Sim", sim_deals, ts_tol_log, price_pct, size_pct)
        print()

        # 3. Log vs Real
        print("3. LOG (offline) vs REAL (buy+sell_deals)")
        print_comparison("Log", log_deals, "Real", real_deals, ts_tol_log, price_pct, size_pct)
        print()
    else:
        print("2-3. Skipped: no log deals parsed (btc_log.txt empty or no matching lines)")
        print()

    # --- Subsequence Analysis ---
    print("=" * 80)
    print("SUBSEQUENCE ANALYSIS (direction + type ordering)")
    print("=" * 80)
    print()
    subsequence_analysis(sim_deals, real_deals, "Sim", "Real")
    print()
    if log_deals:
        subsequence_analysis(log_deals, sim_deals, "Log", "Sim")
        print()
        subsequence_analysis(log_deals, real_deals, "Log", "Real")
        print()

    # --- Cycle Analysis ---
    print("=" * 80)
    print("CYCLE ANALYSIS (open→close trade cycles)")
    print("=" * 80)
    print()
    sim_cycles = group_into_cycles(sim_deals)
    real_cycles = group_into_cycles(real_deals)
    log_cycles = group_into_cycles(log_deals) if log_deals else []
    print_cycle_comparison(sim_cycles, real_cycles, "Sim", "Real")
    print()
    if log_cycles:
        print_cycle_comparison(log_cycles, sim_cycles, "Log", "Sim")
        print()

    # --- Side-by-side all deals ---
    max_show = min(25, max(len(sim_deals), len(real_deals)))
    print("=" * 80)
    print(f"DETAILED: First {max_show} sim deals vs real deals (side by side)")
    print("=" * 80)
    for idx in range(max_show):
        s = sim_deals[idx] if idx < len(sim_deals) else None
        r = real_deals[idx] if idx < len(real_deals) else None

        if s and r:
            ts_diff = abs(s['timestamp_ms'] - r['timestamp_ms']) / 1000
            avg_px = (s['price'] + r['price']) / 2
            px_diff_pct = abs(s['price'] - r['price']) / avg_px * 100 if avg_px > 0 else 0
            avg_sz = (s['size'] + r['size']) / 2
            sz_diff_pct = abs(s['size'] - r['size']) / avg_sz * 100 if avg_sz > 0 else 0
            match_flag = "OK" if deals_match_relative(s, r, ts_tol_db, price_pct, size_pct) else "MISS"
            type_flag = " " if s['order_type'] == r['order_type'] else "T"
            print(f"  [{match_flag:4s}{type_flag}] Sim: {fmt_dt(s['timestamp_ms'])} {s['side']:4s} px={s['price']:<10.1f} "
                  f"sz={s['size']:.4f} {s['order_type']}")
            print(f"          Real: {fmt_dt(r['timestamp_ms'])} {r['side']:4s} px={r['price']:<10.1f} "
                  f"sz={r['size']:.4f} {r['order_type']} ({r.get('reason','')})")
            print(f"          Δt={ts_diff:.1f}s  Δpx={px_diff_pct:.4f}%  Δsz={sz_diff_pct:.2f}%")
        elif s:
            print(f"  [SIM  ] Sim: {fmt_dt(s['timestamp_ms'])} {s['side']:4s} px={s['price']:<10.1f} "
                  f"sz={s['size']:.4f} {s['order_type']}")
            print(f"          Real: ---")
        elif r:
            print(f"  [REAL ] Sim: ---")
            print(f"          Real: {fmt_dt(r['timestamp_ms'])} {r['side']:4s} px={r['price']:<10.1f} "
                  f"sz={r['size']:.4f} {r['order_type']} ({r.get('reason','')})")
        print()

    print("=" * 80)


if __name__ == "__main__":
    main()
