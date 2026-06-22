#!/usr/bin/env python3
"""
Auto-tuner for FFTStrategy parameters.

Subcommands:
    init     Create tuning_state/ from a template config.
    run      Loop through trials following random→coarse→fine policy.
    status   Print compact snapshot of current state.
    best     Print the best config found so far (full INI).
    reset    Wipe tuning_state/ (with confirmation).

State lives at tuning_state/state.json under the project root.
Per-trial configs at tuning_state/configs/iter_<N>_<phase>_<param>.ini.
Detailed log at tuning_state/logs/tuner.log.
"""
from __future__ import annotations

import argparse
import configparser
import datetime as dt
import json
import math
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Optional


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
PROJECT_ROOT = SKILL_DIR.parent.parent.parent  # .claude/skills/<name>/scripts/.. = project root
RUN_SIM_SCRIPTS = PROJECT_ROOT / ".claude" / "skills" / "run-simulation" / "scripts"

STATE_DIR = PROJECT_ROOT / "tuning_state"
STATE_FILE = STATE_DIR / "state.json"
CONFIGS_DIR = STATE_DIR / "configs"
LOGS_DIR = STATE_DIR / "logs"
TUNER_LOG = LOGS_DIR / "tuner.log"
BEST_CONFIG = STATE_DIR / "best_config.ini"

SCHEMA_PATH = SCRIPT_DIR / "params_schema.json"

# Sim-state from run-simulation skill. Single-tenant per session — see
# `apply_session()` below: passing --session NAME (or env TUNE_SESSION) puts
# state and sim-tracking under suffixed paths so multiple tuners can run in
# parallel against the same project root without trampling each other.
SIM_STATE_DIR = PROJECT_ROOT / ".sim_state"

# Active session name. Empty string => legacy unsuffixed paths (backward
# compatible with the BTC tune already running). Populated by apply_session().
TUNE_SESSION = ""


def apply_session(name: str) -> None:
    """Repoint state/sim-tracking paths to a session-specific suffix.

    Without a session: tuning_state/, .sim_state/  (legacy, unchanged).
    With session=foo:  tuning_state_foo/, .sim_state_foo/.

    Must be called before any cmd_* runs because globals are captured by
    reference. start_sim.sh / stop_sim.sh / check_sim.sh read the same
    env var TUNE_SESSION; we propagate it via subprocess env in run_trial.
    """
    global TUNE_SESSION, STATE_DIR, STATE_FILE, CONFIGS_DIR, LOGS_DIR
    global TUNER_LOG, BEST_CONFIG, SIM_STATE_DIR
    name = (name or "").strip()
    if not name:
        return
    TUNE_SESSION = name
    suffix = f"_{name}"
    STATE_DIR = PROJECT_ROOT / f"tuning_state{suffix}"
    STATE_FILE = STATE_DIR / "state.json"
    CONFIGS_DIR = STATE_DIR / "configs"
    LOGS_DIR = STATE_DIR / "logs"
    TUNER_LOG = LOGS_DIR / "tuner.log"
    BEST_CONFIG = STATE_DIR / "best_config.ini"
    SIM_STATE_DIR = PROJECT_ROOT / f".sim_state{suffix}"


# Random-phase early-abort: if a probe is underwater (balance < start) past
# this many simulated days, kill it and resample. Random phase has no `best`
# checkpoints to compare against yet, so this rule fills the gap. 120 days
# ~= 4 months -- enough to ride out a normal drawdown, short enough that a
# truly broken parameter combo does not waste 30+ minutes of compute.
RANDOM_UNDERWATER_DAYS = int(os.environ.get("RANDOM_UNDERWATER_DAYS", 180))  # honest-sim 2026-06-20: 6mo. ENV-overridable.
# Matches MarketMakingSimulator default in scripts/lite_simulator.py.
START_BALANCE_DEFAULT = 100_000.0
# EXPERIMENT (trend_v1, env-gated): don't cull break-even probes. The underwater
# abort fires only when balance < START * RANDOM_UNDERWATER_FRAC (default 1.0 =
# legacy break-even floor; set 0.80 to require a real >20% drawdown before culling).
RANDOM_UNDERWATER_FRAC = float(os.environ.get("RANDOM_UNDERWATER_FRAC", 1.0))
# Perf-abort fraction vs best checkpoint (default 0.90 legacy). Lower = gentler;
# <=0 disables the checkpoint perf-abort entirely (budget stops only).
PERF_ABORT_FRAC = float(os.environ.get("PERF_ABORT_FRAC", 0.90))


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def log(msg: str, also_stdout: bool = True) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    line = f"{dt.datetime.utcnow().isoformat(timespec='seconds')}Z  {msg}"
    with open(TUNER_LOG, "a") as f:
        f.write(line + "\n")
    if also_stdout:
        print(line)


def venv_python() -> str:
    candidate = PROJECT_ROOT / "venv" / "bin" / "python"
    if candidate.exists():
        return str(candidate)
    candidate2 = PROJECT_ROOT / ".venv" / "bin" / "python"
    if candidate2.exists():
        return str(candidate2)
    return sys.executable


def load_schema() -> dict:
    # TUNE_SCHEMA lets a session point at an alternate schema (e.g.
    # params_schema_classic.json for the CLASSIC strategy) without editing
    # SCHEMA_PATH. Relative names resolve against SCRIPT_DIR. Empty -> FFT.
    override = (os.environ.get("TUNE_SCHEMA") or "").strip()
    if override:
        p = Path(override)
        if not p.is_absolute():
            p = SCRIPT_DIR / override
        return json.loads(p.read_text())
    return json.loads(SCHEMA_PATH.read_text())


def read_template(template_path: Path) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.optionxform = str  # preserve case
    cfg.read(template_path, encoding="utf-8")
    if "SETTINGS" not in cfg.sections():
        raise RuntimeError(f"Template {template_path} has no [SETTINGS] section")
    return cfg


