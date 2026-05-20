#!/usr/bin/env python3
"""
Overnight Classic MM OFAT research — one-factor-at-a-time around Variant U.

Each trial = bit-identical Variant U baseline + EXACTLY ONE parameter override.
16 trials, 3 parallel by default → ~22h wallclock on 1s BTC sim.

Stop conditions (the ONLY authorised stops):
  - --max-trials reached (default 16)
  - --max-hours reached (default 23)
  - touch automation/<session>/STOP
  - external SIGINT/SIGTERM

NO target_hit gating, NO peer kill, NO early exit.

Usage:
    nohup python scripts/overnight_research.py \\
        --session btc_ofat_1s \\
        > logs/ofat_$(date +%Y%m%d_%H%M).log 2>&1 &

    # dry-run plan only, no simulator launches:
    python scripts/overnight_research.py --session smoke --dry-run

    # stop gracefully:
    touch automation/btc_ofat_1s/STOP
"""

import argparse
import configparser
import datetime as dt
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
AUTO_BASE = PROJECT_ROOT / "automation"
AUTO_BASE.mkdir(exist_ok=True)

# Session-namespaced paths (set by setup_session()).
SESSION: str = ""
AUTO_DIR: Path = AUTO_BASE
STATE_FILE: Path = AUTO_BASE / "state.json"
RESULTS_LOG: Path = AUTO_BASE / "results.jsonl"
STOP_FILE: Path = AUTO_BASE / "STOP"
TRIAL_LOG_DIR: Path = AUTO_BASE / "trial_logs"
TRIAL_CFG_DIR: Path = AUTO_BASE / "trial_configs"
BASE_TEMPLATE: Path = PROJECT_ROOT / "config_btc_classic_1s_U_smoke.ini"


def setup_session(name: str, template: Path) -> None:
    global SESSION, AUTO_DIR, STATE_FILE, RESULTS_LOG, STOP_FILE
    global TRIAL_LOG_DIR, TRIAL_CFG_DIR, BASE_TEMPLATE
    SESSION = name
    AUTO_DIR = AUTO_BASE / name if name else AUTO_BASE
    AUTO_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE = AUTO_DIR / "state.json"
    RESULTS_LOG = AUTO_DIR / "results.jsonl"
    STOP_FILE = AUTO_DIR / "STOP"
    TRIAL_LOG_DIR = AUTO_DIR / "trial_logs"
    TRIAL_CFG_DIR = AUTO_DIR / "trial_configs"
    TRIAL_LOG_DIR.mkdir(exist_ok=True)
    TRIAL_CFG_DIR.mkdir(exist_ok=True)
    BASE_TEMPLATE = template


# Variant V baseline — promoted 2026-05-19 from btc_ofat_1s batch
# (bias_close_lo was the top Pareto+ improver: ret +63.11%, DD 2.58%, PF 1.338,
# Calmar 24.46 vs original Variant U: +61.81% / 3.19% / 1.33 / 19.38).
# The ONLY change from U is BIAS_CLOSE_MULTIPLIER 1.0 → 0.6 (weaker closing pull).
BASELINE: dict[str, str] = {
    "BASE_MULTIPLIER":        "4",
    "PROFIT_MULTIPLIER":      "1.5",
    "MAX_INVENTORY_RATIO":    "0.3",
    "TREND_TRESHOLD":         "0.8",
    "MAX_POS_TRESHOLD":       "0.3",
    "INVENTORY_SKEW_FACTOR":  "0.7",
    "BIAS_CLOSE_MULTIPLIER":  "0.6",
    "BIAS_OPEN_MULTIPLIER":   "0.1",
    "MIN_EDGE_MULTIPLIER":    "1.3",
    "CANCEL_HYSTERESIS_BPS":  "1.5",
    "MEAN_REVERT_TREND":      "2",
    "TREND_REGIME_LOW":       "0.3",
    "TREND_REGIME_HIGH":      "0.6",
    "STOP_LOSS_MULTIPLIER":   "0.95",
    "TAKE_PROFIT_MULTIPLIER": "0.5",
    "STOP_LOSS_MIN_POS":      "0.4",
    "TAKE_PROFIT_MIN_POS":    "0.4",
    "MM_WEB_ENABLE":          "1",
    "FUNDING_TARGET_BIAS":    "0.0",
    "POC_ANCHORS_ENABLE":     "1",
}

