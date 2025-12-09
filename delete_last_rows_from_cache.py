#!/usr/bin/env python3
"""
Delete the last N rows from all data tables in the prediction cache database.
This script deletes the most recent rows (by timestamp) from predictions, indicators, and indicators_all tables.
"""

import sqlite3
import sys
import os
from typing import List


def delete_last_rows_from_cache(db_path: str, num_rows: int = 86400):
    """
    Delete the last N rows (by timestamp) from all data tables in the cache database.
    
    Args:
        db_path: Path to the SQLite database file
        num_rows: Number of rows to delete from each table (default: 86400)
    
    Returns:
        Dictionary with deletion results for each table
    """
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"Database file not found: {db_path}")
    
    # Tables to process (excluding meta table)
    # Note: All three tables (predictions, indicators, indicators_all) will have their last N rows deleted
    tables = ['predictions', 'indicators', 'indicators_all']
    
    results = {}
    
    with sqlite3.connect(db_path) as conn:
        # Enable WAL mode for better concurrency
        conn.execute("PRAGMA journal_mode=WAL;")
        
        for table in tables:
            try:
                # Check if table exists
                cur = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (table,)
                )
                if not cur.fetchone():
                    print(f"Table '{table}' does not exist, skipping...")
                    results[table] = {'deleted': 0, 'error': 'Table does not exist'}
                    continue
                
                # Get current row count
                cur = conn.execute(f"SELECT COUNT(*) FROM {table}")
                total_before = cur.fetchone()[0]
                
                if total_before == 0:
                    print(f"Table '{table}' is empty, skipping...")
                    results[table] = {'deleted': 0, 'total_before': 0}
                    continue
                
                # Get the timestamps of the last N rows (ordered by ts DESC)
                cur = conn.execute(
                    f"SELECT ts FROM {table} ORDER BY ts DESC LIMIT ?",
                    (num_rows,)
                )
                timestamps_to_delete = [row[0] for row in cur.fetchall()]
                
                if not timestamps_to_delete:
                    print(f"No rows to delete from '{table}'")
                    results[table] = {'deleted': 0, 'total_before': total_before}
                    continue
                
                # Delete rows with those timestamps
                placeholders = ','.join(['?'] * len(timestamps_to_delete))
                delete_query = f"DELETE FROM {table} WHERE ts IN ({placeholders})"
                
                cur = conn.execute(delete_query, timestamps_to_delete)
                deleted_count = cur.rowcount
                conn.commit()
                
                # Get row count after deletion
                cur = conn.execute(f"SELECT COUNT(*) FROM {table}")
                total_after = cur.fetchone()[0]
                
                print(f"Table '{table}': Deleted {deleted_count} rows (before: {total_before}, after: {total_after})")
                results[table] = {
                    'deleted': deleted_count,
                    'total_before': total_before,
                    'total_after': total_after
                }
                
            except Exception as e:
                error_msg = f"Error processing table '{table}': {str(e)}"
                print(error_msg)
                results[table] = {'deleted': 0, 'error': str(e)}
        
        # Vacuum to reclaim space
        # print("\nRunning VACUUM to reclaim disk space...")
        # conn.execute("VACUUM")
        # print("VACUUM completed.")
    
    return results


def main():
    """Main function to run the script from command line"""
    if len(sys.argv) < 2:
        print("Usage: python delete_last_rows_from_cache.py <db_path> [num_rows]")
        print("Example: python delete_last_rows_from_cache.py pred_cache_BTC_1s_secx40.db 86400")
        sys.exit(1)
    
    db_path = sys.argv[1]
    num_rows = int(sys.argv[2]) if len(sys.argv) > 2 else 86400
    
    print(f"Deleting last {num_rows} rows from all tables in: {db_path}")
    print("=" * 60)
    
    try:
        results = delete_last_rows_from_cache(db_path, num_rows)
        
        print("\n" + "=" * 60)
        print("Summary:")
        print("=" * 60)
        for table, result in results.items():
            if 'error' in result:
                print(f"{table}: ERROR - {result['error']}")
            else:
                print(f"{table}: Deleted {result['deleted']} rows "
                      f"(before: {result['total_before']}, after: {result['total_after']})")
        
    except Exception as e:
        print(f"Fatal error: {str(e)}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

