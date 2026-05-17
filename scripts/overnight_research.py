#!/usr/bin/env python3
"""
Overnight Classic MM research loop — autonomous orchestrator.

Goal: search Classic strategy parameter space for a configuration that
hits Return > +20% AND Max DD < 30% on the BTC 1m 3y dataset.

Usage:
    # Start in background, leave for the day:
    cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
    source venv/bin/activate
    nohup python scripts/overnight_research.py \
        > automation/overnight_$(date +%Y%m%d_%H%M).log 2>&1 &
    echo $! > automation/overnight.pid

    # Stop gracefully at any time:
    touch automation/STOP
    # OR:
    kill $(cat automation/overnight.pid)

    # Check progress:
    tail -f automation/overnight_*.log
    cat automation/state.json | python3 -m json.tool
    cat automation/results.jsonl | tail -5

Design:
    - Baseline = Variant C from the 4-way sweep (BASE=4, INV=0.3, TT=0.6).
    - Tier 1: 6 single-axis perturbations from baseline.
    - Tier 2: best Tier 1 + each of 5 additional lever changes.
    - Tier 3: fine-grained perturbations around best Tier 2.
    - Each experiment runs trade_simulator full mode (~10 min on warm cache).
    - State persisted to automation/state.json so the loop can resume on crash.
    - All trial results appended to automation/results.jsonl.
    - Operator can stop cleanly via `touch automation/STOP`.
"""

import argparse
import configparser
import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
AUTO_BASE = PROJECT_ROOT / "automation"
AUTO_BASE.mkdir(exist_ok=True)

# Paths populated by setup_session() per-invocation. Each session gets its
# own automation/<session>/ namespace so 3 instances can run in parallel
# without trampling each other's state.
SESSION: str = ""
AUTO_DIR: Path = AUTO_BASE
STATE_FILE: Path = AUTO_BASE / "state.json"
RESULTS_LOG: Path = AUTO_BASE / "results.jsonl"
STOP_FILE: Path = AUTO_BASE / "STOP"
TRIAL_LOG_DIR: Path = AUTO_BASE / "trial_logs"
TRIAL_CFG_DIR: Path = AUTO_BASE / "trial_configs"
BASE_TEMPLATE: Path = PROJECT_ROOT / "config_btc_classic_1m_binance.ini"


def setup_session(name: str, template: Path) -> None:
    """Repoint module globals so this run lives in automation/<name>/."""
    global SESSION, AUTO_DIR, STATE_FILE, RESULTS_LOG, STOP_FILE
    global TRIAL_LOG_DIR, TRIAL_CFG_DIR, BASE_TEMPLATE
    SESSION = name
    if name:
        AUTO_DIR = AUTO_BASE / name
    else:
        AUTO_DIR = AUTO_BASE
    AUTO_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE = AUTO_DIR / "state.json"
    RESULTS_LOG = AUTO_DIR / "results.jsonl"
    STOP_FILE = AUTO_DIR / "STOP"
    TRIAL_LOG_DIR = AUTO_DIR / "trial_logs"
    TRIAL_CFG_DIR = AUTO_DIR / "trial_configs"
    TRIAL_LOG_DIR.mkdir(exist_ok=True)
    TRIAL_CFG_DIR.mkdir(exist_ok=True)
    BASE_TEMPLATE = template

# Baseline params = Variant U: Variant C's tight inventory (INV=0.3)
# COMBINED with high TREND_TRESHOLD=0.8 (NOT C's 0.6).
#
# Code dive after Diag #3 found that:
#   - Trend Trigger Close (-$15k bleed) is gated by TREND_TRESHOLD+VOL_THRESHOLD,
#     NOT by MAX_POS_TRESHOLD as I initially hypothesised.
#   - C lowered TT to 0.6 → trend regime engaged 12× more often → TTC fires
#     72 times instead of 6, accruing $-15k bleed.
#   - U = keep INV=0.3 (SL count low, real benefit) + TT=0.8 (no TTC bleed).
#
# Expected: U should beat C (-25% / 26% DD) by reducing TTC bleed to baseline level.
BASELINE: dict[str, str] = {
    "BASE_MULTIPLIER":        "4",
    "PROFIT_MULTIPLIER":      "1.5",
    "MAX_INVENTORY_RATIO":    "0.3",
    "TREND_TRESHOLD":         "0.8",
    "MAX_POS_TRESHOLD":       "0.3",
    "INVENTORY_SKEW_FACTOR":  "0.7",
    "BIAS_CLOSE_MULTIPLIER":  "1.0",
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
    "FUNDING_TARGET_BIAS":    "0.0",       # disabled — no funding CSV
    "POC_ANCHORS_ENABLE":     "1",
}

