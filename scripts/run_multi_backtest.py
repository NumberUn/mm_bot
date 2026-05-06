#!/usr/bin/env python3
"""
run_multi_backtest.py — batch orchestrator for FFTStrategy simulations.

Launches trade_simulator.py for multiple coins in parallel via
subprocess + ProcessPoolExecutor. Each coin gets its own temp config
and log file. Results are aggregated into summary.json.

WARNING: At 100 coins each simulation may send a Telegram message.
That's 100 Telegram alerts per batch run. This script does NOT suppress
Telegram output — disable the Telegram token in the template config if
running large batches silently.

Recommended: --workers 4 max on a standard machine (~2-4 GB RAM per sim
during cache rebuild, plus ~50-200 MB disk per pred_cache_*.db file).
"""
from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Resolve project root and venv python (mirrors start_sim.sh logic)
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
# Log parser (same regexes as final_report.py)
# ---------------------------------------------------------------------------

def _last_match(pattern: str, text: str, flags: int = 0):
    matches = list(re.finditer(pattern, text, flags))
    return matches[-1] if matches else None


def _parse_float(s: str | None) -> float | None:
    if s is None:
        return None
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def parse_sim_log(log_path: Path) -> dict:
    """Extract key metrics from a trade_simulator log."""
    try:
        text = log_path.read_text(errors="replace")
    except OSError:
        return {"errors": [f"Could not read log: {log_path}"]}

    sb       = _last_match(r"Starting Balance: \$([\d,.\-]+)", text)
    fb       = _last_match(r"Final Balance: \$([\d,.\-]+)", text)
    pnl      = _last_match(r"Total P&L: \$([\d,.\-]+)", text)
    trades   = _last_match(r"Total Trades: (\d+)", text)
    win_rate = _last_match(r"Win Rate: ([\d.]+)%", text)
    max_dd   = _last_match(r"Max Drawdown: ([\d.\-]+)%", text)
    fees     = _last_match(r"Fees: \$([\d,.\-]+)", text)

    # Fallback balance from live trade lines if sim didn't finish
    last_bal_m = _last_match(r"Bal ([0-9]+\.[0-9]+)", text)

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

    final_bal_str = fb.group(1) if fb else (
        f"{float(last_bal_m.group(1)):.2f}" if last_bal_m else None
    )

    return {
        "starting_balance": _parse_float(sb.group(1) if sb else None),
        "final_balance":    _parse_float(final_bal_str),
        "total_pnl":        _parse_float(pnl.group(1) if pnl else None),
        "max_drawdown_pct": _parse_float(max_dd.group(1) if max_dd else None),
        "win_rate_pct":     _parse_float(win_rate.group(1) if win_rate else None),
        "total_trades":     int(trades.group(1)) if trades else None,
        "fees":             _parse_float(fees.group(1) if fees else None),
        "finished":         fb is not None,
        "errors":           errors[:10],
    }


# ---------------------------------------------------------------------------
# Worker function (runs in a child process via ProcessPoolExecutor)
# ---------------------------------------------------------------------------

def _run_coin(coin: str, cfg_path: str, log_path: str, run_ts: int,
              lite_mode: bool = False) -> dict:
    """Run one simulation. Returns a result dict.

    When ``lite_mode`` is True, invokes ``scripts/lite_simulator.py`` instead of
    ``trade_simulator.py`` — skips the per-coin prediction-cache build (only valid
    for strategies that compute their own indicators, e.g. FFTStrategy).
    """
    started_at = datetime.now(timezone.utc).isoformat()
    log_file = Path(log_path)
    log_file.parent.mkdir(parents=True, exist_ok=True)

    sim_cmd = [VENV_PYTHON, "scripts/lite_simulator.py", cfg_path] if lite_mode \
              else [VENV_PYTHON, "trade_simulator.py", cfg_path]

    try:
        with open(log_file, "w") as fh:
            proc = subprocess.run(
                sim_cmd,
                stdout=fh,
                stderr=fh,
                cwd=str(PROJECT_ROOT),
            )
        ended_at = datetime.now(timezone.utc).isoformat()
        metrics = parse_sim_log(log_file)
        status = "done" if proc.returncode == 0 else "failed"
        result = {
            "coin": coin,
            "status": status,
            "started_at": started_at,
            "ended_at": ended_at,
            "log": log_path,
            "config": cfg_path,
            "metrics": {k: v for k, v in metrics.items() if k != "errors"},
        }
        if metrics.get("errors"):
            result["errors"] = metrics["errors"]
        if status == "failed" and proc.returncode != 0:
            result["error"] = f"exit code {proc.returncode}"
        return result
    except Exception as exc:
        return {
            "coin": coin,
            "status": "failed",
            "started_at": started_at,
            "ended_at": datetime.now(timezone.utc).isoformat(),
            "log": log_path,
            "config": cfg_path,
            "error": str(exc),
        }


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def load_template(template_path: Path) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    cfg.optionxform = str  # preserve key case
    cfg.read(str(template_path))
    return cfg