def write_config(cfg: configparser.ConfigParser, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        cfg.write(f)


# ---------------------------------------------------------------------------
# Score / metrics parser (minimal, mirrors run-simulation final_report.py)
# ---------------------------------------------------------------------------

def parse_log_metrics(log_path: Path) -> dict:
    text = log_path.read_text(errors="replace")

    def last(pat, group=1):
        m = list(re.finditer(pat, text))
        return m[-1].group(group) if m else None

    finals = {
        "starting_balance": last(r"Starting Balance: \$([\d,.\-]+)"),
        "final_balance":    last(r"Final Balance: \$([\d,.\-]+)"),
        "max_drawdown_pct": last(r"Max Drawdown: ([\d.\-]+)%"),
        "win_rate_pct":     last(r"Win Rate: ([\d.]+)%"),
        "sharpe":           last(r"Sharpe Ratio: ([\d.\-]+)"),
        "total_trades":     last(r"Total Trades: (\d+)"),
        "total_pnl":        last(r"Total P&L: \$([\d,.\-]+)"),
        # Per-trade aggregates (printed by trade_simulator.py:2861-2862 and
        # scripts/lite_simulator.py:341-342). Used to compute trade-level PF
        # below — bucket-level PF undercounts losses for strategies that
        # close via VMA/Aroon (Limit Orders bucket commingles wins+losses).
        "avg_win":          last(r"Average Win: \$([\d,.\-]+)"),
        "avg_loss":         last(r"Average Loss: \$(-?[\d,.]+)"),
    }

    # Per-type pnl groups (count, vol, pnl) — kept for diagnostics
    def last_group(pat):
        m = list(re.finditer(pat, text))
        return m[-1].groups() if m else None

    types = {
        "stop_losses":         last_group(r"Stop Losses: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)"),
        "take_profits":        last_group(r"Take Profits: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)"),
        "timeouts":            last_group(r"Timeout Closes: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)"),
        "limit_orders":        last_group(r"Limit Orders: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)"),
        "trend_limit":         last_group(r"Trend Limit Orders: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)"),
        "trend_trigger_close": last_group(r"Trend Trigger Close: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)"),
    }

    # ---- Bucket-level PF (kept for diagnostics, NOT used as primary) ----
    bucket_profit = 0.0; bucket_loss = 0.0
    for v in types.values():
        if not v:
            continue
        try:
            pnl = float(v[2].replace(",", ""))
            if pnl > 0: bucket_profit += pnl
            elif pnl < 0: bucket_loss += pnl
        except Exception:
            pass

    if bucket_loss < 0:
        bucket_pf = bucket_profit / abs(bucket_loss)
    elif bucket_profit > 0:
        bucket_pf = float("inf")
    else:
        bucket_pf = 0.0

    def ftry(s):
        try: return float(s.replace(",", ""))
        except Exception: return None

    # ---- Trade-level PF (PRIMARY) ----
    # Reconstruct winning/losing trade counts from total_trades × win_rate.
    # PF = gross_profit / |gross_loss| where:
    #     gross_profit = avg_win × winning_trades
    #     gross_loss   = avg_loss × losing_trades   (avg_loss is signed negative)
    #
    # Why this matters: the bucket-level PF above sums signed PnL per category
    # (Stop Losses / Take Profits / Limit Orders / ...) and treats each bucket
    # net as either profit or loss. For strategies that close via VMA/Aroon,
    # all closures land in the Limit Orders bucket — wins and losses commingle,
    # the bucket net is positive, gross_loss = $0 → bucket_pf = +inf even when
    # 80% of individual trades are losers. Trade-level PF avoids this.
    avg_win   = ftry(finals["avg_win"])
    avg_loss  = ftry(finals["avg_loss"])  # signed negative
    n_total   = int(finals["total_trades"]) if finals["total_trades"] else 0
    win_pct   = ftry(finals["win_rate_pct"])
    pf = bucket_pf  # fallback if any per-trade field is missing
    n_win = n_loss = None
    gross_profit = gross_loss = None
    if avg_win is not None and avg_loss is not None and n_total > 0 and win_pct is not None:
        n_win = round(n_total * win_pct / 100.0)
        n_loss = n_total - n_win
        gross_profit = avg_win * n_win
        gross_loss   = abs(avg_loss * n_loss)
        if gross_loss > 0:
            pf = gross_profit / gross_loss
        elif gross_profit > 0:
            pf = float("inf")
        else:
            pf = 0.0

    metrics = {
        "starting_balance": ftry(finals["starting_balance"]),
        "final_balance":    ftry(finals["final_balance"]),
        "max_drawdown_pct": ftry(finals["max_drawdown_pct"]),
        "win_rate_pct":     win_pct,
        "sharpe":           ftry(finals["sharpe"]),
        "total_trades":     n_total if n_total > 0 else None,
        "total_pnl":        ftry(finals["total_pnl"]),
        "avg_win":          avg_win,
        "avg_loss":         avg_loss,
        "winning_trades":   n_win,
        "losing_trades":    n_loss,
        "gross_profit":     gross_profit,
        "gross_loss":       gross_loss,
        "profit_factor":    pf,            # trade-level — used by gate/score
        "bucket_profit_factor": bucket_pf, # diagnostic
    }

    # Errors
    errs = re.findall(
        r"(?m)^(Traceback \(most recent call last\):.*$|"
        r"^[A-Z][a-zA-Z]*Error:.*$|^FileNotFoundError:.*$|^KeyError:.*$|^ValueError:.*$|^RuntimeError:.*$)",
        text)
    metrics["errors"] = errs[:5]

    return metrics


def compute_score(m: dict) -> float:
    """Pure Calmar score: return per unit of max drawdown.

        score = (return_ratio - 1) / max_dd

    where return_ratio = final_balance / starting_balance and max_dd is
    max_drawdown_pct / 100, floored at 0.5% to avoid divide-by-near-zero.

    No n_factor, no pf_bonus, no caps. The user explicitly asked for
    Calmar-only ranking after observing that the old composite score
    (calmar × n_factor × pf_bonus) penalised genuinely high-Calmar configs
    (444 trades capped at 200) and let the random→coarse gate exit on the
    first marginally-profitable trial — coarse then refined local minima
    instead of finding global optima.

    Edge cases:
      - missing/zero starting_balance -> 0
      - dd <= 0 (no drawdown recorded yet) -> dd floored at 0.5%
      - return_ratio < 1 (losing strategy) -> negative score (worse than 0)

    Trade-count guarding: removed by request. If a strategy's Calmar is
    high but n_trades is small, that's a `total_trades` filter problem
    elsewhere — not a scoring problem. The promotion gate is now Calmar-
    based, see schema.scoring.phase_promotion_calmar.
    """
    fb = m.get("final_balance") or 0.0
    sb = m.get("starting_balance") or 100_000.0
    if sb <= 0:
        return 0.0
    return_ratio = fb / sb  # 1.0 = breakeven, 2.15 = +115%

    dd = m.get("max_drawdown_pct") or 0.0
    dd = max(dd / 100.0, 0.005)  # floor at 0.5% to avoid divide-by-near-zero

    return (return_ratio - 1.0) / dd


# ---------------------------------------------------------------------------
# Checkpoint extraction (from sim log)
# ---------------------------------------------------------------------------

CHECKPOINT_PCTS = [5, 10, 15, 20, 25, 30]


def extract_checkpoints(log_path: Path) -> dict:
    """For each checkpoint % in CHECKPOINT_PCTS, find the last `Bal X.XX` and
    `i N` (candle_index) before that progress line."""
    text = log_path.read_text(errors="replace")
    lines = text.splitlines()

    # First find line numbers where each "Progress: P%" appears
    progress_re = re.compile(r"^Progress: ([\d.]+)%$")
    bal_re = re.compile(r"Bal ([\d.]+)")
    dt_re = re.compile(r"Dt (\d{4}-\d{2}-\d{2} \d{2}:\d{2})")

    # Track the most recent balance & sim time before each progress line
    cp = {}
    last_bal = None
    last_dt = None
    progress_idx = {pct: None for pct in CHECKPOINT_PCTS}

    for ln in lines:
        bm = bal_re.search(ln)
        if bm:
            try: last_bal = float(bm.group(1))
            except: pass
        dm = dt_re.search(ln)
        if dm:
            last_dt = dm.group(1)
        pm = progress_re.match(ln.strip())
        if pm:
            try:
                pct = int(float(pm.group(1)))
            except:
                continue
            if pct in CHECKPOINT_PCTS and progress_idx[pct] is None:
                progress_idx[pct] = True
                cp[str(pct)] = {"balance": last_bal, "sim_time": last_dt}

    return cp


def sim_days_elapsed(log_path: Path) -> int:
    """Number of simulated days between first 'Dt …' and last 'Dt …' in log."""
    text = log_path.read_text(errors="replace")
    dts = re.findall(r"Dt (\d{4}-\d{2}-\d{2} \d{2}:\d{2})", text)
    if len(dts) < 2:
        return 0
    a = dt.datetime.strptime(dts[0], "%Y-%m-%d %H:%M")
    b = dt.datetime.strptime(dts[-1], "%Y-%m-%d %H:%M")
    return int((b - a).total_seconds() / 86400)


def current_progress_pct(log_path: Path) -> Optional[float]:
    text = log_path.read_text(errors="replace")
    matches = re.findall(r"^Progress: ([\d.]+)%$", text, re.MULTILINE)
    if not matches:
        return None
    try:
        return float(matches[-1])
    except Exception:
        return None


def current_balance(log_path: Path) -> Optional[float]:
    text = log_path.read_text(errors="replace")
    matches = re.findall(r"Bal ([\d.]+)", text)
    if not matches:
        return None
    try:
        return float(matches[-1])
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Config mutation
# ---------------------------------------------------------------------------

def get_param(cfg: configparser.ConfigParser, name: str) -> str:
    return cfg["SETTINGS"].get(name, "")


def set_param(cfg: configparser.ConfigParser, name: str, value: Any) -> None:
    cfg["SETTINGS"][name] = str(value)


def is_frozen(name: str, schema: dict) -> bool:
    return name in schema["frozen"]["params"]


def apply_step_continuous(cfg: configparser.ConfigParser, schema_entry: dict, mode: str, sign: int) -> bool:
    """Apply a coarse or fine step to a continuous param. Return True if applied."""
    name = schema_entry["name"]
    cur_str = get_param(cfg, name)
    if not cur_str:
        return False
    try:
        cur = float(cur_str)
    except Exception:
        return False

    kind = schema_entry["kind"]
    lo = schema_entry["min"]
    hi = schema_entry["max"]

    if kind == "int":
        step_key = "coarse_step" if mode == "coarse" else "fine_step"
        step = int(schema_entry[step_key])
        new = int(cur) + sign * step
    else:
        pct_key = "coarse_pct" if mode == "coarse" else "fine_pct"
        pct = float(schema_entry[pct_key])
        new = cur * (1.0 + sign * pct)

    new = max(lo, min(hi, new))
    if kind == "int":
        new = int(round(new))

    if abs(new - cur) < 1e-9:
        return False

    set_param(cfg, name, new if kind == "int" else round(new, 4))
    return True


def random_value(schema_entry: dict) -> Any:
    kind = schema_entry["kind"]
    lo, hi = schema_entry["min"], schema_entry["max"]
    if kind == "int":
        return random.randint(int(lo), int(hi))
    else:
        return round(random.uniform(lo, hi), 4)


# ---------------------------------------------------------------------------
# Trial running
# ---------------------------------------------------------------------------

@dataclass
class TrialResult:
    iter_id: int
    phase: str
    param: str
    config_path: str
    log_path: str
    status: str  # done | aborted | failed
    metrics: dict
    score: float
    checkpoints: dict
    started_at: str
    ended_at: str


def cleanup_sim_state() -> None:
    if SIM_STATE_DIR.exists():
        try:
            shutil.rmtree(SIM_STATE_DIR)
        except Exception as e:
            log(f"warning: cleanup_sim_state failed: {e}")


def run_trial(cfg_path: Path, iter_id: int, phase: str, param: str,
              best_checkpoints: dict, poll_seconds: int = 60,
              max_trial_minutes: int = 1440) -> TrialResult:
    """Launch trade_simulator on cfg, monitor, abort if underperforming."""
    log(f"[trial #{iter_id}] phase={phase} param={param} cfg={cfg_path.name} starting...")

    cleanup_sim_state()

    rel_cfg = cfg_path.relative_to(PROJECT_ROOT) if cfg_path.is_relative_to(PROJECT_ROOT) else cfg_path
    start_sh = RUN_SIM_SCRIPTS / "start_sim.sh"
    stop_sh = RUN_SIM_SCRIPTS / "stop_sim.sh"

    # Build env that propagates the active session name to start/stop scripts
    # so they read/write .sim_state_<session>/ instead of .sim_state/.
    sub_env = os.environ.copy()
    if TUNE_SESSION:
        sub_env["TUNE_SESSION"] = TUNE_SESSION

    # Detect strategy from config. lite_simulator only populates
    # timestamp + current_price in PredictionResult — leaves resistance/
    # support/bb_*/atr_* as None defaults. That breaks any strategy that
    # reads those fields (Classic / OrderWebCounter / POC / EMA — see
    # scripts/lite_simulator.py docstring). For non-FFT strategies we
    # MUST run trade_simulator (--full) so prediction_module produces
    # full PredictionResult. Override with TUNE_FORCE_LITE=1 to keep lite
    # behavior (e.g. when tuning FFT only).
    _cfg_parser = configparser.ConfigParser()
    _cfg_parser.read(cfg_path)
    _strategy = (_cfg_parser["SETTINGS"].get("STRATEGY", "FFT") if _cfg_parser.has_section("SETTINGS") else "FFT").strip().upper()
    _force_lite = os.environ.get("TUNE_FORCE_LITE") == "1"
    _use_full = (_strategy != "FFT") and not _force_lite

    start_argv = ["bash", str(start_sh)]
    if _use_full:
        start_argv.append("--full")
    start_argv.append(str(rel_cfg))
    log(f"  start_sim mode: {'trade_simulator (--full)' if _use_full else 'lite_simulator'}  strategy={_strategy}")

    # Start
    proc = subprocess.run(
        start_argv,
        cwd=PROJECT_ROOT,
        capture_output=True, text=True,
        env=sub_env,
    )
    if proc.returncode != 0:
        log(f"  start_sim.sh failed: {proc.stderr.strip()[:200]}")
        return TrialResult(iter_id, phase, param, str(cfg_path), "",
                           "failed", {}, 0.0, {},
                           dt.datetime.utcnow().isoformat() + "Z",
                           dt.datetime.utcnow().isoformat() + "Z")

    # Read sim log path
    log_path_file = SIM_STATE_DIR / "log_path"
    if not log_path_file.exists():
        log(f"  .sim_state/log_path missing; aborting trial")
        return TrialResult(iter_id, phase, param, str(cfg_path), "",
                           "failed", {}, 0.0, {},
                           dt.datetime.utcnow().isoformat() + "Z",
                           dt.datetime.utcnow().isoformat() + "Z")
    sim_log = Path((SIM_STATE_DIR / "log_path").read_text().strip())
    pid_file = SIM_STATE_DIR / "sim_pid"

    started = dt.datetime.utcnow()
    aborted = False
    abort_reason = ""

    while True:
        time.sleep(poll_seconds)

        # Process alive?
        try:
            pid = int(pid_file.read_text().strip())
            os.kill(pid, 0)
            alive = True
        except Exception:
            alive = False

        if not alive:
            break

        # Wall-clock guard
        elapsed_min = (dt.datetime.utcnow() - started).total_seconds() / 60
        if elapsed_min > max_trial_minutes:
            abort_reason = f"wall_clock_exceeded ({elapsed_min:.0f}m > {max_trial_minutes}m)"
            log(f"  abort: {abort_reason}")
            subprocess.run(["bash", str(stop_sh)], cwd=PROJECT_ROOT, env=sub_env)
            aborted = True
            break

        # Progress-based abort
        if not sim_log.exists():
            continue
        cur_pct = current_progress_pct(sim_log)
        if cur_pct is None:
            continue
        days = sim_days_elapsed(sim_log)
        if days < 90:
            continue  # warmup floor

        # Random-phase: kill probes that are still underwater after 4 months.
        # Random phase has no best.checkpoints to compare against, so without
        # this rule a doomed combo runs for 30+ minutes before we know.
        if phase == "random" and days >= RANDOM_UNDERWATER_DAYS:
            cur_bal = current_balance(sim_log)
            # honest-sim 2026-06-20: break-even floor (< start) at 180d (6mo). User:
            # a model that isn't in profit after half a year has no edge -> cull it.
            # A real winner is profitable by ~6mo; non-winners die fast.
            _uw_floor = START_BALANCE_DEFAULT * RANDOM_UNDERWATER_FRAC
            if cur_bal is not None and cur_bal < _uw_floor:
                abort_reason = (
                    f"random_underwater (bal=${cur_bal:.0f} < "
                    f"floor=${_uw_floor:.0f} [{RANDOM_UNDERWATER_FRAC:.2f}*start] after {days}d)"
                )
                log(f"  abort: {abort_reason}")
                subprocess.run(["bash", str(stop_sh)], cwd=PROJECT_ROOT, env=sub_env)
                aborted = True
                break

        # Check abort thresholds (perf-abort vs best checkpoint). Disabled when
        # PERF_ABORT_FRAC <= 0 (budget stops only — experiment trend_v1).
        for abort_pct in (20, 25, 30):
            if PERF_ABORT_FRAC > 0 and cur_pct >= abort_pct and best_checkpoints:
                key = str(abort_pct)
                if key in best_checkpoints and best_checkpoints[key].get("balance"):
                    cur_bal = current_balance(sim_log)
                    if cur_bal is None:
                        continue
                    threshold = float(best_checkpoints[key]["balance"]) * PERF_ABORT_FRAC  # honest-sim 2026-06-19: 0.90 legacy; now env-overridable (PERF_ABORT_FRAC)
                    if cur_bal < threshold:
                        abort_reason = f"underperform@{abort_pct}% (bal=${cur_bal:.0f} < threshold=${threshold:.0f})"
                        log(f"  abort: {abort_reason}")
                        subprocess.run(["bash", str(stop_sh)], cwd=PROJECT_ROOT, env=sub_env)
                        aborted = True
                        break
        if aborted:
            break

    ended = dt.datetime.utcnow()

    # Parse final metrics
    metrics = parse_log_metrics(sim_log) if sim_log.exists() else {}
    score = 0.0 if aborted else compute_score(metrics)
    checkpoints = extract_checkpoints(sim_log) if sim_log.exists() else {}

    status = "aborted" if aborted else ("failed" if metrics.get("errors") else "done")

    log(f"  [trial #{iter_id}] {status}: score={score:.3f} "
        f"final=${metrics.get('final_balance')} dd={metrics.get('max_drawdown_pct')}% "
        f"trades={metrics.get('total_trades')} reason={abort_reason or '-'}")

    return TrialResult(
        iter_id=iter_id, phase=phase, param=param,
        config_path=str(cfg_path), log_path=str(sim_log),
        status=status, metrics=metrics, score=score,
        checkpoints=checkpoints,
        started_at=started.isoformat() + "Z",
        ended_at=ended.isoformat() + "Z",
    )


# ---------------------------------------------------------------------------
# Phase machine: propose next config
# ---------------------------------------------------------------------------

def cfg_from_dict(d: dict) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.optionxform = str
    for section, kv in d.items():
        cfg[section] = {k: str(v) for k, v in kv.items()}
    return cfg


def cfg_to_dict(cfg: configparser.ConfigParser) -> dict:
    return {section: dict(cfg[section]) for section in cfg.sections()}


def normalize_sum_to_one_groups(cfg: configparser.ConfigParser, schema: dict) -> None:
    """Ренормирует объявленные в schema['constraints']['sum_to_one'] группы к Sum==1.0.
    Веса ТФ — симплекс: рантайм делит сигнал на Sum(weights), масштаб вырожден.
    Идемпотентно для уже-сумма-1 группы (с точностью до 4 знаков)."""
    groups = (schema.get("constraints") or {}).get("sum_to_one") or []
    if "SETTINGS" not in cfg:
        return
    for group in groups:
        members = [m for m in group if m in cfg["SETTINGS"]]
        if len(members) < 2:
            continue
        vals = [float(cfg["SETTINGS"][m]) for m in members]
        total = sum(vals)
        if total <= 0:
            continue
        norm = [round(v / total, 4) for v in vals]
        imax = max(range(len(norm)), key=lambda i: norm[i])           # остаток округления
        norm[imax] = round(norm[imax] + (1.0 - sum(norm)), 4)         # -> ровно Sum==1
        for m, v in zip(members, norm):
            cfg["SETTINGS"][m] = str(v)


def propose_random(template_dict: dict, schema: dict) -> tuple[configparser.ConfigParser, str]:
    cfg = cfg_from_dict(template_dict)
    # Randomise all TUNABLE-continuous
    for entry in schema["tunable"]:
        if entry["name"] not in cfg["SETTINGS"]:
            continue
        cfg["SETTINGS"][entry["name"]] = str(random_value(entry))
    # Random choice
    for entry in schema["tunable_choice"]:
        if entry["name"] not in cfg["SETTINGS"]:
            continue
        cfg["SETTINGS"][entry["name"]] = random.choice(entry["options"])
    # Random binary (50/50)
    for entry in schema["tunable_binary"]:
        if entry["name"] not in cfg["SETTINGS"]:
            continue
        cfg["SETTINGS"][entry["name"]] = str(random.randint(0, 1))
    normalize_sum_to_one_groups(cfg, schema)
    return cfg, "RANDOM"


def propose_step(best_dict: dict, schema: dict, param_idx: int, mode: str,
                 sign: int) -> tuple[Optional[configparser.ConfigParser], str]:
    """One step on tunable-continuous param at param_idx."""
    tunable = schema["tunable"]
    if param_idx >= len(tunable):
        return None, ""
    entry = tunable[param_idx]
    cfg = cfg_from_dict(best_dict)
    if not apply_step_continuous(cfg, entry, mode, sign):
        return None, entry["name"]
    normalize_sum_to_one_groups(cfg, schema)
    return cfg, entry["name"]


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def collect_cross_seeds(self_session: str = "") -> list:
    """Scan all tuning_state_*/ dirs (excluding self) for best configs that
    pass the promotion gate (PF>1 AND Calmar>5). Returns a list of dicts:
        [{"source": "tuning_state_btc/", "config": {SETTINGS: {...}},
          "best_score": ..., "best_pf": ..., "iter_id": ...}, ...]

    Used at init time to seed a NEW coin's tuning with already-validated
    configs from OTHER coins. The premise: if a config passes the gate on
    coin X, there's a chance it also works on coin Y — saves random budget.
    """
    schema = load_schema()
    promo_pf     = schema["scoring"].get("phase_promotion_pf", 1.0)
    promo_calmar = schema["scoring"].get("phase_promotion_calmar", 5.0)

    seeds = []
    self_dir = STATE_DIR.name  # e.g. "tuning_state_btc" if --session btc
    for d in sorted(PROJECT_ROOT.iterdir()):
        if not d.is_dir():
            continue
        # Match both active sessions ("tuning_state_btc/") and archives
        # ("tuning_state_btc_archive_TS/", "tuning_state_btc_pre_calmar_TS/" etc).
        # We accept any "tuning_state*" dir except our own active state.
        if not d.name.startswith("tuning_state"):
            continue
        if d.name == self_dir:
            continue
        sf = d / "state.json"
        if not sf.exists():
            continue
        try:
            st = json.loads(sf.read_text())
        except Exception:
            continue
        # Migrate legacy peer state in-memory (don't write back — not our state)
        _migrate_state_if_needed(st)
        best = st.get("best") or {}
        m = best.get("metrics") or {}
        pf = m.get("profit_factor")
        score = best.get("score")
        cfg_dict = best.get("config_dict")
        if not (pf is not None and pf > promo_pf
                and score is not None and score > promo_calmar
                and cfg_dict):
            continue
        seeds.append({
            "source": d.name,
            "iter_id": best.get("iter_id"),
            "best_score": score,
            "best_pf": pf,
            "best_final_balance": m.get("final_balance"),
            "config": cfg_dict,
        })

    # Sort best-first by score (Calmar) — try the strongest seed first
    seeds.sort(key=lambda s: s["best_score"], reverse=True)
    return seeds


def overlay_session_identity(seed_settings: dict, current_settings: dict) -> dict:
    """Merge a foreign session's settings with the CURRENT session's data
    paths. Strategy params (FFT_*, AROON_*, BB_*, ...) come from the foreign
    seed; identity params (COIN, SEC_CANDLES, COMPUTE_CANDLES, ENV) come
    from the current session's template.

    Without this, running BTC's best config in a SATS session would still
    point at BTC CSVs and misreport everything.
    """
    out = dict(seed_settings)  # shallow copy of foreign params
    # Identity / data-source params — always taken from current template
    identity_keys = ("COIN", "ENV", "SEC_CANDLES", "COMPUTE_CANDLES")
    for k in identity_keys:
        if k in current_settings:
            out[k] = current_settings[k]
    return out


def cmd_init(args: argparse.Namespace) -> int:
    if STATE_FILE.exists():
        print(f"ERROR: tuning_state already exists at {STATE_FILE}. Use 'reset' first.", file=sys.stderr)
        return 1

    template_path = (PROJECT_ROOT / args.template).resolve()
    if not template_path.exists():
        print(f"ERROR: template not found: {template_path}", file=sys.stderr)
        return 1

    schema = load_schema()
    cfg = read_template(template_path)

    # Validate that all FROZEN keys exist in template — we shouldn't accidentally introduce them
    for fp in schema["frozen"]["params"]:
        if fp not in cfg["SETTINGS"]:
            print(f"WARN: FROZEN param '{fp}' missing from template — will not enforce.")

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    CONFIGS_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    # Cross-seed: try other coins' best configs FIRST before random sampling.
    # Disabled with --no-cross-seeds. If queue non-empty, phase starts as
    # "cross_seed"; otherwise "random" as before.
    cross_seeds = []
    if not args.no_cross_seeds:
        cross_seeds = collect_cross_seeds()
        if cross_seeds:
            log(f"init: collected {len(cross_seeds)} cross-coin seeds:")
            for s in cross_seeds:
                log(f"  {s['source']} iter_{s['iter_id']}: "
                    f"score={s['best_score']:.2f} pf={s['best_pf']:.2f} "
                    f"final=${s['best_final_balance']}")

    initial_phase = "cross_seed" if cross_seeds else "random"

    state = {
        "version": 1,
        "created_at": dt.datetime.utcnow().isoformat() + "Z",
        "template_path": str(template_path.relative_to(PROJECT_ROOT) if template_path.is_relative_to(PROJECT_ROOT) else template_path),
        "template_dict": cfg_to_dict(cfg),
        "phase": initial_phase,
        "phase_state": {
            "random_attempts": 0,
            "coarse_param_idx": 0,
            "fine_param_idx": 0,
            "cross_seed_queue": cross_seeds,  # popped one at a time during run
            "cross_seed_done": [],            # log of attempted seeds
        },
        "best": None,
        "history": [],
    }

    STATE_FILE.write_text(json.dumps(state, indent=2, default=str))
    log(f"init: state created at {STATE_FILE} from template {template_path.name} "
        f"(initial_phase={initial_phase})")
    print(f"OK. Phase={initial_phase}, cross_seeds={len(cross_seeds)}.")
    print(f"Next: python {Path(__file__).relative_to(PROJECT_ROOT)} --session ... run")
    return 0


def cmd_seed_from_archive(args: argparse.Namespace) -> int:
    """Warm-start: import an archived run's best as the current best, skip
    random phase, jump straight to coarse refinement.

    Reads the source archive's state.json, finds the best entry, re-parses
    its log under the CURRENT parse_log_metrics + compute_score (so old
    broken-PF or pre-Calmar scores get refreshed), and writes a new state
    with that entry as `best`, history = [that entry], phase = "coarse".

    Use when you already have a good config from a previous tuning round
    and want to refine FROM it — instead of `init --template` which seeds
    only the template values for fresh random sampling.
    """
    if STATE_FILE.exists():
        print(f"ERROR: tuning_state already exists at {STATE_FILE}. Use 'reset' first.",
              file=sys.stderr)
        return 1

    src = (PROJECT_ROOT / args.from_archive).resolve()
    if not src.is_dir():
        print(f"ERROR: archive dir not found: {src}", file=sys.stderr)
        return 1
    src_state = src / "state.json"
    if not src_state.exists():
        print(f"ERROR: state.json not found in archive: {src_state}", file=sys.stderr)
        return 1

    archive = json.loads(src_state.read_text())

    # Find the best entry. Preference: state.best.iter_id; fallback: max
    # score among history entries with status=done.
    best_iter_id = None
    if archive.get("best"):
        best_iter_id = archive["best"].get("iter_id")

    candidate = None
    if best_iter_id is not None:
        for h in archive.get("history", []):
            if h.get("iter_id") == best_iter_id:
                candidate = h
                break
    if candidate is None:
        done = [h for h in archive.get("history", []) if h.get("status") == "done"]
        if not done:
            print(f"ERROR: no done trials in archive history. Cannot seed.",
                  file=sys.stderr)
            return 1
        candidate = max(done, key=lambda h: h.get("score") or 0.0)

    log_path_str = candidate.get("log_path")
    if not log_path_str:
        print(f"ERROR: best trial has no log_path; cannot re-evaluate metrics.",
              file=sys.stderr)
        return 1
    log_path = Path(log_path_str)
    if not log_path.is_absolute():
        log_path = PROJECT_ROOT / log_path
    if not log_path.exists():
        print(f"ERROR: best trial log not found: {log_path}", file=sys.stderr)
        return 1

    # Re-evaluate under current parser + scoring
    new_metrics = parse_log_metrics(log_path)
    if new_metrics.get("errors"):
        print(f"WARN: trial log contains tracebacks; metrics may be partial.")
    new_score = compute_score(new_metrics)

    # Locate template config for the seed: prefer explicit --config, else
    # use the candidate's saved config_path (may be in archive dir), else
    # fall back to archive's template_path.
    if args.config:
        cfg_path = (PROJECT_ROOT / args.config).resolve()
    elif candidate.get("config_path"):
        cfg_path = Path(candidate["config_path"])
        if not cfg_path.is_absolute():
            cfg_path = PROJECT_ROOT / cfg_path
        if not cfg_path.exists():
            # try inside archive
            alt = src / "configs" / Path(candidate["config_path"]).name
            if alt.exists():
                cfg_path = alt
    else:
        cfg_path = (PROJECT_ROOT / archive.get("template_path", "config_fft.ini")).resolve()

    if not cfg_path.exists():
        print(f"ERROR: seed config not found: {cfg_path}", file=sys.stderr)
        return 1

    cfg = read_template(cfg_path)
    seed_dict = cfg_to_dict(cfg)

    schema = load_schema()
    for fp in schema["frozen"]["params"]:
        if fp not in cfg["SETTINGS"]:
            print(f"WARN: FROZEN param '{fp}' missing from seed config")

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    CONFIGS_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    seed_entry = {
        "iter_id": 0,
        "phase": "seed",
        "param": "ARCHIVE_IMPORT",
        "status": "done",
        "score": new_score,
        "metrics": new_metrics,
        "config_path": str(cfg_path),
        "log_path": str(log_path),
        "started_at": candidate.get("started_at"),
        "ended_at":   candidate.get("ended_at"),
    }

    state = {
        "version": 1,
        "created_at": dt.datetime.utcnow().isoformat() + "Z",
        "template_path": str(cfg_path.relative_to(PROJECT_ROOT) if cfg_path.is_relative_to(PROJECT_ROOT) else cfg_path),
        "template_dict": seed_dict,
        # Skip random — go straight to coarse refinement around the seed
        "phase": "coarse",
        "phase_state": {
            "random_attempts": 0,
            "coarse_param_idx": 0,
            "fine_param_idx": 0,
        },
        "best": None,  # populated immediately below via _set_best
        "history": [seed_entry],
        "seeded_from": str(src.relative_to(PROJECT_ROOT) if src.is_relative_to(PROJECT_ROOT) else src),
    }
    # Checkpoints arm the progress-based early abort for subsequent trials.
    # Archived candidates often lack them — recover from the trial log (it is
    # guaranteed to exist here: metrics above were parsed from it).
    seed_checkpoints = candidate.get("checkpoints") or {}
    if not seed_checkpoints:
        seed_checkpoints = extract_checkpoints(log_path)
        if seed_checkpoints:
            log(f"seed-from-archive: checkpoints recovered from log: {sorted(seed_checkpoints)}")
    if not seed_checkpoints:
        print("WARNING: seed has NO checkpoints — progress-based early abort is "
              "DISARMED until a trial beats the seed. Backfill via "
              "`tuner.py --session <name> backfill-checkpoints --from-log <sim log>`.")
    _set_best(state,
              iter_id=0,
              score=new_score,
              metrics=new_metrics,
              config_dict=seed_dict,
              checkpoints=seed_checkpoints,
              config_path=str(cfg_path),
              promotion_reason="seed_from_archive")

    STATE_FILE.write_text(json.dumps(state, indent=2, default=str))
    # Also save best_config.ini for easy inspection
    BEST_CONFIG.write_text(cfg_path.read_text())

    log(f"seed-from-archive: imported best from {src.name} "
        f"(iter_id={candidate.get('iter_id')} → seeded as iter_id=0)")
    print(f"OK. Seeded state at {STATE_FILE}")
    print(f"  source archive: {src}")
    print(f"  re-evaluated metrics: PF={new_metrics.get('profit_factor')}, "
          f"score={new_score:.3f} (Calmar)")
    print(f"  config: {cfg_path}")
    print(f"  phase=coarse — `tuner.py run` will refine from this seed")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    if not STATE_FILE.exists():
        print("No tuning state. Run 'init' first.")
        return 1
    s = _load_state()
    print("=" * 60)
    print(f"tuning_state at {STATE_FILE}")
    print(f"created:  {s['created_at']}")
    print(f"template: {s['template_path']}")
    print(f"phase:    {s['phase']}")
    print(f"history:  {len(s['history'])} trials")
    if s["best"]:
        b = s["best"]
        m = b.get("metrics", {})
        print(f"\nbest score:    {b['score']:.3f}")
        print(f"best metrics:")
        print(f"  final balance:  ${m.get('final_balance')}")
        print(f"  max drawdown:   {m.get('max_drawdown_pct')}%")
        print(f"  win rate:       {m.get('win_rate_pct')}%")
        print(f"  total trades:   {m.get('total_trades')}")
        print(f"  profit factor:  {m.get('profit_factor')}")
        cp = b.get("checkpoints", {})
        if cp:
            print(f"\ncheckpoints:")
            for pct in CHECKPOINT_PCTS:
                k = str(pct)
                if k in cp:
                    print(f"  {pct:>2}%: bal=${cp[k].get('balance')}  sim_time={cp[k].get('sim_time')}")
        # Parameter diff vs template
        bcfg = b.get("config_dict", {}).get("SETTINGS", {})
        tcfg = s["template_dict"].get("SETTINGS", {})
        diff = {k: v for k, v in bcfg.items() if str(tcfg.get(k)) != str(v)}
        if diff:
            print(f"\nparameter diff vs template ({len(diff)} changes):")
            for k, v in sorted(diff.items()):
                print(f"  {k}: {tcfg.get(k)}  →  {v}")
    else:
        print(f"\nNo best yet (still in {s['phase']} phase).")

    last = s["history"][-1] if s["history"] else None
    if last:
        print(f"\nlast trial: #{last['iter_id']} ({last['phase']}/{last['param']})")
        print(f"  status: {last['status']}  score: {last['score']:.3f}")
    return 0


def cmd_best(args: argparse.Namespace) -> int:
    if not STATE_FILE.exists() or not BEST_CONFIG.exists():
        print("No best config yet. Run 'init' then 'run'.")
        return 1
    print(BEST_CONFIG.read_text())
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    if not STATE_DIR.exists():
        print("Nothing to reset.")
        return 0
    if not args.force:
        ans = input(f"Wipe {STATE_DIR}? [y/N] ").strip().lower()
        if ans != "y":
            print("Cancelled.")
            return 0
    shutil.rmtree(STATE_DIR)
    print(f"Removed {STATE_DIR}.")
    return 0


def _find_completed_duplicate(state: dict, cfg_dict: dict):
    """Return the first 'done' history entry whose config equals cfg_dict.
    Sims are deterministic (same config + same cache/candles = same result),
    so a completed duplicate's score can be reused instead of re-running —
    e.g. after a mid-param C-c/resume, which restarts the param from sign -1.
    Older history entries lack config_dict — recover it from config_path."""
    for h in state.get("history", []):
        if h.get("status") != "done":
            continue
        hd = h.get("config_dict")
        if hd is None and h.get("config_path"):
            hp = Path(h["config_path"])
            if not hp.is_absolute():
                hp = PROJECT_ROOT / hp
            if hp.exists():
                try:
                    hd = cfg_to_dict(read_template(hp))
                except Exception:
                    hd = None
        if hd == cfg_dict:
            return h
    return None


def update_state_with_trial(state: dict, result: TrialResult,
                             cfg_dict: dict) -> bool:
    """Append trial to history, possibly update best. Returns True if new best."""
    state["history"].append({
        "iter_id": result.iter_id,
        "phase": result.phase,
        "param": result.param,
        "config_dict": cfg_dict,
        "status": result.status,
        "score": result.score,
        "metrics": result.metrics,
        "config_path": result.config_path,
        "log_path": result.log_path,
        "started_at": result.started_at,
        "ended_at": result.ended_at,
    })

    if result.status != "done":
        return False

    schema = load_schema()
    threshold = schema["scoring"]["improvement_threshold"]
    cur_best = state["best"]
    cur_best_score = cur_best["score"] if cur_best else 0.0

    # Calmar-style score already incorporates final_balance via return_ratio,
    # so a separate final_balance tiebreak is no longer needed (it would
    # actively contradict Calmar — e.g. +200%/50%dd vs +180%/30%dd: Calmar
    # picks the second, fb tiebreak the first). Strict-greater on Calmar is
    # the single canonical promotion criterion.
    score_better = result.score > cur_best_score * threshold

    if score_better:
        _set_best(state,
                  iter_id=result.iter_id,
                  score=result.score,
                  metrics=result.metrics,
                  config_dict=cfg_dict,
                  checkpoints=result.checkpoints,
                  config_path=result.config_path,
                  promotion_reason="calmar_score")
        # Save best config
        bcfg = cfg_from_dict(cfg_dict)
        write_config(bcfg, BEST_CONFIG)
        return True
    return False


def cmd_run(args: argparse.Namespace) -> int:
    if not STATE_FILE.exists():
        print("ERROR: tuning_state missing. Run 'init' first.", file=sys.stderr)
        return 1

    schema = load_schema()
    state = _load_state()

    started = time.time()
    iter_done = 0
    max_iters = args.max_iters
    # Budget applies ONLY when explicitly passed; default = unlimited
    # (phases random->coarse->fine->done bound the run by themselves).
    wall_clock_seconds = (args.wall_clock_hours * 3600
                          if args.wall_clock_hours else float("inf"))

    while True:
        if iter_done >= max_iters:
            log(f"max_iters {max_iters} reached, stopping run loop.")
            break
        if time.time() - started > wall_clock_seconds:
            log(f"wall-clock budget {args.wall_clock_hours}h exceeded, stopping.")
            break

        phase = state["phase"]
        if phase == "done":
            log("phase=done. Nothing more to do.")
            break

        iter_id = len(state["history"]) + 1

        if phase == "cross_seed":
            # Try other coins' best configs (collected at init time) on this
            # session's data. Each seed becomes one trial — full simulation
            # with overlay'd identity (COIN/SEC/COMPUTE from template).
            queue = state["phase_state"].get("cross_seed_queue", [])
            if not queue:
                # Queue exhausted. Cross_seed promotion gate is PF>1 only
                # (relaxed from PF>1 AND Calmar>5): a seed that's profitable
                # on the new coin even if Calmar is moderate (e.g. 2-4) is
                # still worth refining via coarse — too tight a gate at first
                # pass leaves us with no seed and forces full random fallback,
                # which defeats the purpose of cross_seed in the first place.
                schema_sc = schema["scoring"]
                promo_pf  = schema_sc.get("phase_promotion_pf", 1.0)
                bm  = (state["best"] or {}).get("metrics") or {}
                bp  = bm.get("profit_factor")
                bs  = (state["best"] or {}).get("score")
                if bp is not None and bp > promo_pf:
                    log(f"cross_seed→coarse: best from cross-seed pool passed PF gate "
                        f"(pf={bp:.3f}, calmar={bs})")
                    state["phase"] = "coarse"
                    state["phase_state"]["coarse_param_idx"] = 0
                else:
                    log("cross_seed exhausted, no seed reached PF>1. Falling through to random.")
                    state["phase"] = "random"
                _save(state)
                continue

            seed = queue.pop(0)
            log(f"cross_seed: trying {seed['source']} iter_{seed['iter_id']} "
                f"(orig score={seed['best_score']:.2f}, pf={seed['best_pf']:.2f})")

            # Build config: foreign seed strategy params + this session's
            # identity (COIN/CSV/ENV) + this session's [TELEGRAM]/[OKX] sections.
            #
            # IMPORTANT: must preserve ALL sections from current template, not
            # just [SETTINGS]. lite_simulator imports clients/okx.py which
            # reads config["TELEGRAM"]["TOKEN"] at import time — a config
            # missing [TELEGRAM] crashes with KeyError before any sim runs.
            tmpl = state["template_dict"]
            tmpl_settings = tmpl.get("SETTINGS", tmpl)
            seed_cfg = seed["config"]
            seed_settings = seed_cfg.get("SETTINGS", seed_cfg)
            merged_settings = overlay_session_identity(seed_settings, tmpl_settings)
            # Start from current template (keeps [TELEGRAM]/[OKX]/etc),
            # overwrite ONLY [SETTINGS] with merged strategy params.
            merged_dict = dict(tmpl)
            merged_dict["SETTINGS"] = merged_settings
            cfg = cfg_from_dict(merged_dict)
            param_name = f"CROSS_SEED_{seed['source']}_iter{seed['iter_id']}"

            cfg_path = CONFIGS_DIR / f"iter_{iter_id}_cross_seed_{seed['source']}.ini"
            write_config(cfg, cfg_path)
            result = run_trial(cfg_path, iter_id, "cross_seed", param_name, {},
                               poll_seconds=args.poll_seconds,
                               max_trial_minutes=args.max_trial_minutes)
            new_best = update_state_with_trial(state, result, cfg_to_dict(cfg))
            state["phase_state"].setdefault("cross_seed_done", []).append({
                "source": seed["source"],
                "iter_id": seed["iter_id"],
                "result_score": result.score,
                "result_status": result.status,
                "became_best": new_best,
            })
            iter_done += 1

            # Check gate after every seed: cross_seed promotion uses PF>1
            # ONLY (Calmar gate dropped — see queue-exhausted branch above
            # for rationale). If new best is profitable, jump to coarse and
            # drop the rest of the seed queue — refining around a working
            # seed beats trying more cross-coin imports.
            promo_pf  = schema["scoring"].get("phase_promotion_pf", 1.0)
            bm = (state["best"] or {}).get("metrics") or {}
            bp = bm.get("profit_factor")
            bs = (state["best"] or {}).get("score")
            pf_passes = bp is not None and bp > promo_pf
            if new_best and pf_passes:
                log(f"cross_seed→coarse: {seed['source']} PASSED PF gate on this coin "
                    f"(pf={bp:.3f}, calmar={bs}). Skipping remaining seeds + random.")
                state["phase"] = "coarse"
                state["phase_state"]["coarse_param_idx"] = 0
                # Drop remaining queue — we have a winner
                state["phase_state"]["cross_seed_queue"] = []
            _save(state)
            continue

        if phase == "random":
            cfg, label = propose_random(state["template_dict"], schema)
            param_name = "RANDOM"
        elif phase == "coarse":
            param_idx = state["phase_state"]["coarse_param_idx"]
            tunable = schema["tunable"]
            if param_idx >= len(tunable):
                log("coarse phase complete, advancing to fine.")
                state["phase"] = "fine"
                state["phase_state"]["fine_param_idx"] = 0
                _save(state)
                continue
            best_cfg = state["best"]["config_dict"]
            # Try -50%, -20%, +20%, +50%
            improved_in_param = False
            for sign, mode_step in [(-1, "coarse"), (+1, "coarse")]:
                cfg, param_name = propose_step(best_cfg, schema, param_idx, mode_step, sign)
                if cfg is None:
                    continue
                # Run a single trial
                cfg_path = CONFIGS_DIR / f"iter_{iter_id}_{phase}_{param_name}_{('m' if sign<0 else 'p')}.ini"
                write_config(cfg, cfg_path)
                dup = _find_completed_duplicate(state, cfg_to_dict(cfg))
                if dup is not None:
                    log(f"  skip duplicate of iter {dup['iter_id']} ({param_name}): "
                        f"score={dup.get('score', 0.0):.3f} reused, no re-run")
                    continue
                bcp = state["best"]["checkpoints"] if state["best"] else {}
                if not bcp:
                    log("WARNING: best.checkpoints EMPTY — progress-based early abort DISARMED for this trial")
                result = run_trial(cfg_path, iter_id, phase, param_name, bcp,
                                   poll_seconds=args.poll_seconds,
                                   max_trial_minutes=args.max_trial_minutes)
                new_best = update_state_with_trial(state, result, cfg_to_dict(cfg))
                _save(state)
                iter_id += 1
                iter_done += 1
                if new_best:
                    improved_in_param = True
                    # Continue same direction with one more step
                    log(f"  improvement found, extending direction sign={sign}")
                    for _ in range(3):  # at most 3 extensions
                        best_cfg = state["best"]["config_dict"]
                        cfg2, _ = propose_step(best_cfg, schema, param_idx, "coarse", sign)
                        if cfg2 is None: break
                        cfg_path2 = CONFIGS_DIR / f"iter_{iter_id}_{phase}_{param_name}_ext.ini"
                        write_config(cfg2, cfg_path2)
                        if _find_completed_duplicate(state, cfg_to_dict(cfg2)) is not None:
                            log(f"  extension duplicate — stop extending {param_name}")
                            break
                        r2 = run_trial(cfg_path2, iter_id, phase, param_name,
                                       state["best"]["checkpoints"],
                                       poll_seconds=args.poll_seconds,
                                       max_trial_minutes=args.max_trial_minutes)
                        nb = update_state_with_trial(state, r2, cfg_to_dict(cfg2))
                        _save(state)
                        iter_id += 1
                        iter_done += 1
                        if not nb: break
                    break  # next param after improvement
                if iter_done >= max_iters: break
                if time.time() - started > wall_clock_seconds: break
            state["phase_state"]["coarse_param_idx"] += 1
            _save(state)
            continue
        elif phase == "fine":
            param_idx = state["phase_state"]["fine_param_idx"]
            tunable = schema["tunable"]
            if param_idx >= len(tunable):
                log("fine phase complete; phase=done.")
                state["phase"] = "done"
                _save(state)
                continue
            best_cfg = state["best"]["config_dict"]
            for sign in (-1, +1):
                cfg, param_name = propose_step(best_cfg, schema, param_idx, "fine", sign)
                if cfg is None: continue
                cfg_path = CONFIGS_DIR / f"iter_{iter_id}_{phase}_{param_name}_{('m' if sign<0 else 'p')}.ini"
                write_config(cfg, cfg_path)
                dup = _find_completed_duplicate(state, cfg_to_dict(cfg))
                if dup is not None:
                    log(f"  skip duplicate of iter {dup['iter_id']} ({param_name}): "
                        f"score={dup.get('score', 0.0):.3f} reused, no re-run")
                    continue
                bcp = state["best"]["checkpoints"] if state["best"] else {}
                if not bcp:
                    log("WARNING: best.checkpoints EMPTY — progress-based early abort DISARMED for this trial")
                result = run_trial(cfg_path, iter_id, phase, param_name, bcp,
                                   poll_seconds=args.poll_seconds,
                                   max_trial_minutes=args.max_trial_minutes)
                update_state_with_trial(state, result, cfg_to_dict(cfg))
                _save(state)
                iter_id += 1
                iter_done += 1
                if iter_done >= max_iters: break
                if time.time() - started > wall_clock_seconds: break
            state["phase_state"]["fine_param_idx"] += 1
            _save(state)
            continue
        else:
            log(f"unknown phase: {phase}")
            break

        # RANDOM phase: just one trial per loop iteration
        if phase == "random":
            cfg_path = CONFIGS_DIR / f"iter_{iter_id}_random.ini"
            write_config(cfg, cfg_path)
            result = run_trial(cfg_path, iter_id, "random", "RANDOM", {},
                               poll_seconds=args.poll_seconds,
                               max_trial_minutes=args.max_trial_minutes)
            new_best = update_state_with_trial(state, result, cfg_to_dict(cfg))
            state["phase_state"]["random_attempts"] += 1

            # Random -> coarse gate: PF > phase_promotion_pf only (1.0 default).
            # Calmar gate dropped — both random and cross_seed are about
            # finding an entry point; quality work happens in coarse/fine
            # refinement. A barely-profitable seed (PF=1.1, Calmar=2) is
            # still a real foothold; coarse can climb from there. The
            # earlier Calmar>5 gate was too conservative — it kept random
            # spinning long after a working strategy had been found.
            # Calmar still RANKS trials (state.best is highest Calmar
            # among PF>1 trials), but doesn't gate the phase transition.
            promo_pf     = schema["scoring"].get("phase_promotion_pf", 1.0)
            best_metrics = (state["best"] or {}).get("metrics") or {}
            best_pf      = best_metrics.get("profit_factor")
            best_score   = (state["best"] or {}).get("score")
            pf_passes    = best_pf is not None and best_pf > promo_pf
            if new_best and pf_passes:
                calmar_str = f"{best_score:.3f}" if best_score is not None else "N/A"
                log(f"random→coarse: best.pf {best_pf:.3f} > {promo_pf} "
                    f"(calmar={calmar_str})")
                state["phase"] = "coarse"
                state["phase_state"]["coarse_param_idx"] = 0
            _save(state)
            iter_done += 1

    log("run loop exited.")
    return 0


# ---------------------------------------------------------------------------
# state.best access — single source of truth
# ---------------------------------------------------------------------------
#
# Two writers used to populate state.best with different key names:
#   update_state_with_trial  → "config_dict"   (canonical writer)
#   cmd_seed_from_archive    → "config"        (newer writer, mismatched)
# cmd_run readers expected "config_dict" → KeyError on first coarse trial
# after seed-from-archive. See task #70 for the structural fix.
#
# Going forward, ALL writes to state.best must go through _set_best(),
# which uses the canonical key "config_dict". _load_state() migrates any
# legacy state.json files written before this refactor.

def _set_best(state: dict, *, iter_id, score, metrics, config_dict,
              checkpoints=None, config_path=None,
              promotion_reason: str = "calmar_score") -> None:
    """Single writer for state.best. Uses canonical key 'config_dict'."""
    state["best"] = {
        "iter_id": iter_id,
        "score": score,
        "metrics": metrics,
        "checkpoints": checkpoints or {},
        "config_dict": config_dict,
        "config_path": config_path,
        "promotion_reason": promotion_reason,
    }


def _migrate_state_if_needed(state: dict) -> bool:
    """In-place migration of legacy state.json. Returns True if changed.

    Migrations applied:
      - state.best["config"] → state.best["config_dict"]  (legacy seed-from-archive)
    """
    changed = False
    best = state.get("best")
    if best and isinstance(best, dict):
        if "config" in best and "config_dict" not in best:
            best["config_dict"] = best.pop("config")
            changed = True
    return changed


def cmd_backfill_checkpoints(args) -> int:
    """Arm the early abort: set best.checkpoints from a sim log whose run is
    equivalent to the current best (e.g. a control re-run of the seed).
    Must be run while the tuner is STOPPED — it rewrites state.json."""
    state = _load_state()
    if not state.get("best"):
        print("ERROR: no best in state — nothing to backfill")
        return 1
    lp = Path(args.from_log)
    if not lp.is_absolute():
        lp = PROJECT_ROOT / lp
    if not lp.exists():
        print(f"ERROR: log not found: {lp}")
        return 1
    cps = extract_checkpoints(lp)
    if not cps:
        print("ERROR: no checkpoints extractable (log needs Progress/Bal lines past 20/25/30%)")
        return 1
    state["best"]["checkpoints"] = cps
    _save(state)
    print(f"OK: best.checkpoints set from {lp.name}: {json.dumps(cps)}")
    return 0


def _load_state() -> dict:
    """Read state.json + auto-migrate legacy field names. Persist on change."""
    state = json.loads(STATE_FILE.read_text())
    if _migrate_state_if_needed(state):
        log("state migrated: state.best.config → state.best.config_dict")
        STATE_FILE.write_text(json.dumps(state, indent=2, default=str))
    return state


def _save(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2))


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="FFTStrategy auto-tuner")
    # --session NAME namespaces state and sim-tracking dirs so multiple
    # tuners can run in parallel against the same project root. Default
    # (no session) preserves the legacy single-tenant layout.
    ap.add_argument("--session", default=os.environ.get("TUNE_SESSION", ""),
                    help="Namespace for tuning_state_<NAME>/ and .sim_state_<NAME>/. "
                         "Defaults to env TUNE_SESSION, or empty (legacy single-tenant).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialise tuning_state from template (FRESH start, random phase)")
    p_init.add_argument("--template", default="config_fft.ini")
    p_init.add_argument("--no-cross-seeds", action="store_true",
                        help="Skip the cross_seed phase even if other sessions' bests are available. "
                             "Use for the very first coin (no peers exist anyway) or when you "
                             "specifically want pure random exploration from scratch.")

    p_seed = sub.add_parser("seed-from-archive",
        help="Warm-start: import an archived run's best as new best, jump to coarse")
    p_seed.add_argument("--from-archive", required=True,
        help="Path to archived tuning_state_<session>_*/ dir to import best from")
    p_seed.add_argument("--config", default=None,
        help="Optional override config path (defaults to archive's best entry config)")

    p_run = sub.add_parser("run", help="Run tuning loop")
    p_run.add_argument("--max-iters", type=int, default=30)
    p_run.add_argument("--wall-clock-hours", type=float, default=None,
                       help="Total run budget in hours. Default: UNLIMITED — "
                            "budget is enforced only when explicitly passed.")
    p_run.add_argument("--poll-seconds", type=int, default=60)
    p_run.add_argument("--max-trial-minutes", type=int, default=1440,
                       help="Per-trial wall-clock cap (min). Default 1440 (24h): must exceed a full trial's runtime or winning trials get killed mid-run. 2y-1s trials run ~4-5h; size this to your data window.")

    p_bf = sub.add_parser("backfill-checkpoints",
                          help="Set state.best.checkpoints from a sim log of a run equivalent to current best (run while tuner is STOPPED)")
    p_bf.add_argument("--from-log", required=True)
    sub.add_parser("status", help="Compact status snapshot")
    sub.add_parser("best", help="Print best config to stdout")
    p_reset = sub.add_parser("reset", help="Wipe tuning_state/")
    p_reset.add_argument("--force", action="store_true")

    args = ap.parse_args()

    # Repoint module-level paths BEFORE any cmd_* runs so all I/O lands in
    # the session-suffixed dirs. No-op if --session is empty.
    apply_session(args.session)

    if args.cmd == "init":              return cmd_init(args)
    if args.cmd == "seed-from-archive": return cmd_seed_from_archive(args)
    if args.cmd == "run":               return cmd_run(args)
    if args.cmd == "backfill-checkpoints": return cmd_backfill_checkpoints(args)
    if args.cmd == "status": return cmd_status(args)
    if args.cmd == "best":   return cmd_best(args)
    if args.cmd == "reset":  return cmd_reset(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
