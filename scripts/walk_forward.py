#!/usr/bin/env python3
"""
walk_forward.py — walk-forward validation for FFTStrategy.

Splits the dataset into N temporal windows, runs lite_simulator.py on each
sliced CSV, then reports per-window metrics and an edge-stability verdict.

Usage:
    python scripts/walk_forward.py \
        --template config_fft.ini \
        --coin BTC \
        [--sec-csv 3m_BTC_4y.csv] \
        [--compute-csv 1H_BTC_4y.csv] \
        --windows 4 \
        [--mode contiguous] \
        [--out-dir walk_forward_<ts>/] \
        [--workers 1]
"""
from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Project root + venv python
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _find_python() -> str:
    for candidate in [
        PROJECT_ROOT / "venv" / "bin" / "python",
        PROJECT_ROOT / ".venv" / "bin" / "python",
    ]:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return sys.executable


VENV_PYTHON = _find_python()

# ---------------------------------------------------------------------------
# Log parsing (regex patterns from final_report.py)
# ---------------------------------------------------------------------------

def _last(pattern: str, text: str, flags: int = 0):
    matches = list(re.finditer(pattern, text, flags))
    return matches[-1] if matches else None


def _pf(s: str | None) -> float | None:
    if s is None:
        return None
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def parse_sim_log(log_path: Path) -> dict:
    try:
        text = log_path.read_text(errors="replace")
    except OSError:
        return {"finished": False, "errors": [f"Could not read log: {log_path}"]}

    sb       = _last(r"Starting Balance: \$([\d,.\-]+)", text)
    fb       = _last(r"Final Balance: \$([\d,.\-]+)", text)
    pnl      = _last(r"Total P&L: \$([\d,.\-]+)", text)
    trades   = _last(r"Total Trades: (\d+)", text)
    win_rate = _last(r"Win Rate: ([\d.]+)%", text)
    max_dd   = _last(r"Max Drawdown: ([\d.\-]+)%", text)
    sharpe   = _last(r"Sharpe Ratio: ([\d.\-]+)", text)
    fees     = _last(r"Fees: \$([\d,.\-]+)", text)

    sl  = _last(r"Stop Losses: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)", text)
    tp  = _last(r"Take Profits: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)", text)
    lim = _last(r"Limit Orders: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)", text)
    to  = _last(r"Timeout Closes: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)", text)

    # Compute profit_factor
    gross_profit = 0.0
    gross_loss = 0.0
    for m in (sl, tp, lim, to):
        if m:
            try:
                pnl_val = float(m.group(3).replace(",", ""))
                if pnl_val > 0:
                    gross_profit += pnl_val
                elif pnl_val < 0:
                    gross_loss += pnl_val
            except Exception:
                pass
    if gross_loss < 0:
        profit_factor = gross_profit / abs(gross_loss)
    else:
        profit_factor = float("inf") if gross_profit > 0 else 0.0

    errors = re.findall(
        r"(?m)^(Traceback \(most recent call last\):.*$"
        r"|^[A-Z][a-zA-Z]*Error:.*$"
        r"|^ERROR:.*$"
        r"|^FileNotFoundError:.*$"
        r"|^KeyError:.*$"
        r"|^ValueError:.*$"
        r"|^RuntimeError:.*$)",
        text,
    )

    # Row count from "sec rows: ..." line
    rows_m = _last(r"sec rows:\s+([\d,]+)", text)
    sec_rows = int(rows_m.group(1).replace(",", "")) if rows_m else None

    starting_balance = _pf(sb.group(1) if sb else None) or 100_000.0
    final_balance = _pf(fb.group(1) if fb else None)
    return_pct = None
    if final_balance is not None and starting_balance:
        return_pct = (final_balance - starting_balance) / starting_balance * 100

    return {
        "finished": fb is not None,
        "starting_balance": starting_balance,
        "final_balance": final_balance,
        "total_pnl": _pf(pnl.group(1) if pnl else None),
        "return_pct": return_pct,
        "total_trades": int(trades.group(1)) if trades else None,
        "win_rate_pct": _pf(win_rate.group(1) if win_rate else None),
        "max_drawdown_pct": _pf(max_dd.group(1) if max_dd else None),
        "sharpe_ratio": _pf(sharpe.group(1) if sharpe else None),
        "profit_factor": profit_factor,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "fees": _pf(fees.group(1) if fees else None),
        "sec_rows": sec_rows,
        "errors": errors[:10],
    }


# ---------------------------------------------------------------------------
# Worker (runs in child process when workers > 1)
# ---------------------------------------------------------------------------