def write_coin_config(
    template: configparser.ConfigParser,
    coin: str,
    sec_csv: str,
    compute_csv: str,
    out_path: Path,
) -> None:
    """Write a per-coin config derived from the template."""
    cfg = configparser.ConfigParser()
    cfg.optionxform = str
    # Copy all sections
    for section in template.sections():
        cfg.add_section(section)
        for key, val in template.items(section):
            cfg.set(section, key, val)

    s = "SETTINGS"
    cfg.set(s, "COIN", coin)
    cfg.set(s, "SEC_CANDLES", sec_csv)
    cfg.set(s, "COMPUTE_CANDLES", compute_csv)
    # Suffix ENV to avoid Telegram log collisions across coins
    existing_env = cfg.get(s, "ENV", fallback="SIM")
    if not existing_env.endswith(f"_{coin}"):
        cfg.set(s, "ENV", f"{existing_env}_{coin}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as fh:
        cfg.write(fh)


# ---------------------------------------------------------------------------
# Coin list resolution
# ---------------------------------------------------------------------------

def resolve_coins(args) -> list[str]:
    if args.coins:
        return [c.strip().upper() for c in args.coins.split(",") if c.strip()]
    json_path = Path(args.coins_json)
    if not json_path.exists():
        sys.exit(f"ERROR: coins-json not found: {json_path}")
    data = json.loads(json_path.read_text())
    # Expected: {"eligible": [{"coin": "BTC", ...}, ...]}
    if "eligible" in data:
        return [entry["coin"].upper() for entry in data["eligible"]]
    # Fallback: flat list of strings
    if isinstance(data, list):
        return [str(c).upper() for c in data]
    sys.exit(f"ERROR: unrecognised structure in {json_path}")


def load_coin_csv_map(args) -> dict[str, str]:
    """Return {COIN: project-relative csv path} from eligible_coins.json.

    Used as a fallback when template-based paths don't exist (e.g. files are
    under historical_1H/ but --sec-template omits that prefix).
    """
    if not getattr(args, "coins_json", None):
        return {}
    json_path = Path(args.coins_json)
    if not json_path.exists():
        return {}
    try:
        data = json.loads(json_path.read_text())
    except Exception:
        return {}
    if "eligible" not in data:
        return {}
    result: dict[str, str] = {}
    for entry in data["eligible"]:
        coin = entry.get("coin", "").upper()
        csv_path = entry.get("csv", "")
        if not coin or not csv_path:
            continue
        p = Path(csv_path)
        if p.is_absolute():
            try:
                csv_path = str(p.relative_to(PROJECT_ROOT))
            except ValueError:
                csv_path = str(p)
        result[coin] = csv_path
    return result


# ---------------------------------------------------------------------------
# Summary I/O
# ---------------------------------------------------------------------------

def load_summary(summary_path: Path) -> dict | None:
    if summary_path.exists():
        try:
            return json.loads(summary_path.read_text())
        except json.JSONDecodeError:
            return None
    return None


def save_summary(summary: dict, summary_path: Path) -> None:
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = summary_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(summary, indent=2))
    tmp.replace(summary_path)


# ---------------------------------------------------------------------------
# Signal handler for clean Ctrl+C
# ---------------------------------------------------------------------------

_active_futures: list = []
_summary_path_global: Path | None = None
_summary_global: dict | None = None