# Reference metrics for the OFAT report — frozen reference for current BASELINE.
# Updated 2026-05-19 to Variant V (was Variant U: 61.81/3.19/1.33/19.38).
U_BASELINE_METRICS: dict[str, float] = {
    "return_pct":       63.11,
    "max_drawdown_pct":  2.58,
    "profit_factor":     1.338,
    "calmar":           24.46,
}

# Compatibility-check grid around Variant V baseline.
# Designed 2026-05-19 from btc_ofat_1s OFAT results: V = U+BIAS_CLOSE_MULTIPLIER=0.6
# was the top Pareto+ improver. This batch tests whether each OTHER positive-Calmar
# OFAT improver from that batch stacks additively with V.
#
# Each trial = V baseline + EXACTLY ONE additional axis.
# Trial 1 (v_control) = pure V, no override → expected to reproduce Calmar 24.46
# (sanity check that BASELINE values are wired correctly).
#
# Excluded from the previous-batch +Calmar list:
#   - bias_close_lo: now IS the V baseline
#   - bias_close_hi: same param as V baseline (would just override V back)
#   - min_edge_lo: previous run was bit-identical to U (param not active here)
#   - hyst_slow, sl_widest, tp_wide: NEGATIVE Calmar delta in prev batch
#
# Size-cap params (LEVERAGE, MAX_POS_TRESHOLD, MAX_INVENTORY_RATIO,
# BASE_BALANCE, *_MIN_POS) are intentionally NOT tuned — see frozen list
# in .claude/skills/auto-tune-config/scripts/params_schema.json.
TRIALS: list[tuple[str, dict[str, str], str]] = [
    ("v_control",          {},                                 "pure V baseline (sanity: should reproduce Calmar 24.46)"),
    ("v_tp_tight",         {"TAKE_PROFIT_MULTIPLIER": "0.3"},  "V + top Δret Pareto+ from prev batch (+6.90pp ret, 0DD)"),
    ("v_sl_wider",         {"STOP_LOSS_MULTIPLIER":   "1.5"},  "V + top Δret outright (+10.12pp ret, was non-Pareto due to DD)"),
    ("v_inv_skew_lo",      {"INVENTORY_SKEW_FACTOR":  "0.4"},  "V + second DD-reducer (do they stack or saturate?)"),
    ("v_tt_low",           {"TREND_TRESHOLD":         "0.7"},  "V + tt_low (prev +1.02 ΔCalmar)"),
    ("v_hyst_fast",        {"CANCEL_HYSTERESIS_BPS":  "0.5"},  "V + hyst_fast (prev +0.74 ΔCalmar)"),
    ("v_inv_skew_hi",      {"INVENTORY_SKEW_FACTOR":  "1.1"},  "V + inv_skew_hi (prev +0.53 ΔCalmar)"),
    ("v_tt_high",          {"TREND_TRESHOLD":         "0.95"}, "V + tt_high (prev +0.79 ΔCalmar)"),
    ("v_bias_open_hi",     {"BIAS_OPEN_MULTIPLIER":   "0.25"}, "V + bias_open_hi (prev +0.28 ΔCalmar)"),
    ("v_bias_open_lo",     {"BIAS_OPEN_MULTIPLIER":   "0.05"}, "V + bias_open_lo (prev +0.23 ΔCalmar)"),
    ("v_min_edge_hi",      {"MIN_EDGE_MULTIPLIER":    "1.8"},  "V + min_edge_hi (prev +0.17 ΔCalmar)"),
]

