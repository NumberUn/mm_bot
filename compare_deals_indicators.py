#!/usr/bin/env python3
"""
Compare deals AND their indicators between:
1. btc_log.txt (offline sim) - with DIAG blocks
2. simulator_deals (DB, live sim) - with diagnostics JSON

Outputs sequential deal-by-deal comparison with indicator deltas to understand
why offline vs live simulator diverge.
"""

import re
import json
import sqlite3
from datetime import datetime
from pathlib import Path


def parse_log_deals_with_diag(log_path: str) -> list[dict]:
    """Parse deals from btc_log.txt with their DIAG (indicator) blocks."""
    deals = []
    with open(log_path) as f:
        lines = f.readlines()

    i = 0
    while i < len(lines):
        line = lines[i].rstrip()

        # Limit/trend orders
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
            diag = {}
            if i + 1 < len(lines) and 'DIAG:' in lines[i + 1]:
                diag = _parse_diag_block(lines, i + 2)
            deals.append({
                'timestamp_ms': ts_ms,
                'price': price,
                'size': size,
                'side': side,
                'order_type': order_type,
                'diag': diag,
            })
            i += 1
            continue

        # stop_loss / take_profit / timeout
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
                diag = {}
                for j in range(i + 1, min(i + 12, len(lines))):
                    if 'DIAG:' in lines[j]:
                        diag = _parse_diag_block(lines, j + 1)
                        break
                deals.append({
                    'timestamp_ms': ts_ms,
                    'price': px_val,
                    'size': abs(sz_val),
                    'side': side,
                    'order_type': otype,
                    'diag': diag,
                })
            i += 1
            continue

        i += 1

    return deals


def _parse_diag_block(lines: list, start: int) -> dict:
    """Parse DIAG key=value block into dict."""
    diag = {}
    for k in range(start, min(start + 15, len(lines))):
        ln = lines[k].strip()
        if not ln or any(ln.startswith(x) for x in ('Progress', 'Stop', 'Limit', 'Fees', 'Take', 'Trend', 'Timeout')):
            break
        # pred_ts=2026-03-09T17:06:00 cur_px=68970.0
        pred_m = re.search(r'pred_ts=([\dT:-]+)', ln)
        cur_m = re.search(r'cur_px=([\d.]+)', ln)
        if pred_m:
            diag['pred_ts_str'] = pred_m.group(1)
        if cur_m:
            diag['cur_px'] = float(cur_m.group(1))
        # Numeric key=value pairs
        for m in re.finditer(r'(\w+)=([-\d.]+)', ln):
            key, val = m.group(1), m.group(2)
            if key in ('pred_ts', 'cur_px'):
                continue  # handled above
            try:
                diag[key] = float(val)
            except ValueError:
                diag[key] = val
    return diag


def get_simulator_deals_with_diagnostics(db_path: str) -> list[dict]:
    """Fetch simulator_deals with diagnostics JSON."""
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT timestamp, price, size, side, order_type, diagnostics "
            "FROM simulator_deals ORDER BY timestamp"
        )
    except sqlite3.OperationalError:
        cur.execute(
            "SELECT timestamp, price, size, side, order_type FROM simulator_deals ORDER BY timestamp"
        )
    rows = cur.fetchall()
    conn.close()

    result = []
    for r in rows:
        d = {
            'timestamp_ms': r[0],
            'price': r[1],
            'size': r[2],
            'side': r[3],
            'order_type': r[4],
        }
        diag = {}
        if len(r) > 5 and r[5]:
            try:
                diag = json.loads(r[5])
            except json.JSONDecodeError:
                pass
        d['diag'] = diag
        result.append(d)
    return result


def extract_sim_diag_flat(diag: dict) -> dict:
    """Flatten simulator diagnostics to comparable keys (prediction.*, market_indicators.*)."""
    flat = {}
    if not diag:
        return flat
    flat['first_ask_price'] = diag.get('first_ask_price')
    flat['first_bid_price'] = diag.get('first_bid_price')
    for k, v in diag.get('market_indicators', {}).items():
        flat[k] = v
    pred = diag.get('prediction', {})
    if pred:
        for k, v in pred.items():
            if isinstance(v, (int, float)):
                flat[k] = v
            elif k == 'timestamp':
                flat['pred_ts_str'] = str(v) if v else None
    return flat