# Target — when reached, stop.
TARGET_RETURN_PCT = 20.0
TARGET_MAX_DD_PCT = 30.0

# Hard budget.
MAX_TRIALS = 25
MAX_HOURS  = 12.0


# ---------------------------------------------------------------------------
# Experiment plan
# ---------------------------------------------------------------------------

# Each tier is a list of (label, params_override_dict, hypothesis_text).
# Override dict is MERGED on top of baseline (or best of previous tier).

TIER1 = [
    # First trial = BASELINE itself (no overrides). Verifies that "U"
    # (= C with TT=0.8) really beats C (-25%/26%). If U_baseline is
    # itself >= -10%, target may be within easy reach in Tier 1.
    ("U_baseline",     {},
     "C's inventory cap (0.3) WITH default TT=0.8 (eliminate TTC bleed)"),
    ("F_trend_rarer", {"TREND_TRESHOLD": "0.95"},
     "TT very high — trend regime almost never engages"),
    ("G_skew_strong", {"INVENTORY_SKEW_FACTOR": "1.0"},
     "stronger Avellaneda-Stoikov mid-shift, prevents inventory build-up"),
    ("H_sl_wide",     {"STOP_LOSS_MULTIPLIER": "2.0"},
     "wider SL cuts fewer trends — let positions ride longer"),
    ("I_hyst_slow",   {"CANCEL_HYSTERESIS_BPS": "4.0"},
     "slower re-anchor reduces cancel/replace cost (fees were 68% of loss)"),
    ("J_inv_tight",   {"MAX_INVENTORY_RATIO": "0.2"},
     "even tighter inventory cap"),
    ("K_inv_looser",  {"MAX_INVENTORY_RATIO": "0.4"},
     "looser inventory cap — see if Phase 2 over-constrains"),
]


def build_tier2(best_params: dict[str, str], best_label: str) -> list:
    """Tier 2: best Tier 1 + each additional lever."""
    return [
        (f"K_t2_{best_label}_max_pos",
         {**best_params, "MAX_POS_TRESHOLD": "0.95"},
         "stacking max_pos relief on top of T1 winner"),
        (f"L_t2_{best_label}_skew_strong",
         {**best_params, "INVENTORY_SKEW_FACTOR": "1.5"},
         "stacking strong A-S skew on top of T1 winner"),
        (f"M_t2_{best_label}_hyst_slow",
         {**best_params, "CANCEL_HYSTERESIS_BPS": "5.0"},
         "stacking very slow re-anchor"),
        (f"N_t2_{best_label}_tp_wide",
         {**best_params, "TAKE_PROFIT_MULTIPLIER": "1.0"},
         "wider TP to capture more per fill"),
        (f"O_t2_{best_label}_sl_wide",
         {**best_params, "STOP_LOSS_MULTIPLIER": "3.0"},
         "much wider SL — fewer stop-outs"),
    ]


def build_tier3(best_params: dict[str, str], best_label: str) -> list:
    """Tier 3: fine-grained perturbations around T2 winner."""
    base = dict(best_params)

    def _perturb(key: str, delta: float, scale: str = "abs") -> dict:
        v = float(base.get(key, "0"))
        if scale == "rel":
            new_v = max(0.05, v * (1.0 + delta))
        else:
            new_v = max(0.05, v + delta)
        out = dict(base)
        out[key] = f"{new_v:.3f}"
        return out

    return [
        (f"P_t3_inv_lower",   _perturb("MAX_INVENTORY_RATIO", -0.05),
         "tighter inventory by 5pp"),
        (f"Q_t3_inv_higher",  _perturb("MAX_INVENTORY_RATIO", +0.05),
         "looser inventory by 5pp"),
        (f"R_t3_base_higher", _perturb("BASE_MULTIPLIER", +1.0),
         "wider spread by 1×"),
        (f"S_t3_base_lower",  _perturb("BASE_MULTIPLIER", -1.0),
         "tighter spread by 1×"),
        (f"T_t3_profit_high", _perturb("PROFIT_MULTIPLIER", +0.5),
         "wider TP target"),
    ]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "current_tier": 1,
        "trials_done": 0,
        "tier1_results": [],
        "tier2_results": [],
        "tier3_results": [],
        "best_overall": None,
        "stopped_reason": None,
    }


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2))


def append_result(result: dict) -> None:
    with open(RESULTS_LOG, "a") as f:
        f.write(json.dumps(result) + "\n")