def _run_window(i: int, cfg_path: str, log_path: str) -> dict:
    started_at = datetime.now(timezone.utc).isoformat()
    log_file = Path(log_path)
    log_file.parent.mkdir(parents=True, exist_ok=True)

    cmd = [VENV_PYTHON, "scripts/lite_simulator.py", cfg_path]
    try:
        with open(log_file, "w") as fh:
            proc = subprocess.run(cmd, stdout=fh, stderr=fh, cwd=str(PROJECT_ROOT))
        ended_at = datetime.now(timezone.utc).isoformat()
        metrics = parse_sim_log(log_file)
        status = "done" if proc.returncode == 0 else "failed"
        return {
            "i": i,
            "status": status,
            "started_at": started_at,
            "ended_at": ended_at,
            "log": log_path,
            "metrics": {k: v for k, v in metrics.items() if k != "errors"},
            "errors": metrics.get("errors", []),
            "returncode": proc.returncode,
        }
    except Exception as exc:
        return {
            "i": i,
            "status": "failed",
            "started_at": started_at,
            "ended_at": datetime.now(timezone.utc).isoformat(),
            "log": log_path,
            "metrics": {},
            "errors": [str(exc)],
        }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Walk-forward validation for FFTStrategy."
    )
    parser.add_argument("--template", default="config_fft.ini",
                        help="Template config.ini (default: config_fft.ini)")
    parser.add_argument("--coin", required=True,
                        help="Coin symbol, e.g. BTC")
    parser.add_argument("--sec-csv", default=None,
                        help="SEC_CANDLES CSV (default: read from template)")
    parser.add_argument("--compute-csv", default=None,
                        help="COMPUTE_CANDLES CSV (default: read from template)")
    parser.add_argument("--windows", type=int, default=4,
                        help="Number of equal-length contiguous windows (default: 4)")
    parser.add_argument("--mode", choices=["contiguous", "rolling"],
                        default="contiguous",
                        help="Window mode: contiguous (default) or rolling (TODO)")
    parser.add_argument("--out-dir", default=None,
                        help="Output directory (default: walk_forward_<ts>/)")
    parser.add_argument("--workers", type=int, default=1,
                        help="Parallel workers (default: 1)")
    args = parser.parse_args()

    if args.mode == "rolling":
        print("ERROR: rolling mode is not yet implemented (TODO).", file=sys.stderr)
        return 1

    # ---- Resolve template path ----
    template_path = Path(args.template)
    if not template_path.is_absolute():
        template_path = PROJECT_ROOT / template_path
    if not template_path.exists():
        print(f"ERROR: template not found: {template_path}", file=sys.stderr)
        return 1

    cfg_template = configparser.ConfigParser(interpolation=None)
    cfg_template.optionxform = str
    cfg_template.read(str(template_path))
    s = cfg_template["SETTINGS"]

    # ---- Resolve CSV paths ----
    def _resolve_csv(arg_val: str | None, ini_key: str) -> Path:
        val = arg_val or s.get(ini_key, "")
        p = Path(val)
        if p.is_absolute():
            return p
        # Try project root
        candidate = PROJECT_ROOT / p
        if candidate.exists():
            return candidate
        # Try current working dir
        cwd_candidate = Path.cwd() / p
        if cwd_candidate.exists():
            return cwd_candidate
        return candidate  # return even if missing; will fail below with a clear error

    sec_path = _resolve_csv(args.sec_csv, "SEC_CANDLES")
    compute_path = _resolve_csv(args.compute_csv, "COMPUTE_CANDLES")

    for label, p in [("SEC_CANDLES", sec_path), ("COMPUTE_CANDLES", compute_path)]:
        if not p.exists():
            print(f"ERROR: {label} not found: {p}", file=sys.stderr)
            return 1

    # ---- Load CSVs ----
    try:
        import pandas as pd
    except ImportError:
        print("ERROR: pandas is required. Install it in the venv.", file=sys.stderr)
        return 1

    print(f"Loading {sec_path.name} ...", flush=True)
    df_sec = pd.read_csv(sec_path, index_col=0, parse_dates=True).sort_index()
    df_sec = df_sec[~df_sec.index.duplicated(keep="last")]

    print(f"Loading {compute_path.name} ...", flush=True)
    df_compute = pd.read_csv(compute_path, index_col=0, parse_dates=True).sort_index()
    df_compute = df_compute[~df_compute.index.duplicated(keep="last")]

    print(f"sec rows: {len(df_sec):,}   compute rows: {len(df_compute):,}", flush=True)

    # ---- Build windows ----
    total_period = df_sec.index[-1] - df_sec.index[0]
    window_length = total_period / args.windows

    if window_length.days < 60:
        print(f"WARNING: window length is {window_length.days} days < 60 days. "
              f"FFTStrategy may not have enough bars for stable FFT/VMA.")

    windows: list[tuple] = []
    for i in range(args.windows):
        start = df_sec.index[0] + window_length * i
        end = df_sec.index[0] + window_length * (i + 1)
        windows.append((start, end))

    # ---- Output directory ----
    run_ts = int(time.time())
    out_dir_name = args.out_dir or f"walk_forward_{run_ts}"
    out_dir = Path(out_dir_name)
    if not out_dir.is_absolute():
        out_dir = PROJECT_ROOT / out_dir_name
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n=== Walk-Forward Validation: {args.coin}, {args.windows} {args.mode} windows ===")
    print(f"  Template:   {template_path}")
    print(f"  SEC CSV:    {sec_path}")
    print(f"  Compute:    {compute_path}")
    print(f"  Period:     {df_sec.index[0].date()} → {df_sec.index[-1].date()}")
    print(f"  Window len: ~{window_length.days} days")
    print(f"  Out dir:    {out_dir}")
    print(f"  Workers:    {args.workers}")
    print(f"  Python:     {VENV_PYTHON}")
    print()

    # ---- Prepare each window: slice CSV + write config ----
    jobs: list[dict] = []  # {i, start, end, cfg_path, log_path}

    for i, (start, end) in enumerate(windows):
        window_dir = out_dir / f"window_{i:02d}_{start.date()}_{end.date()}"
        window_dir.mkdir(parents=True, exist_ok=True)

        sec_slice = df_sec.loc[(df_sec.index >= start) & (df_sec.index < end)]
        compute_slice = df_compute.loc[(df_compute.index >= start) & (df_compute.index < end)]

        print(f"  W{i}: {start.date()} → {end.date()}  "
              f"sec={len(sec_slice):,}  compute={len(compute_slice):,}")

        if len(sec_slice) == 0:
            print(f"  W{i}: WARNING: empty sec slice, skipping window.")
            continue
        if len(compute_slice) == 0:
            print(f"  W{i}: WARNING: empty compute slice, skipping window.")
            continue

        sec_slice_path = window_dir / sec_path.name
        compute_slice_path = window_dir / compute_path.name
        sec_slice.to_csv(sec_slice_path)
        compute_slice.to_csv(compute_slice_path)

        # Write per-window config with absolute CSV paths
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.optionxform = str
        cfg.read(str(template_path))
        cfg["SETTINGS"]["SEC_CANDLES"] = str(sec_slice_path.resolve())
        cfg["SETTINGS"]["COMPUTE_CANDLES"] = str(compute_slice_path.resolve())
        cfg["SETTINGS"]["COIN"] = args.coin
        cfg_path = window_dir / "config.ini"
        with open(cfg_path, "w") as f:
            cfg.write(f)

        log_path = window_dir / "sim.log"
        jobs.append({
            "i": i,
            "start": str(start.date()),
            "end": str(end.date()),
            "cfg_path": str(cfg_path.resolve()),
            "log_path": str(log_path.resolve()),
        })

    print(f"\nLaunching {len(jobs)} window(s) with {args.workers} worker(s)...\n")

    # ---- Run simulations ----
    window_results: dict[int, dict] = {}

    if args.workers == 1:
        for job in jobs:
            print(f"[W{job['i']}] Running {job['start']} → {job['end']} ...", flush=True)
            result = _run_window(job["i"], job["cfg_path"], job["log_path"])
            window_results[job["i"]] = result
            status = result["status"]
            m = result.get("metrics", {})
            ret = m.get("return_pct")
            ret_str = f"{ret:+.1f}%" if ret is not None else "N/A"
            print(f"[W{job['i']}] {status.upper()}  return={ret_str}  "
                  f"trades={m.get('total_trades')}  pf={m.get('profit_factor', 0):.2f}",
                  flush=True)
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as executor:
            future_map = {
                executor.submit(_run_window, job["i"], job["cfg_path"], job["log_path"]): job
                for job in jobs
            }
            for future in as_completed(future_map):
                job = future_map[future]
                try:
                    result = future.result()
                except Exception as exc:
                    result = {
                        "i": job["i"],
                        "status": "failed",
                        "metrics": {},
                        "errors": [str(exc)],
                    }
                window_results[job["i"]] = result
                m = result.get("metrics", {})
                ret = m.get("return_pct")
                ret_str = f"{ret:+.1f}%" if ret is not None else "N/A"
                print(f"[W{result['i']}] {result['status'].upper()}  return={ret_str}",
                      flush=True)

    # ---- Collect results in window order ----
    windows_data = []
    for job in jobs:
        i = job["i"]
        r = window_results.get(i, {"status": "missing", "metrics": {}})
        windows_data.append({
            "i": i,
            "start": job["start"],
            "end": job["end"],
            "status": r.get("status", "unknown"),
            "log": r.get("log_path", job["log_path"]),
            "metrics": r.get("metrics", {}),
            "errors": r.get("errors", []),
        })

    # ---- Print summary table ----
    print()
    print(f"=== Walk-Forward Validation: {args.coin}, {args.windows} {args.mode} windows ===")
    print()
    hdr = f"{'Win':<5}  {'Period':<25}  {'Bars':>7}  {'Final$':>10}  {'Return%':>9}  {'DD%':>7}  {'WR%':>6}  {'PF':>6}  {'Trades':>7}"
    sep = "-" * len(hdr)
    print(hdr)
    print(sep)

    returns = []
    for wd in windows_data:
        m = wd["metrics"]
        ret = m.get("return_pct")
        if ret is not None:
            returns.append(ret)
        bars = m.get("sec_rows")
        fb = m.get("final_balance")
        dd = m.get("max_drawdown_pct")
        wr = m.get("win_rate_pct")
        pf = m.get("profit_factor")
        tr = m.get("total_trades")
        period = f"{wd['start']} → {wd['end']}"

        ret_str  = f"{ret:+.1f}" if ret  is not None else "N/A"
        bars_str = f"{bars:,}"   if bars is not None else "N/A"
        fb_str   = f"{fb:,.0f}" if fb   is not None else "N/A"
        dd_str   = f"{dd:.1f}"  if dd   is not None else "N/A"
        wr_str   = f"{wr:.1f}"  if wr   is not None else "N/A"
        pf_str   = f"{pf:.2f}"  if pf   is not None else "N/A"
        tr_str   = str(tr)      if tr   is not None else "N/A"

        status_tag = "" if wd["status"] == "done" else f" [{wd['status'].upper()}]"
        print(f"W{wd['i']:<4}  {period:<25}  {bars_str:>7}  {fb_str:>10}  "
              f"{ret_str:>9}  {dd_str:>7}  {wr_str:>6}  {pf_str:>6}  {tr_str:>7}{status_tag}")

    print(sep)

    # Averages / medians
    if returns:
        import statistics
        avg_ret = statistics.mean(returns)
        med_ret = statistics.median(returns)
        print(f"{'Avg':<5}  {'':25}  {'':7}  {'':10}  {avg_ret:>+9.1f}")
        print(f"{'Median':<5}  {'':25}  {'':7}  {'':10}  {med_ret:>+9.1f}")

    # ---- Edge stability ----
    print()
    print("=== Edge Stability Analysis ===")
    edge_verdict = "unknown"
    if len(returns) >= 2:
        mid = len(returns) // 2
        first_half = returns[:mid]
        second_half = returns[mid:]
        fh_avg = sum(first_half) / len(first_half)
        sh_avg = sum(second_half) / len(second_half)
        print(f"First half avg return:  {fh_avg:+.1f}%")
        print(f"Second half avg return: {sh_avg:+.1f}%")
        diff = sh_avg - fh_avg
        if diff > 5:
            edge_verdict = "improving"
            print("Edge improving: ✓ (out-of-sample better than in-sample — non-overfit signal)")
        elif diff < -5:
            edge_verdict = "degrading"
            print("Edge degrading: ✗ (signal of overfitting)")
        else:
            edge_verdict = "stable"
            print(f"Edge stable: ≈ (second half within ±5% of first half: diff={diff:+.1f}%)")
        summary_extra = {
            "first_half_avg_return_pct": round(fh_avg, 2),
            "second_half_avg_return_pct": round(sh_avg, 2),
            "edge_verdict": edge_verdict,
        }
    else:
        print("Not enough completed windows for edge analysis.")
        summary_extra = {"edge_verdict": edge_verdict}

    # ---- Write JSON report ----
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "coin": args.coin,
        "template": str(template_path),
        "mode": args.mode,
        "n_windows": args.windows,
        "sec_csv": str(sec_path),
        "compute_csv": str(compute_path),
        "windows": windows_data,
        "summary": summary_extra,
    }
    json_path = out_dir / "walk_forward_summary.json"
    json_path.write_text(json.dumps(report, indent=2, default=str))
    print()
    print(f"Summary JSON: {json_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
