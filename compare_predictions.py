"""
Compare live bot predictions (from bot_log.txt) with offline cache (pred_cache DB).
Finds the first point of divergence and reports per-field diffs.

Usage:
    python compare_predictions.py bot_log.txt pred_cache_BTC_3-15-60-1440.db [--after YYYY-MM-DD HH:MM]
"""
import re
import sys
import sqlite3
import pandas as pd
from collections import OrderedDict

FIELD_MAP = OrderedDict([
    ("Current price",           "current_price"),
    ("Volatility score long",   "volatility_score_long"),
    ("Volatility score short",  "volatility_score_short"),
    ("Volatility score medium", "volatility_score_medium"),
    ("Volatility score global", "volatility_score_global"),
    ("Trend strength long",     "trend_strength_long"),
    ("Trend strength short",    "trend_strength_short"),
    ("Trend strength medium",   "trend_strength_medium"),
    ("Trend strength global",   "trend_strength_global"),
    ("Resistance long",         "resistance_long"),
    ("Resistance short",        "resistance_short"),
    ("Resistance medium",       "resistance_medium"),
    ("Resistance global",       "resistance_global"),
    ("Support long",            "support_long"),
    ("Support short",           "support_short"),
    ("Support medium",          "support_medium"),
    ("Support global",          "support_global"),
    ("BB upper long",           "bb_upper_long"),
    ("BB upper short",          "bb_upper_short"),
    ("BB upper medium",         "bb_upper_medium"),
    ("BB upper global",         "bb_upper_global"),
    ("BB lower long",           "bb_lower_long"),
    ("BB lower short",          "bb_lower_short"),
    ("BB lower medium",         "bb_lower_medium"),
    ("BB lower global",         "bb_lower_global"),
    ("ATR long",                "atr_long"),
    ("ATR short",               "atr_short"),
    ("ATR medium",              "atr_medium"),
    ("ATR global",              "atr_global"),
])


def parse_log_predictions(log_path: str, after_ts: pd.Timestamp = None) -> dict:
    """Parse bot_log.txt, return {pred_timestamp_str: {field: value}} (first occurrence per ts)."""
    predictions = OrderedDict()
    current_ts = None
    current_pred = {}

    with open(log_path, "r") as f:
        for line in f:
            line = line.rstrip("\n")
            m = re.match(r"^Prediction:\s+(.+)$", line)
            if m:
                if current_ts and current_ts not in predictions:
                    predictions[current_ts] = current_pred
                current_ts = m.group(1).strip()
                current_pred = {}
                continue

            if current_ts is None:
                continue

            for log_label, db_field in FIELD_MAP.items():
                if line.startswith(log_label + ":"):
                    try:
                        current_pred[db_field] = float(line.split(":", 1)[1].strip())
                    except ValueError:
                        pass
                    break

        if current_ts and current_ts not in predictions:
            predictions[current_ts] = current_pred

    if after_ts:
        filtered = OrderedDict()
        for ts_str, pred in predictions.items():
            ts = pd.Timestamp(ts_str)
            if ts >= after_ts:
                filtered[ts_str] = pred
        return filtered

    return predictions