def write_trial_config(template_path: Path, overrides: dict[str, str],
                       label: str) -> Path:
    """Build a trial config by overlaying overrides on the template."""
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.optionxform = str
    cfg.read(template_path, encoding="utf-8")
    settings = cfg["SETTINGS"]
    for key, value in overrides.items():
        settings[key] = str(value)
    settings["ENV"] = f"RESEARCH_{label}"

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

    def bucket(name: str):
        m = re.findall(
            rf"{name}: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)", text)
        if not m: return None
        c, v, p = m[-1]
        return {"count": int(c),
                "volume": float(v.replace(",", "")),
                "pnl": float(p.replace(",", ""))}

    buckets = {
        "stop_losses":         bucket("Stop Losses"),
        "take_profits":        bucket("Take Profits"),
        "timeout_closes":      bucket("Timeout Closes"),
        "limit_orders":        bucket("Limit Orders"),
        "trend_limit":         bucket("Trend Limit Orders"),
        "trend_trigger_close": bucket("Trend Trigger Close"),
        "trend_trigger_open":  bucket("Trend Trigger Open"),
    }

    # Trade-level PF (from per-trade decomposition)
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
        "buckets":          buckets,
        "had_error":        has_traceback,
    }


def score(metrics: dict) -> float:
    """Composite score for ranking. Higher = better.

    Combines:
      - return percentage (positive bias)
      - inverse drawdown (lower DD better)
      - trade count saturation factor
      - profit factor as multiplier when > 1

    Range ~ -100 (catastrophic) to +200 (great).
    """
    fb = metrics.get("final_balance") or 0
    sb = metrics.get("starting_balance") or 100000
    if sb <= 0:
        return -200.0
    ret_pct = (fb / sb - 1) * 100  # e.g. -25 or +35
    dd = max(metrics.get("max_drawdown_pct") or 50.0, 0.5)
    n  = metrics.get("total_trades") or 0
    pf = metrics.get("profit_factor") or 0.0
    n_factor = min(n, 200) / 200 if n > 0 else 0.1

    # core = (return + 50) / dd  — converts -50%return / 10%dd → 0, +20%/10% → 7
    core = (ret_pct + 50.0) / dd
    pf_mult = 1.0
    if pf is not None and pf != float("inf"):
        if pf >= 2.0:   pf_mult = 1.15
        elif pf >= 1.0: pf_mult = 1.05
        else:           pf_mult = 0.80
    return core * n_factor * pf_mult


def target_hit(metrics: dict) -> bool:
    fb = metrics.get("final_balance") or 0
    sb = metrics.get("starting_balance") or 100000
    ret_pct = (fb / sb - 1) * 100
    dd = metrics.get("max_drawdown_pct") or 100.0
    return ret_pct >= TARGET_RETURN_PCT and dd <= TARGET_MAX_DD_PCT


