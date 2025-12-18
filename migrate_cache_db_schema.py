#!/usr/bin/env python3
"""
One-time migration helper for the prediction cache SQLite DB.

Goal:
- Move minimal indicators (atr_long, bb_upper_long, bb_lower_long) into `predictions`
- Add volatility extremes (extreme_high, extreme_low) to `predictions`
- Drop legacy `indicators` / `indicators_all` tables

Usage:
  python migrate_cache_db_schema.py pred_cache_BTC_1s_secx40.db
"""

import sqlite3
import sys
import os


def migrate(db_path: str) -> None:
    if not os.path.exists(db_path):
        raise FileNotFoundError(db_path)

    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")

        # Ensure predictions exists (do not change existing schema here)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS predictions (
                ts INTEGER PRIMARY KEY,
                i INTEGER,
                volatility_score REAL,
                trend_strength REAL,
                timestamp TEXT,
                resistance REAL,
                support REAL,
                bb_upper REAL,
                bb_lower REAL,
                atr_upper REAL,
                atr_lower REAL,
                atr_long REAL,
                bb_upper_long REAL,
                bb_lower_long REAL,
                extreme_high REAL,
                extreme_low REAL
            )
            """
        )

        # Add missing columns if DB is older
        cols = {row[1] for row in conn.execute("PRAGMA table_info(predictions)").fetchall()}
        for col, typ in [
            ("atr_long", "REAL"),
            ("bb_upper_long", "REAL"),
            ("bb_lower_long", "REAL"),
            ("extreme_high", "REAL"),
            ("extreme_low", "REAL"),
        ]:
            if col not in cols:
                try:
                    conn.execute(f"ALTER TABLE predictions ADD COLUMN {col} {typ}")
                except Exception:
                    pass

        # Backfill from legacy indicators table if present
        has_indicators = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='indicators'"
            ).fetchone()
            is not None
        )
        if has_indicators:
            conn.execute(
                """
                UPDATE predictions
                SET atr_long = COALESCE(atr_long, (SELECT atr_long FROM indicators WHERE indicators.ts = predictions.ts)),
                    bb_upper_long = COALESCE(bb_upper_long, (SELECT bb_upper_long FROM indicators WHERE indicators.ts = predictions.ts)),
                    bb_lower_long = COALESCE(bb_lower_long, (SELECT bb_lower_long FROM indicators WHERE indicators.ts = predictions.ts))
                WHERE ts IN (SELECT ts FROM indicators)
                """
            )
            conn.execute("DROP TABLE IF EXISTS indicators")

        # Drop legacy wide table if present
        conn.execute("DROP TABLE IF EXISTS indicators_all")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_predictions_ts ON predictions(ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_predictions_i ON predictions(i)")
        conn.commit()


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python migrate_cache_db_schema.py <db_path>", file=sys.stderr)
        sys.exit(2)
    migrate(sys.argv[1])
    print("Migration complete.")


if __name__ == "__main__":
    main()