MAX_TRIALS_DEFAULT = 11
MAX_HOURS_DEFAULT  = 23.0
PARALLEL_DEFAULT   = 3
POLL_INTERVAL_S    = 10


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2))


def append_result(result: dict) -> None:
    with open(RESULTS_LOG, "a") as f:
        f.write(json.dumps(result) + "\n")


def write_trial_config(template_path: Path, overrides: dict[str, str],
                       label: str) -> Path:
    """Write a trial config: start from template, force ALL BASELINE keys,
    then apply the single OFAT override. Guarantees bit-identical baseline
    across trials regardless of what the template happens to ship with."""
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.optionxform = str
    cfg.read(template_path, encoding="utf-8")
    settings = cfg["SETTINGS"]
    for key, value in BASELINE.items():
        settings[key] = str(value)
    for key, value in overrides.items():
        settings[key] = str(value)
    settings["ENV"] = f"OFAT_{label}"
    out_path = TRIAL_CFG_DIR / f"config_{label}.ini"
    with open(out_path, "w") as f:
        cfg.write(f)
    return out_path


def parse_sim_log(log_path: Path) -> dict:
    """Extract key metrics from a trade_simulator stdout log."""
    text = log_path.read_text(errors="replace")

    def last(pattern: str, conv=float):
        ms = list(re.finditer(pattern, text))
        if not ms:
            return None
        try:
            return conv(ms[-1].group(1).replace(",", ""))
        except Exception:
            return None

    starting = last(r"Starting Balance: \$([\d,.\-]+)")
    final    = last(r"Final Balance: \$([\d,.\-]+)")
    pnl      = last(r"Total P&L: \$([\d,.\-]+)")
    trades   = last(r"Total Trades: (\d+)", conv=int)
    win_rate = last(r"Win Rate: ([\d.]+)%")
    dd       = last(r"Max Drawdown: ([\d.\-]+)%")
    sharpe   = last(r"Sharpe Ratio: ([\d.\-]+)")
    avg_win  = last(r"Average Win: \$([\d,.\-]+)")
    avg_loss = last(r"Average Loss: \$(-?[\d,.]+)")

    pf = None
    if win_rate is not None and trades and avg_win is not None and avg_loss is not None:
        n_win  = round(trades * win_rate / 100)
        n_loss = trades - n_win
        gp = avg_win * n_win
        gl = abs(avg_loss * n_loss)
        if gl > 0:
            pf = gp / gl
        elif gp > 0:
            pf = float("inf")
        else:
            pf = 0.0

    has_traceback = "Traceback" in text or "ERROR" in text[:5000]

    return {
        "starting_balance": starting,
        "final_balance":    final,
        "total_pnl":        pnl,
        "total_trades":     trades,
        "win_rate_pct":     win_rate,
        "max_drawdown_pct": dd,
        "sharpe":           sharpe,
        "avg_win":          avg_win,
        "avg_loss":         avg_loss,
        "profit_factor":    pf,
        "had_error":        has_traceback,
    }


def calmar(metrics: dict) -> float:
    """Pure Calmar: (return_ratio - 1) / (DD% / 100, floored at 0.5%)."""
    fb = metrics.get("final_balance") or 0
    sb = metrics.get("starting_balance") or 100000
    dd = max(metrics.get("max_drawdown_pct") or 0.5, 0.5)
    return (fb / sb - 1) / (dd / 100)


def ret_pct(metrics: dict) -> float:
    fb = metrics.get("final_balance") or 0
    sb = metrics.get("starting_balance") or 100000
    return (fb / sb - 1) * 100 if sb else 0.0


# ---------------------------------------------------------------------------
# Trial subprocess management
# ---------------------------------------------------------------------------