def run_trial(label: str, params: dict[str, str]) -> dict:
    """Write config, run trade_simulator, parse, return result dict."""
    log(f"=== TRIAL {label} ===")
    log(f"  overrides: " + ", ".join(
        f"{k}={v}" for k, v in params.items() if BASELINE.get(k) != v))

    cfg_path = write_trial_config(BASE_TEMPLATE, params, label)
    log_path = TRIAL_LOG_DIR / f"trial_{label}.log"

    # Use project venv python if available
    venv_py = PROJECT_ROOT / "venv" / "bin" / "python"
    py = str(venv_py) if venv_py.exists() else sys.executable

    cmd = [py, "trade_simulator.py", str(cfg_path.relative_to(PROJECT_ROOT))]
    log(f"  cmd: {' '.join(cmd)}")
    log(f"  log: {log_path}")

    started = time.time()
    with open(log_path, "w") as logf:
        proc = subprocess.Popen(
            cmd, cwd=str(PROJECT_ROOT), stdout=logf, stderr=subprocess.STDOUT
        )
        # Poll for completion + STOP check
        while True:
            rc = proc.poll()
            if rc is not None:
                break
            if STOP_FILE.exists():
                log("  STOP file detected — killing trial subprocess")
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
            time.sleep(10)
    elapsed = time.time() - started

    metrics = parse_sim_log(log_path)
    result = {
        "label":      label,
        "params":     params,
        "metrics":    metrics,
        "elapsed_s":  round(elapsed, 1),
        "score":      score(metrics),
        "target_hit": target_hit(metrics),
        "log_path":   str(log_path),
        "config_path": str(cfg_path),
        "ts":         dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    append_result(result)

    log(f"  result: final=${metrics.get('final_balance')} "
        f"ret={(metrics.get('final_balance', 0) / (metrics.get('starting_balance', 1) or 1) - 1) * 100:.1f}% "
        f"dd={metrics.get('max_drawdown_pct')}% "
        f"trades={metrics.get('total_trades')} "
        f"pf={metrics.get('profit_factor')} "
        f"score={result['score']:.2f}  "
        f"elapsed={elapsed:.0f}s")
    return result


def run_tier(tier_num: int, experiments: list, state: dict,
             trial_budget_left: int) -> tuple[dict, int]:
    """Run all experiments in a tier. Return best result and trials used."""
    tier_results = []
    trials_used = 0
    for label, overrides, hyp in experiments:
        if trial_budget_left - trials_used <= 0:
            log(f"trial budget exhausted at tier {tier_num}")
            break
        if STOP_FILE.exists():
            log("STOP file detected — halting tier")
            break

        params = {**BASELINE, **overrides}
        log(f"\n--- Tier {tier_num} trial: {label}  hyp: {hyp}")

        try:
            result = run_trial(label, params)
        except Exception as e:
            log(f"  trial {label} CRASHED: {e}")
            result = {
                "label": label, "params": params, "metrics": {}, "score": -200.0,
                "target_hit": False, "error": str(e),
                "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
            append_result(result)

        tier_results.append(result)
        trials_used += 1
        state[f"tier{tier_num}_results"] = tier_results
        state["trials_done"] += 1
        save_state(state)

        if result.get("target_hit"):
            log(f"TARGET HIT on trial {label}!")
            break

    if not tier_results:
        return None, 0
    best = max(tier_results, key=lambda r: r["score"])
    log(f"Tier {tier_num} best: {best['label']} score={best['score']:.2f}")
    return best, trials_used


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Overnight Classic MM research")
    ap.add_argument("--max-trials", type=int, default=MAX_TRIALS)
    ap.add_argument("--max-hours",  type=float, default=MAX_HOURS)
    ap.add_argument("--resume", action="store_true", help="resume from state.json")
    ap.add_argument("--session", default="",
                    help="Namespace for automation/<session>/ — run 3 parallel "
                         "sessions with different names without state collision")
    ap.add_argument("--template", default="config_btc_classic_1m_binance.ini",
                    help="Base config template for trials (default: 1m binance)")
    ap.add_argument("--baseline-overrides", default=None,
                    help="JSON dict of per-session baseline param overrides, "
                         "e.g. '{\"BASE_MULTIPLIER\":\"6\",\"MAX_INVENTORY_RATIO\":\"0.25\"}'. "
                         "Lets 3 sessions explore 3 different starting points.")
    args = ap.parse_args()

    # Set up namespaced session paths BEFORE anything else uses globals
    template_path = (PROJECT_ROOT / args.template).resolve()
    if not template_path.exists():
        sys.exit(f"ERROR: template not found: {template_path}")
    setup_session(args.session, template_path)

    # Apply per-session baseline overrides if provided
    if args.baseline_overrides:
        try:
            overrides = json.loads(args.baseline_overrides)
        except Exception as e:
            sys.exit(f"ERROR: --baseline-overrides not valid JSON: {e}")
        for k, v in overrides.items():
            BASELINE[k] = str(v)

    if STOP_FILE.exists():
        STOP_FILE.unlink()

    state = load_state() if args.resume else {
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "current_tier": 1, "trials_done": 0,
        "tier1_results": [], "tier2_results": [], "tier3_results": [],
        "best_overall": None, "stopped_reason": None,
    }
    save_state(state)

    log(f"=== Overnight research started ===")
    log(f"  baseline: {BASELINE}")
    log(f"  target: Return >= +{TARGET_RETURN_PCT}% AND DD <= {TARGET_MAX_DD_PCT}%")
    log(f"  budget: max {args.max_trials} trials OR {args.max_hours} hours")
    log(f"  template: {BASE_TEMPLATE}")
    log(f"  results: {RESULTS_LOG}")
    log(f"  Stop anytime with: touch {STOP_FILE}")

    deadline = time.time() + args.max_hours * 3600
    trial_budget = args.max_trials

    # Track overall best across all tiers
    best_overall = None

    def update_best(candidate):
        nonlocal best_overall
        if candidate is None: return
        if best_overall is None or candidate["score"] > best_overall["score"]:
            best_overall = candidate
            state["best_overall"] = candidate
            save_state(state)
            log(f"  *** new overall best: {candidate['label']} score={candidate['score']:.2f}")

    # Tier 1
    if state["current_tier"] <= 1 and trial_budget > 0:
        log("\n========== TIER 1: single-axis from baseline ==========")
        best_t1, used = run_tier(1, TIER1, state, trial_budget)
        trial_budget -= used
        update_best(best_t1)
        state["current_tier"] = 2
        save_state(state)
        if best_t1 and best_t1.get("target_hit"):
            state["stopped_reason"] = "target_hit_t1"
            save_state(state); _final_report(state); return
    else:
        best_t1 = max(state.get("tier1_results", []) or [None],
                      key=lambda r: (r or {}).get("score", -999))

    if best_t1 is None or trial_budget <= 0 or time.time() > deadline:
        state["stopped_reason"] = "budget_exhausted_or_no_t1"
        save_state(state); _final_report(state); return
    if STOP_FILE.exists():
        state["stopped_reason"] = "operator_stopped_after_t1"
        save_state(state); _final_report(state); return

    # Tier 2
    if state["current_tier"] <= 2 and trial_budget > 0:
        log("\n========== TIER 2: best Tier 1 + each lever ==========")
        tier2_exps = build_tier2(best_t1["params"], best_t1["label"])
        best_t2, used = run_tier(2, tier2_exps, state, trial_budget)
        trial_budget -= used
        update_best(best_t2)
        state["current_tier"] = 3
        save_state(state)
        if best_t2 and best_t2.get("target_hit"):
            state["stopped_reason"] = "target_hit_t2"
            save_state(state); _final_report(state); return
    else:
        best_t2 = max(state.get("tier2_results", []) or [None],
                      key=lambda r: (r or {}).get("score", -999))

    if best_t2 is None or trial_budget <= 0 or time.time() > deadline:
        state["stopped_reason"] = "budget_exhausted_or_no_t2"
        save_state(state); _final_report(state); return
    if STOP_FILE.exists():
        state["stopped_reason"] = "operator_stopped_after_t2"
        save_state(state); _final_report(state); return

    # Tier 3
    if state["current_tier"] <= 3 and trial_budget > 0:
        log("\n========== TIER 3: fine-tune around best Tier 2 ==========")
        tier3_exps = build_tier3(best_t2["params"], best_t2["label"])
        best_t3, used = run_tier(3, tier3_exps, state, trial_budget)
        trial_budget -= used
        update_best(best_t3)
        state["current_tier"] = 4
        save_state(state)
        if best_t3 and best_t3.get("target_hit"):
            state["stopped_reason"] = "target_hit_t3"
            save_state(state); _final_report(state); return

    state["stopped_reason"] = (
        "completed" if trial_budget > 0 else "trial_budget_exhausted"
    )
    save_state(state)
    _final_report(state)


def _final_report(state: dict):
    log("\n" + "=" * 60)
    log("=== FINAL REPORT ===")
    log("=" * 60)
    log(f"stopped_reason: {state.get('stopped_reason')}")
    log(f"trials_done: {state.get('trials_done')}")
    for tier in (1, 2, 3):
        results = state.get(f"tier{tier}_results", [])
        log(f"\n--- Tier {tier} ({len(results)} trials) ---")
        for r in results:
            m = r.get("metrics", {})
            fb = m.get("final_balance") or 0
            sb = m.get("starting_balance") or 100000
            ret = (fb / sb - 1) * 100 if sb else 0
            dd = m.get("max_drawdown_pct") or 0
            log(f"  {r['label']:<30} ret={ret:>+7.2f}%  dd={dd:>5.2f}%  "
                f"score={r['score']:>+7.2f}  trades={m.get('total_trades')}")

    best = state.get("best_overall")
    if best:
        m = best.get("metrics", {})
        fb = m.get("final_balance") or 0
        sb = m.get("starting_balance") or 100000
        ret = (fb / sb - 1) * 100
        log(f"\n=== BEST OVERALL: {best['label']} ===")
        log(f"  return: {ret:+.2f}%")
        log(f"  max DD: {m.get('max_drawdown_pct'):.2f}%")
        log(f"  trades: {m.get('total_trades')}")
        log(f"  profit_factor: {m.get('profit_factor')}")
        log(f"  config:  {best.get('config_path')}")
        log(f"  log:     {best.get('log_path')}")
        log(f"  score:   {best['score']:.2f}")
        log(f"  target_hit: {best.get('target_hit')}")
        log(f"\n  Overrides vs baseline:")
        for k, v in best["params"].items():
            if BASELINE.get(k) != v:
                log(f"    {k}: {BASELINE.get(k)} → {v}")
    else:
        log("\n  No best found (all trials failed or no trials ran).")
    log("\nDone.")


if __name__ == "__main__":
    main()