def load_cache_predictions(db_path: str, ts_ms_list: list) -> dict:
    """Load predictions from pred_cache DB by timestamp (ms). Returns {ts_ms: {field: value}}."""
    if not ts_ms_list:
        return {}
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    placeholders = ",".join("?" * len(ts_ms_list))
    rows = conn.execute(
        f"SELECT * FROM predictions WHERE ts IN ({placeholders})",
        ts_ms_list
    ).fetchall()
    conn.close()

    result = {}
    for row in rows:
        d = dict(row)
        ts = d.pop("ts")
        d.pop("i", None)
        for k in list(d.keys()):
            if d[k] is None:
                d.pop(k)
            elif k == "timestamp":
                pass
            else:
                d[k] = float(d[k])
        result[ts] = d
    return result


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)

    log_path = sys.argv[1]
    db_path = sys.argv[2]

    after_ts = None
    if "--after" in sys.argv:
        idx = sys.argv.index("--after")
        after_str = " ".join(sys.argv[idx + 1: idx + 3])
        after_ts = pd.Timestamp(after_str)
        print(f"Filtering predictions after {after_ts}")

    print(f"Parsing predictions from {log_path}...")
    log_preds = parse_log_predictions(log_path, after_ts)
    print(f"Found {len(log_preds)} unique prediction timestamps in log")

    ts_to_ms = {}
    for ts_str in log_preds:
        ts = pd.Timestamp(ts_str)
        ts_ms = int(ts.value // 1_000_000)
        ts_to_ms[ts_str] = ts_ms

    ms_list = list(ts_to_ms.values())
    print(f"Loading matching predictions from {db_path}...")
    cache_preds = load_cache_predictions(db_path, ms_list)
    print(f"Found {len(cache_preds)} matching predictions in cache")

    if not cache_preds:
        print("\nNo matching timestamps found in cache!")
        print(f"Log timestamps range: {list(log_preds.keys())[0]} to {list(log_preds.keys())[-1]}")
        sample_ms = ms_list[:3]
        conn = sqlite3.connect(db_path)
        row = conn.execute("SELECT MIN(ts), MAX(ts), COUNT(*) FROM predictions").fetchone()
        conn.close()
        if row[0]:
            print(f"Cache range: {pd.Timestamp(row[0], unit='ms')} to {pd.Timestamp(row[1], unit='ms')} ({row[2]} entries)")
            print(f"Sample log ms: {sample_ms}")
        return

    compare_fields = [f for f in FIELD_MAP.values() if f != "current_price"]
    matched = 0
    diverged = 0
    first_divergence = None
    max_diffs = {}

    for ts_str, log_pred in log_preds.items():
        ts_ms = ts_to_ms[ts_str]
        if ts_ms not in cache_preds:
            continue
        matched += 1
        cache_pred = cache_preds[ts_ms]
        has_diff = False

        for field in compare_fields:
            log_val = log_pred.get(field)
            cache_val = cache_pred.get(field)
            if log_val is None or cache_val is None:
                continue
            if cache_val == 0 and log_val == 0:
                continue

            abs_diff = abs(log_val - cache_val)
            denom = max(abs(cache_val), abs(log_val), 1e-10)
            rel_diff = abs_diff / denom

            if rel_diff > 0.001:
                has_diff = True
                if field not in max_diffs or rel_diff > max_diffs[field][0]:
                    max_diffs[field] = (rel_diff, ts_str, log_val, cache_val)

        if has_diff:
            diverged += 1
            if first_divergence is None:
                first_divergence = (ts_str, log_pred, cache_pred)

    print(f"\n{'='*80}")
    print(f"COMPARISON RESULTS")
    print(f"{'='*80}")
    print(f"Matched predictions: {matched}")
    print(f"Diverged (>0.1% in any field): {diverged}")
    print(f"Match rate: {(matched - diverged) / max(matched, 1):.1%}")

    if first_divergence:
        ts_str, log_p, cache_p = first_divergence
        print(f"\n--- First divergence at {ts_str} ---")
        for field in compare_fields:
            lv = log_p.get(field)
            cv = cache_p.get(field)
            if lv is None or cv is None:
                continue
            denom = max(abs(cv), abs(lv), 1e-10)
            rel = abs(lv - cv) / denom
            marker = " <<<" if rel > 0.001 else ""
            print(f"  {field:30s}  live={lv:>14.6f}  cache={cv:>14.6f}  diff={rel:>8.4%}{marker}")

    if max_diffs:
        print(f"\n--- Max divergence per field ---")
        sorted_diffs = sorted(max_diffs.items(), key=lambda x: -x[1][0])
        for field, (rel, ts_str, lv, cv) in sorted_diffs:
            print(f"  {field:30s}  {rel:>8.4%}  at {ts_str}  (live={lv:.6f} cache={cv:.6f})")

    if matched > 0 and diverged == 0:
        print("\nAll predictions match within 0.1% tolerance!")


if __name__ == "__main__":
    main()
