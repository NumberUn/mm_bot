#!/usr/bin/env python3
import os
import json
import glob
import sqlite3
import pandas as pd


def ensure_db(db_path: str):
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS predictions (
                ts INTEGER PRIMARY KEY, -- epoch ms
                i INTEGER,
                volatility_score REAL,
                trend_strength REAL,
                timestamp TEXT,
                resistance REAL,
                support REAL,
                bb_upper REAL,
                bb_lower REAL,
                atr_upper REAL,
                atr_lower REAL
            )
            """
        )


def merge_json_files_to_db(json_files, db_path: str, tf_label: str, sec_mult: int | None):
    ensure_db(db_path)
    inserted = 0
    with sqlite3.connect(db_path) as conn:
        # Write meta
        meta_rows = [("tf_label", tf_label), ("sec_mult", str(sec_mult) if sec_mult is not None else "None")]
        conn.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", meta_rows)
        # Prepare UPSERT statement
        insert_sql = (
            """
            INSERT OR REPLACE INTO predictions(
                ts, i, volatility_score, trend_strength, timestamp, resistance, support, bb_upper, bb_lower, atr_upper, atr_lower
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        for path in json_files:
            try:
                with open(path, 'r') as f:
                    data = json.load(f)
            except Exception as e:
                print(f"Failed to load {path}: {e}")
                continue
            preds = data.get('predictions', [])
            rows = []
            for item in preds:
                i = int(item.get('i')) if item.get('i') is not None else None
                ts = item.get('timestamp')
                try:
                    ts_ms = int(pd.to_datetime(ts).value // 1_000_000) if ts else None
                except Exception:
                    ts_ms = None
                if ts_ms is None:
                    # If timestamp missing, skip; DB is keyed by ts
                    continue
                pt = item.get('price_targets') or {}
                rows.append((
                    ts_ms,
                    i,
                    float(item.get('volatility_score', 0.0)),
                    float(item.get('trend_strength', 0.0)),
                    ts,
                    item.get('resistance', pt.get('resistance')),
                    item.get('support', pt.get('support')),
                    item.get('bb_upper', pt.get('bb_upper')),
                    item.get('bb_lower', pt.get('bb_lower')),
                    item.get('atr_upper', pt.get('atr_upper')),
                    item.get('atr_lower', pt.get('atr_lower'))
                ))
            if rows:
                conn.executemany(insert_sql, rows)
                conn.commit()
                inserted += len(rows)
                print(f"Inserted/updated {len(rows)} rows from {os.path.basename(path)}")
    print(f"Done. Total inserted/updated rows: {inserted} into {db_path}")


def main():
    # Merge 1s timeframe with sec multiplier 40, typical cache names mentioned by user
    # Example patterns: pred_cache_historical_1s_BTC_3d_1s_secx40.json, etc.
    patterns = [
        "pred_cache_*_1s_secx40.json",
        "pred_cache_historical_*_1s_secx40.json",
    ]
    all_files = []
    for p in patterns:
        all_files.extend(glob.glob(p))
    # Deduplicate while preserving order
    seen = set()
    json_files = []
    for f in all_files:
        if f not in seen and os.path.isfile(f):
            seen.add(f)
            json_files.append(f)
    if not json_files:
        print("No JSON cache files found matching 1s x40 patterns.")
        return
    db_path = "pred_cache_1s_secx40.db"
    merge_json_files_to_db(json_files, db_path, tf_label="1s", sec_mult=40)


if __name__ == "__main__":
    main()