def _sigint_handler(signum, frame):
    print("\n[run_multi_backtest] Ctrl+C received — writing partial summary and exiting.")
    if _summary_global is not None and _summary_path_global is not None:
        _summary_global["completed_at"] = datetime.now(timezone.utc).isoformat()
        _summary_global["interrupted"] = True
        save_summary(_summary_global, _summary_path_global)
        print(f"[run_multi_backtest] Partial summary saved: {_summary_path_global}")
    # Cancel pending futures (running ones will finish their subprocess naturally
    # since ProcessPoolExecutor workers are separate processes; we just stop submitting)
    for f in _active_futures:
        f.cancel()
    sys.exit(1)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Batch FFT backtest runner for multiple coins."
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--coins-json", metavar="PATH",
                     help="JSON file with eligible coins list.")
    src.add_argument("--coins", metavar="BTC,ETH,...",
                     help="Comma-separated coin list.")

    parser.add_argument("--template", default="config_fft.ini",
                        help="Template config file (default: config_fft.ini)")
    parser.add_argument("--sec-template", required=True, metavar="TMPL",
                        help="SEC_CANDLES filename template, e.g. '3m_{COIN}_4y.csv'")
    parser.add_argument("--compute-template", required=True, metavar="TMPL",
                        help="COMPUTE_CANDLES filename template, e.g. '1H_{COIN}_4y.csv'")
    parser.add_argument("--workers", type=int, default=4,
                        help="Parallel workers (default: 4). Each sim ~2-4 GB RAM.")
    parser.add_argument("--out-dir", metavar="DIR",
                        help="Output directory (default: multi_run_<timestamp>)")
    parser.add_argument("--start-balance", type=float, default=None,
                        help="Override BASE_BALANCE in each coin config.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print plan without launching simulations.")
    parser.add_argument("--force", action="store_true",
                        help="Re-run coins already marked done/failed in summary.json.")
    parser.add_argument("--lite", action="store_true",
                        help="Use scripts/lite_simulator.py instead of trade_simulator.py — "
                             "skips per-coin prediction-cache build. Only valid for strategies "
                             "that compute their own indicators (FFTStrategy).")

    args = parser.parse_args()

    # Resolve template path
    template_path = Path(args.template)
    if not template_path.is_absolute():
        template_path = PROJECT_ROOT / template_path
    if not template_path.exists():
        sys.exit(f"ERROR: template config not found: {template_path}")

    template_cfg = load_template(template_path)

    # Coins
    coins = resolve_coins(args)
    if not coins:
        sys.exit("ERROR: no coins resolved.")
    coin_csv_map = load_coin_csv_map(args)

    # Output directory
    run_ts = int(time.time())
    out_dir_name = args.out_dir or f"multi_run_{run_ts}"
    out_dir = Path(out_dir_name)
    if not out_dir.is_absolute():
        out_dir = PROJECT_ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    summary_path = out_dir / "summary.json"

    # Resume: load existing summary
    existing_summary = load_summary(summary_path)
    done_coins: set[str] = set()
    existing_results: list[dict] = []
    if existing_summary and not args.force:
        existing_results = existing_summary.get("results", [])
        done_coins = {
            r["coin"] for r in existing_results
            if r.get("status") in ("done", "failed", "skipped")
        }
        if done_coins:
            print(f"[resume] Skipping {len(done_coins)} already-completed coin(s): "
                  f"{', '.join(sorted(done_coins))}")

    # Pre-flight: check CSV existence for each coin
    to_run: list[dict] = []
    pre_flight_failures: list[dict] = []

    for coin in coins:
        if coin in done_coins:
            continue  # skip resumed

        sec_csv = args.sec_template.replace("{COIN}", coin)
        compute_csv = args.compute_template.replace("{COIN}", coin)

        sec_path = PROJECT_ROOT / sec_csv
        compute_path = PROJECT_ROOT / compute_csv

        # Fall back to eligible_coins.json csv path when template-based path
        # doesn't exist (e.g. files are under historical_1H/ but template omits it).
        if not sec_path.exists() and coin in coin_csv_map:
            json_csv = coin_csv_map[coin]
            json_csv_path = Path(json_csv) if Path(json_csv).is_absolute() else PROJECT_ROOT / json_csv
            if json_csv_path.exists():
                rel = str(json_csv_path.relative_to(PROJECT_ROOT)) \
                    if json_csv_path.is_relative_to(PROJECT_ROOT) else json_csv
                sec_csv = rel
                compute_csv = rel
                sec_path = json_csv_path
                compute_path = json_csv_path

        missing = []
        if not sec_path.exists():
            missing.append(f"sec CSV: {sec_csv}")
        if not compute_path.exists():
            missing.append(f"compute CSV: {compute_csv}")

        if missing:
            reason = "missing " + ", ".join(missing)
            pre_flight_failures.append({
                "coin": coin,
                "status": "skipped",
                "reason": reason,
            })
        else:
            to_run.append({
                "coin": coin,
                "sec_csv": sec_csv,
                "compute_csv": compute_csv,
            })

    # Print plan
    print(f"\n{'='*60}")
    print(f"  run_multi_backtest  --  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'='*60}")
    print(f"  Template:      {template_path}")
    print(f"  Out dir:       {out_dir}")
    print(f"  Workers:       {args.workers}")
    print(f"  Python:        {VENV_PYTHON}")
    print(f"  Coins total:   {len(coins)}")
    print(f"  Already done:  {len(done_coins)}")
    print(f"  Pre-flight OK: {len(to_run)}")
    print(f"  Pre-flight KO: {len(pre_flight_failures)}")

    if pre_flight_failures:
        print(f"\n  [pre_flight_skipped]")
        for pf in pre_flight_failures:
            print(f"    {pf['coin']:12s}  {pf['reason']}")

    if to_run:
        print(f"\n  [will run]")
        for item in to_run:
            cfg_rel = f"{out_dir_name}/configs/config_fft_{item['coin']}.ini"
            log_rel = f"logs/multi/{item['coin']}_{run_ts}.log"
            print(f"    {item['coin']:12s}  sec={item['sec_csv']}  "
                  f"compute={item['compute_csv']}")
            print(f"    {'':12s}  cfg={cfg_rel}")
            print(f"    {'':12s}  log={log_rel}")
    print()

    if args.dry_run:
        print("[dry-run] No simulations launched.")
        return 0

    if not to_run:
        print("Nothing to run.")
        return 0

    # Warn about Telegram spam
    print(f"NOTE: {len(to_run)} simulation(s) will send Telegram messages on completion.")
    print("      Set an invalid token or empty [TELEGRAM] section in template to suppress.\n")

    # Build summary skeleton
    summary: dict = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "completed_at": None,
        "template": str(template_path),
        "workers": args.workers,
        "coins_total": len(coins),
        "results": existing_results + pre_flight_failures,
    }
    save_summary(summary, summary_path)

    # Register signal handler
    global _summary_path_global, _summary_global
    _summary_path_global = summary_path
    _summary_global = summary
    signal.signal(signal.SIGINT, _sigint_handler)
    signal.signal(signal.SIGTERM, _sigint_handler)

    # Write per-coin configs and build job list
    jobs: list[tuple[str, str, str]] = []  # (coin, cfg_abs_path, log_path)
    for item in to_run:
        coin = item["coin"]
        cfg_path = out_dir / "configs" / f"config_fft_{coin}.ini"

        # Apply start-balance override if requested
        if args.start_balance is not None:
            template_cfg.set("SETTINGS", "BASE_BALANCE", str(args.start_balance))

        write_coin_config(
            template_cfg,
            coin=coin,
            sec_csv=item["sec_csv"],
            compute_csv=item["compute_csv"],
            out_path=cfg_path,
        )

        log_rel = f"logs/multi/{coin}_{run_ts}.log"
        log_abs = PROJECT_ROOT / log_rel
        jobs.append((coin, str(cfg_path.resolve()), log_rel))

    # Run in parallel (or sequentially if workers=1)
    def submit_job(executor, coin, cfg, log):
        return executor.submit(_run_coin, coin, cfg, log, run_ts, args.lite)

    completed_count = 0
    total = len(jobs)

    with ProcessPoolExecutor(max_workers=args.workers, max_tasks_per_child=1) as executor:
        future_to_coin = {}
        for coin, cfg, log in jobs:
            f = executor.submit(_run_coin, coin, cfg, log, run_ts, args.lite)
            future_to_coin[f] = coin
            _active_futures.append(f)

        for future in as_completed(future_to_coin):
            coin = future_to_coin[future]
            completed_count += 1
            try:
                result = future.result()
            except Exception as exc:
                result = {
                    "coin": coin,
                    "status": "failed",
                    "error": str(exc),
                }

            summary["results"].append(result)
            save_summary(summary, summary_path)

            status = result.get("status", "?")
            metrics = result.get("metrics", {})
            pnl = metrics.get("total_pnl")
            bal = metrics.get("final_balance")
            pnl_str = f"  pnl=${pnl:,.0f}" if pnl is not None else ""
            bal_str = f"  bal=${bal:,.0f}" if bal is not None else ""
            err_str = f"  ERROR: {result.get('error', '')}" if status == "failed" else ""
            print(
                f"[{completed_count:3d}/{total}] {coin:12s}  {status.upper():6s}"
                f"{pnl_str}{bal_str}{err_str}"
            )

    summary["completed_at"] = datetime.now(timezone.utc).isoformat()
    save_summary(summary, summary_path)

    # Final stats
    results = summary["results"]
    n_done    = sum(1 for r in results if r.get("status") == "done")
    n_failed  = sum(1 for r in results if r.get("status") == "failed")
    n_skipped = sum(1 for r in results if r.get("status") == "skipped")

    print(f"\n{'='*60}")
    print(f"  DONE: {n_done}   FAILED: {n_failed}   SKIPPED: {n_skipped}")
    print(f"  Summary: {summary_path}")
    print(f"{'='*60}\n")

    return 0 if n_failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
