from pathlib import Path
import csv

def split_csv(input_path: str, num_parts: int, use_subdir: bool = False):
    in_path = Path(input_path)
    stem, suffix = in_path.stem, in_path.suffix or ".csv"

    # Count data rows (exclude header)
    with in_path.open("r", newline="") as f:
        total_lines = sum(1 for _ in f)
    if total_lines <= 1:
        print("No data rows to split.")
        return
    total_rows = total_lines - 1

    base = total_rows // num_parts
    remainder = total_rows % num_parts
    part_sizes = [base + (1 if i < remainder else 0) for i in range(num_parts)]

    # Prepare output directory if using subdir naming like original/1-of-N.csv
    out_dir = in_path.parent / stem if use_subdir else in_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    with in_path.open("r", newline="") as fin:
        reader = csv.reader(fin)
        header = next(reader)

        part_idx = 0
        rows_left_in_part = part_sizes[part_idx]
        if rows_left_in_part == 0:
            # Handle edge case: more parts than rows
            for i in range(num_parts):
                out_name = (out_dir / f"{i+1}-of-{num_parts}{suffix}") if use_subdir \
                           else (out_dir / f"{stem}_{i+1}-of-{num_parts}{suffix}")
                with out_name.open("w", newline="") as fout:
                    csv.writer(fout).writerow(header)
            return

        out_name = (out_dir / f"{part_idx+1}-of-{num_parts}{suffix}") if use_subdir \
                   else (out_dir / f"{stem}_{part_idx+1}-of-{num_parts}{suffix}")
        fout = out_name.open("w", newline="")
        writer = csv.writer(fout)
        writer.writerow(header)

        for row in reader:
            writer.writerow(row)
            rows_left_in_part -= 1
            if rows_left_in_part == 0:
                fout.close()
                part_idx += 1
                if part_idx >= num_parts:
                    break
                rows_left_in_part = part_sizes[part_idx]
                out_name = (out_dir / f"{part_idx+1}-of-{num_parts}{suffix}") if use_subdir \
                           else (out_dir / f"{stem}_{part_idx+1}-of-{num_parts}{suffix}")
                fout = out_name.open("w", newline="")
                writer = csv.writer(fout)
                writer.writerow(header)

        if not fout.closed:
            fout.close()

if __name__ == "__main__":
    # Example:
    split_csv("historical_1s_BTC_133d.csv", num_parts=30, use_subdir=False)
