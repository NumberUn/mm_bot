#!/usr/bin/env python3
"""
Script to filter CSV file and save all rows before a specified timestamp.
Processes large files efficiently in chunks to avoid memory issues.
"""

import pandas as pd
import sys
from pathlib import Path
from datetime import datetime


def cut_csv_by_date(input_file: str, output_file: str, cutoff_timestamp: str):
    """
    Filter CSV file to keep all rows with timestamp before cutoff_timestamp.
    
    Args:
        input_file: Path to input CSV file
        output_file: Path to output CSV file
        cutoff_timestamp: Timestamp string in format 'YYYY-MM-DD HH:MM:SS'
    """
    input_path = Path(input_file)
    output_path = Path(output_file)
    
    if not input_path.exists():
        print(f"Error: Input file not found: {input_file}")
        sys.exit(1)
    
    # Parse cutoff timestamp
    try:
        cutoff_dt = pd.to_datetime(cutoff_timestamp)
    except Exception as e:
        print(f"Error: Invalid timestamp format '{cutoff_timestamp}'. Use 'YYYY-MM-DD HH:MM:SS'")
        sys.exit(1)
    
    print(f"Input file: {input_file}")
    print(f"Output file: {output_file}")
    print(f"Cutoff timestamp: {cutoff_timestamp} ({cutoff_dt})")
    print(f"Filtering rows with timestamp < {cutoff_timestamp}")
    print("-" * 80)
    
    # Process file in chunks to handle large files
    chunk_size = 100000  # Process 100k rows at a time
    total_rows_read = 0
    total_rows_written = 0
    chunks_processed = 0
    header_written = False
    
    try:
        # Read and process in chunks
        for chunk in pd.read_csv(input_path, chunksize=chunk_size):
            chunks_processed += 1
            total_rows_read += len(chunk)
            
            # Convert timestamp column to datetime
            chunk['timestamp'] = pd.to_datetime(chunk['timestamp'])
            
            # Filter rows before cutoff timestamp
            filtered_chunk = chunk[chunk['timestamp'] < cutoff_dt]
            
            if len(filtered_chunk) > 0:
                # Write to output file (append mode after first write)
                if not header_written:
                    filtered_chunk.to_csv(output_path, index=False, mode='w')
                    header_written = True
                else:
                    filtered_chunk.to_csv(output_path, index=False, mode='a', header=False)
                
                total_rows_written += len(filtered_chunk)
            
            # Progress update
            if chunks_processed % 10 == 0:
                print(f"Processed {chunks_processed} chunks ({total_rows_read:,} rows read, {total_rows_written:,} rows written)...")
        
        print("-" * 80)
        print(f"Processing complete!")
        print(f"Total chunks processed: {chunks_processed}")
        print(f"Total rows read: {total_rows_read:,}")
        print(f"Total rows written: {total_rows_written:,}")
        print(f"Output file: {output_path}")
        
        # Check output file size
        if output_path.exists():
            output_size_mb = output_path.stat().st_size / (1024 * 1024)
            print(f"Output file size: {output_size_mb:.2f} MB")
        
    except Exception as e:
        print(f"Error processing file: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


def main():
    if len(sys.argv) != 4:
        print("Usage: python cut_csv_by_date.py <input_file> <output_file> <cutoff_timestamp>")
        print("Example: python cut_csv_by_date.py historical_1s_BTC_366d.csv precomputed_candles.csv '2025-04-22 22:03:52'")
        sys.exit(1)
    
    input_file = sys.argv[1]
    output_file = sys.argv[2]
    cutoff_timestamp = sys.argv[3]
    
    cut_csv_by_date(input_file, output_file, cutoff_timestamp)


if __name__ == '__main__':
    main()

