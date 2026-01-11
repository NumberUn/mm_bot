#!/usr/bin/env python3
"""
Split historical_1s_BTC_4y.csv into two equal parts without missing any candles.
Memory-efficient version using line counting and file streaming.
"""
import os

def split_historical_data():
    input_file = 'historical_1s_BTC_4y.csv'
    output_file_1 = 'historical_1s_BTC_2021-2023.csv'
    output_file_2 = 'historical_1s_BTC_2023-2026.csv'
    
    print(f"Counting lines in {input_file}...")
    
    # Count total lines (including header)
    with open(input_file, 'r') as f:
        total_lines = sum(1 for _ in f)
    
    # Total data rows (excluding header)
    total_data_rows = total_lines - 1
    midpoint = total_data_rows // 2
    
    print(f"Total lines: {total_lines:,} (header + {total_data_rows:,} data rows)")
    print(f"Midpoint: row {midpoint:,}")
    print(f"Part 1 will have: {midpoint:,} rows")
    print(f"Part 2 will have: {total_data_rows - midpoint:,} rows")
    
    # Read header
    with open(input_file, 'r') as f:
        header = f.readline()
    
    print(f"\nWriting {output_file_1}...")
    
    # Write first part
    with open(input_file, 'r') as infile:
        with open(output_file_1, 'w') as outfile:
            # Write header
            outfile.write(header)
            # Skip header in input
            next(infile)
            
            # Write first half of data rows
            for i, line in enumerate(infile):
                if i >= midpoint:
                    # Save this line and remaining for part 2
                    first_line_part2 = line
                    break
                outfile.write(line)
                if i % 10_000_000 == 0 and i > 0:
                    print(f"  Written {i:,} rows...")
            
            last_line_part1 = line  # This is the line at index midpoint-1
    
    print(f"  Saved {midpoint:,} rows to {output_file_1}")
    
    # Get first timestamp of part 2 for reporting
    first_ts_part2 = first_line_part2.split(',')[0]
    
    print(f"\nWriting {output_file_2}...")
    
    # Write second part - need to re-read from midpoint
    rows_written = 0
    with open(input_file, 'r') as infile:
        with open(output_file_2, 'w') as outfile:
            # Write header
            outfile.write(header)
            # Skip header in input
            next(infile)
            
            # Skip first part
            for i in range(midpoint):
                next(infile)
            
            # Write second half
            for line in infile:
                outfile.write(line)
                rows_written += 1
                if rows_written % 10_000_000 == 0:
                    print(f"  Written {rows_written:,} rows...")
    
    print(f"  Saved {rows_written:,} rows to {output_file_2}")
    
    # Verify counts
    expected_part2 = total_data_rows - midpoint
    assert rows_written == expected_part2, f"Row count mismatch! Expected {expected_part2}, got {rows_written}"
    
    print(f"\n✓ Total rows verified: {midpoint:,} + {rows_written:,} = {midpoint + rows_written:,}")
    print(f"\n✓ Split complete!")
    
    # Show file sizes
    size1 = os.path.getsize(output_file_1) / (1024**3)
    size2 = os.path.getsize(output_file_2) / (1024**3)
    print(f"\nFile sizes:")
    print(f"  {output_file_1}: {size1:.2f} GB")
    print(f"  {output_file_2}: {size2:.2f} GB")

if __name__ == "__main__":
    split_historical_data()