def start_trial(label: str, overrides: dict[str, str]) -> dict:
    cfg_path = write_trial_config(BASE_TEMPLATE, overrides, label)
    log_path = TRIAL_LOG_DIR / f"trial_{label}.log"
    venv_py = PROJECT_ROOT / "venv" / "bin" / "python"
    py = str(venv_py) if venv_py.exists() else sys.executable
    cmd = [py, "trade_simulator.py", str(cfg_path.relative_to(PROJECT_ROOT))]
    logf = open(log_path, "w")
    # Force non-interactive matplotlib backend: macOS TCC blocks the lazy
    # import of backend_macosx.py for headless subprocesses, which crashes
    # plot_performance() at plt.figure(). Agg writes PNGs without any GUI.
    env = os.environ.copy()
    env["MPLBACKEND"] = "Agg"
    proc = subprocess.Popen(
        cmd, cwd=str(PROJECT_ROOT), stdout=logf, stderr=subprocess.STDOUT,
        env=env,
    )
    log(f"  start {label} pid={proc.pid} log={log_path.name}")
    return {
        "proc":      proc,
        "logf":      logf,
        "log_path":  log_path,
        "cfg_path":  cfg_path,
        "label":     label,
        "overrides": overrides,
        "started":   time.time(),
    }


def finalize_trial(info: dict) -> dict:
    try:
        info["logf"].close()
    except Exception:
        pass
    metrics = parse_sim_log(info["log_path"])
    params = {**BASELINE, **info["overrides"]}
    result = {
        "label":       info["label"],
        "overrides":   info["overrides"],
        "params":      params,
        "metrics":     metrics,
        "calmar":      calmar(metrics),
        "elapsed_s":   round(time.time() - info["started"], 1),
        "log_path":    str(info["log_path"]),
        "config_path": str(info["cfg_path"]),
        "ts":          dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    append_result(result)
    log(f"  done  {info['label']:<14} ret={ret_pct(metrics):>+7.2f}%  "
        f"dd={metrics.get('max_drawdown_pct')}%  "
        f"pf={metrics.get('profit_factor')}  "
        f"calmar={result['calmar']:+.2f}  "
        f"elapsed={result['elapsed_s']:.0f}s")
    return result


# ---------------------------------------------------------------------------
# OFAT grid runner
# ---------------------------------------------------------------------------

def run_ofat_grid(state: dict, trials: list, deadline: float,
                  parallel: int) -> None:
    queue = list(trials)
    running: dict[str, dict] = {}
    log(f"=== OFAT grid: {len(queue)} trials, parallel={parallel} ===")

    def _signal_all(sig=signal.SIGINT):
        for info in running.values():
            try:
                info["proc"].send_signal(sig)
            except Exception:
                pass

    stop_reason = None
    while queue or running:
        if STOP_FILE.exists():
            log("STOP file detected — draining running trials")
            stop_reason = "stop_file"
            _signal_all()
            break
        if time.time() > deadline:
            log("max-hours deadline reached — draining running trials")
            stop_reason = "max_hours"
            _signal_all()
            break

        # Fill empty slots from queue.
        while queue and len(running) < parallel:
            label, overrides, hyp = queue.pop(0)
            log(f"--- trial {label}: {hyp}")
            log(f"    override: {overrides}")
            running[label] = start_trial(label, overrides)

        # Poll for any finished trials.
        finished_labels = [
            lbl for lbl, info in running.items()
            if info["proc"].poll() is not None
        ]
        for lbl in finished_labels:
            try:
                result = finalize_trial(running[lbl])
                state["results"].append(result)
                state["trials_done"] += 1
                save_state(state)
            except Exception as e:
                log(f"  ERROR finalizing {lbl}: {e}")
            del running[lbl]

        if running and not finished_labels:
            time.sleep(POLL_INTERVAL_S)

    # Drain whatever is still running after a stop signal.
    for lbl, info in list(running.items()):
        try:
            info["proc"].wait(timeout=30)
        except subprocess.TimeoutExpired:
            info["proc"].kill()
        try:
            result = finalize_trial(info)
            state["results"].append(result)
            state["trials_done"] += 1
        except Exception as e:
            log(f"  ERROR finalizing drained {lbl}: {e}")

    state["stopped_reason"] = stop_reason or "completed"
    save_state(state)


# ---------------------------------------------------------------------------
# Final OFAT report
# ---------------------------------------------------------------------------

def generate_ofat_report(state: dict) -> Path:
    results = state.get("results", [])
    U = U_BASELINE_METRICS

    rows = []
    for r in results:
        m = r.get("metrics", {})
        rows.append({
            "label":     r["label"],
            "overrides": r["overrides"],
            "ret":       ret_pct(m),
            "dd":        float(m.get("max_drawdown_pct") or 0.0),
            "pf":        m.get("profit_factor"),
            "calmar":    r["calmar"],
        })

    pareto = []
    for row in rows:
        d_ret = row["ret"] - U["return_pct"]
        d_dd  = row["dd"]  - U["max_drawdown_pct"]
        d_pf  = (row["pf"] or 0.0) - U["profit_factor"]
        if d_ret >= 0 and d_dd <= 0 and d_pf >= 0:
            pareto.append((row, d_ret, d_dd, d_pf))

    by_calmar = sorted(rows, key=lambda r: -r["calmar"])

    L = [
        f"# OFAT Report — session `{SESSION or '(default)'}`",
        "",
        f"- Started:        {state.get('started_at')}",
        f"- Trials done:    {state.get('trials_done')}",
        f"- Stop reason:    {state.get('stopped_reason')}",
        f"- Template:       `{BASE_TEMPLATE.name}`",
        "",
        "## Reference: Variant U production",
        f"- Return:  +{U['return_pct']:.2f}%",
        f"- Max DD:   {U['max_drawdown_pct']:.2f}%",
        f"- PF:       {U['profit_factor']:.2f}",
        f"- Calmar:   {U['calmar']:.2f}",
        "",
        "## (a) Strict Pareto improvers vs U",
        "_Trials with Δreturn ≥ 0 AND ΔDD ≤ 0 AND ΔPF ≥ 0._",
        "",
    ]
    if not pareto:
        L.append("_(none — no single-axis perturbation strictly dominates U)_")
    else:
        L.append("| Trial | Override | Δret | ΔDD | ΔPF | Calmar |")
        L.append("|---|---|---|---|---|---|")
        for row, d_ret, d_dd, d_pf in sorted(pareto, key=lambda x: -x[0]["calmar"]):
            ov = ", ".join(f"{k}={v}" for k, v in row["overrides"].items())
            L.append(
                f"| {row['label']} | {ov} | {d_ret:+.2f}pp | {d_dd:+.2f}pp | "
                f"{d_pf:+.3f} | {row['calmar']:+.2f} |"
            )

    L += [
        "",
        "## (b) Single-axis gradient — all trials, sorted by Calmar desc",
        "",
        "| Trial | Override | Return | DD | PF | Calmar | Δret | ΔDD | ΔPF |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for row in by_calmar:
        ov = ", ".join(f"{k}={v}" for k, v in row["overrides"].items())
        d_ret = row["ret"] - U["return_pct"]
        d_dd  = row["dd"]  - U["max_drawdown_pct"]
        d_pf  = (row["pf"] or 0.0) - U["profit_factor"]
        pf_str = f"{row['pf']:.3f}" if row["pf"] is not None else "—"
        L.append(
            f"| {row['label']} | {ov} | {row['ret']:+.2f}% | {row['dd']:.2f}% | "
            f"{pf_str} | {row['calmar']:+.2f} | {d_ret:+.2f}pp | {d_dd:+.2f}pp | "
            f"{d_pf:+.3f} |"
        )

    out = AUTO_DIR / "OFAT_REPORT.md"
    out.write_text("\n".join(L) + "\n")
    log(f"OFAT report written to {out}")
    return out


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Overnight Classic MM OFAT research")
    ap.add_argument("--max-trials", type=int, default=MAX_TRIALS_DEFAULT,
                    help=f"hard cap on number of trials (default {MAX_TRIALS_DEFAULT})")
    ap.add_argument("--max-hours", type=float, default=MAX_HOURS_DEFAULT,
                    help=f"wallclock budget in hours (default {MAX_HOURS_DEFAULT})")
    ap.add_argument("--parallel", type=int, default=PARALLEL_DEFAULT,
                    help=f"concurrent trial subprocesses (default {PARALLEL_DEFAULT})")
    ap.add_argument("--session", default="",
                    help="folder prefix → automation/<session>/")
    ap.add_argument("--template", default="config_btc_classic_1s_U_smoke.ini",
                    help="base config template for trial configs")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the trial plan and exit, no simulator launches")
    ap.add_argument("--skip-labels", default="",
                    help="comma-separated trial labels to skip (already done)")
    ap.add_argument("--resume", action="store_true",
                    help="carry forward results from existing state.json so the "
                         "final report covers prior + new trials")
    args = ap.parse_args()

    template_path = (PROJECT_ROOT / args.template).resolve()
    if not template_path.exists():
        sys.exit(f"ERROR: template not found: {template_path}")
    setup_session(args.session, template_path)

    skip_set = {s.strip() for s in args.skip_labels.split(",") if s.strip()}
    trials_planned = [t for t in TRIALS[:args.max_trials] if t[0] not in skip_set]

    if args.dry_run:
        print("=== OFAT dry-run ===")
        print(f"  session:   {args.session or '(default)'}")
        print(f"  template:  {template_path}")
        print(f"  parallel:  {args.parallel}")
        print(f"  budget:    max {args.max_trials} trials OR {args.max_hours}h")
        if skip_set:
            print(f"  skipping:  {sorted(skip_set)}")
        print(f"  trials to run ({len(trials_planned)}):")
        for i, (label, ov, hyp) in enumerate(trials_planned, 1):
            ov_str = ", ".join(f"{k}={v}" for k, v in ov.items())
            print(f"    {i:2}. {label:<14} {ov_str:<32}  # {hyp}")
        print("  (no simulator runs — dry-run only)")
        return

    if STOP_FILE.exists():
        STOP_FILE.unlink()

    prior_results = []
    if args.resume and STATE_FILE.exists():
        try:
            prior_state = json.loads(STATE_FILE.read_text())
            prior_results = list(prior_state.get("results", []))
        except Exception as e:
            log(f"  resume: failed to read state.json ({e}); starting fresh")
            prior_results = []

    state = {
        "started_at":     dt.datetime.now(dt.timezone.utc).isoformat(),
        "trials_done":    len(prior_results),
        "results":        prior_results,
        "stopped_reason": None,
    }
    save_state(state)

    log("=== Overnight OFAT started ===")
    log(f"  baseline (Variant U): {len(BASELINE)} params (bit-identical across trials)")
    log(f"  template:  {BASE_TEMPLATE}")
    log(f"  results:   {RESULTS_LOG}")
    log(f"  parallel:  {args.parallel}")
    log(f"  budget:    max {args.max_trials} trials OR {args.max_hours}h")
    if skip_set:
        log(f"  skipping:  {sorted(skip_set)}")
    if prior_results:
        log(f"  resuming:  {len(prior_results)} prior results carried forward")
    log(f"  trials:    {len(trials_planned)}")
    log(f"  Stop:      touch {STOP_FILE}")

    deadline = time.time() + args.max_hours * 3600
    run_ofat_grid(state, trials_planned, deadline, args.parallel)
    generate_ofat_report(state)
    log("Done.")


if __name__ == "__main__":
    main()