def compare_indicators(log_diag: dict, sim_diag: dict) -> list[tuple]:
    """Compare two diag dicts, return list of (key, log_val, sim_val, diff_pct)."""
    key_map = {
        'first_ask': 'first_ask_price', 'first_bid': 'first_bid_price',
        'bb_upper': 'bb_upper', 'bb_lower': 'bb_lower',
        'bb_mid': 'bb_middle', 'bb_pos': 'bb_position',
        'pred_ts_str': 'pred_ts_str', 'cur_px': 'current_price',
        'vol_s': 'volatility_score_short', 'vol_m': 'volatility_score_medium',
        'vol_l': 'volatility_score_long', 'vol_g': 'volatility_score_global',
        'trend_s': 'trend_strength_short', 'trend_m': 'trend_strength_medium',
        'trend_l': 'trend_strength_long', 'trend_g': 'trend_strength_global',
        'res_s': 'resistance_short', 'res_m': 'resistance_medium',
        'res_l': 'resistance_long', 'res_g': 'resistance_global',
        'sup_s': 'support_short', 'sup_m': 'support_medium',
        'sup_l': 'support_long', 'sup_g': 'support_global',
        'atr_s': 'atr_short', 'atr_m': 'atr_medium',
        'atr_l': 'atr_long', 'atr_g': 'atr_global',
        'bb_up_s': 'bb_upper_short', 'bb_up_m': 'bb_upper_medium',
        'bb_up_l': 'bb_upper_long', 'bb_up_g': 'bb_upper_global',
        'bb_lo_s': 'bb_lower_short', 'bb_lo_m': 'bb_lower_medium',
        'bb_lo_l': 'bb_lower_long', 'bb_lo_g': 'bb_lower_global',
    }
    sim_flat = extract_sim_diag_flat(sim_diag)

    diffs = []
    for log_key, sim_key in key_map.items():
        log_val = log_diag.get(log_key)
        sim_val = sim_flat.get(sim_key)
        if log_val is None or sim_val is None:
            continue
        if isinstance(log_val, str) or isinstance(sim_val, str):
            diffs.append((log_key, log_val, sim_val, None))
            continue
        try:
            avg = (abs(log_val) + abs(sim_val)) / 2
            if avg > 1e-10:
                diff_pct = 100 * (log_val - sim_val) / avg
            else:
                diff_pct = 0 if log_val == sim_val else 999
            diffs.append((log_key, log_val, sim_val, diff_pct))
        except (TypeError, ZeroDivisionError):
            diffs.append((log_key, log_val, sim_val, None))
    return diffs


def fmt_dt(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000).strftime('%Y-%m-%d %H:%M:%S')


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

    log_deals = parse_log_deals_with_diag(str(log_path))
    sim_deals = get_simulator_deals_with_diagnostics(str(db_path))

    ts_tol_ms = 120_000  # 2 min for log vs sim

    print("=" * 90)
    print("INDICATOR COMPARISON: Log (offline) vs Simulator_deals (live)")
    print("=" * 90)
    print(f"Log: {len(log_deals)} deals | Sim: {len(sim_deals)} deals")
    print()

    # Match deals: for each Log deal, find next Sim deal (in order) with same side+type within 2min
    sim_ptr = 0
    matches = []

    for li, ld in enumerate(log_deals):
        best_sim = -1
        best_dt = float('inf')
        for si in range(sim_ptr, len(sim_deals)):
            sd = sim_deals[si]
            if ld['side'] != sd['side'] or ld['order_type'] != sd['order_type']:
                continue
            dt = abs(ld['timestamp_ms'] - sd['timestamp_ms'])
            if dt <= ts_tol_ms and dt < best_dt:
                best_dt = dt
                best_sim = si
        if best_sim >= 0:
            sim_ptr = best_sim + 1
            matches.append((li, best_sim))
        else:
            matches.append((li, -1))

    # Report first N deals with indicator comparison
    n_show = min(25, len(log_deals), len(sim_deals) + 10)
    for idx in range(n_show):
        if idx >= len(matches):
            break
        li, si = matches[idx]
        ld = log_deals[li]
        sd = sim_deals[si] if si >= 0 else None

        print("-" * 90)
        print(f"Deal #{idx + 1}  Log: {fmt_dt(ld['timestamp_ms'])} {ld['side']:4s} px={ld['price']:.1f} "
              f"sz={ld['size']:.4f} {ld['order_type']}")
        if sd:
            print(f"           Sim: {fmt_dt(sd['timestamp_ms'])} {sd['side']:4s} px={sd['price']:.1f} "
                  f"sz={sd['size']:.4f} {sd['order_type']}")
            dt_sec = abs(ld['timestamp_ms'] - sd['timestamp_ms']) / 1000
            print(f"           Δt={dt_sec:.1f}s  MATCHED")
        else:
            print(f"           Sim: NO MATCH (no sim deal with same side+type within 2min)")

        log_diag = ld.get('diag', {})
        sim_diag = sd.get('diag', {}) if sd else {}

        if log_diag and sim_diag:
            diffs = compare_indicators(log_diag, sim_diag)
            significant = [(k, lv, sv, dp) for k, lv, sv, dp in diffs
                          if dp is not None and abs(dp) > 0.5]
            if significant:
                print("           Indicator deltas (|diff|>0.5%):")
                for k, lv, sv, dp in significant[:12]:
                    print(f"             {k}: Log={lv:.4f} Sim={sv:.4f}  Δ={dp:+.2f}%")
            else:
                print("           Indicators: all within 0.5% (or no numeric comparison)")
        elif log_diag and not sim_diag:
            print("           Log has DIAG, Sim has no diagnostics in DB")
        elif not log_diag:
            print("           Log has no DIAG for this deal")

        print()

    # Summary of match rate
    n_matched = sum(1 for _, si in matches if si >= 0)
    print("=" * 90)
    print(f"SUMMARY: {n_matched}/{len(log_deals)} Log deals matched to Sim ({100*n_matched/len(log_deals):.1f}%)")
    print("=" * 90)


if __name__ == "__main__":
    main()
