---
name: run-simulation
description: Run a trade_simulator.py backtest with progress monitoring, automatic abort on prolonged losses, and a structured final report. Use this whenever the user asks to "run a simulation", "run a backtest", "test a config", "погнать симуляцию", "запустить бэктест", "проверить стратегию на истории", or otherwise wants the simulator invoked with a config file. Also use when troubleshooting an in-progress simulation.
---

# Running and monitoring a backtest

This skill encapsulates the workflow of starting a backtest with `trade_simulator.py`, watching its progress while it runs in the background, deciding when to abort on a hopeless run, and summarizing the results.

## Hard rules

- **Do not modify any `*.ini` config file.** Configs are managed by the user — if a parameter looks wrong, surface it to the user, don't fix it yourself.
- **Do not modify strategy code or simulator code** as part of this skill. If the simulator crashes, report the traceback — don't patch.
- **Run one simulation at a time.** State lives in `.sim_state/`; the start script refuses to launch a second instance while one is alive.
- **Resolve the prediction cache BEFORE launching — never silently rebuild.** Unless the user's prompt explicitly asks to recompute the cache, you must locate an existing `pred_cache_<COIN>_<tf_label><suffix>.db` that covers the run's `COMPUTE_CANDLES` window and launch with that suffix via the ENV VAR (the suffix is NOT read from the config): `PREDICTION_CACHE_SUFFIX=<suffix> bash .../start_sim.sh <config>`. Launching without it silently latches onto the default `pred_cache_<COIN>_<tf_label>.db` and starts a multi-hour rebuild (2026-06-04: b1/c2/c3 burned hours under Rosetta rebuilding ~1M predictions that already existed in `_2y_binance`). If no existing cache matches the window — STOP and ASK the user before any rebuild. Right after start, verify the log shows a cache HIT (`All ... predictions already cached` / existing count covering the window); if it begins mass-recomputing (`Saved N predictions (total: ...)` climbing from ~0) — `stop_sim.sh` and ask.
- **Always run simulations inside tmux sessions.** Every launch is wrapped in a named, detached tmux session (`tmux new-session -d -s sim_<name> '... start_sim.sh <config>'`) so runs survive terminal/SSH drops and can be attached for inspection. No bare background launches outside tmux.
- **Parallel sims start STAGGERED, never simultaneously.** The load phase (CSV + prediction-cache into RAM) is the memory peak; overlapping several load phases thrashes/OOMs the box. When launching N instances: start #1 -> poll its log every ~60s until the load is done AND the actual bot-simulation loop is running (cache-hit line + `len_df=` printed, first `Progress: X%` emitted) -> only then start #2 -> repeat until all N are up. Each instance gets its own `TUNE_SESSION=<name>` (separate `.sim_state_<name>/`) and its own tmux session.
- **Don't `cat` the whole log.** On long runs the log is hundreds of MB. `check_sim.sh` already returns a one-screen snapshot — that's what you use.

## What the scripts do

All three live under `scripts/` next to this SKILL.md.

| Script | Purpose |
|---|---|
| `scripts/start_sim.sh <config.ini>` | Launches `python trade_simulator.py <config>` in the background. Writes the log to `logs/sim_<config>_<ts>.log`. Records pid, log path, config name, and start timestamp into `.sim_state/`. |
| `scripts/check_sim.sh` | Prints process status, last 5 raw log lines, last `Progress: X%`, last balance, simulated time range, simulated days, last trade-counter block, and any tracebacks/errors. ≤30 lines. |
| `scripts/stop_sim.sh` | SIGTERM → wait 5s → SIGKILL. Preserves `.sim_state/log_path` so `final_report.py` still works. |
| `scripts/final_report.py [log_path]` | Parses the log, computes profit factor, prints a structured report with trade counts, win rate, drawdown, Sharpe, and any errors. |

Always invoke from the project root using paths relative to it (e.g. `bash .claude/skills/run-simulation/scripts/start_sim.sh config_fft.ini`). The scripts internally `cd` to the project root from their own location, so they work no matter where you call them from.

## Workflow

### 0. Resolve the prediction cache (do this first)

Unless the user explicitly asked for a cache recompute:

1. Read `COIN` and the 4 timeframes from the config → `tf_label` (e.g. `1-15-60-240`).
2. `ls pred_cache_<COIN>_<tf_label>*.db`; for each candidate:
   `sqlite3 <db> "select count(*), datetime(min(ts)/1000,'unixepoch'), datetime(max(ts)/1000,'unixepoch') from predictions"`
3. Pick the one whose `[min, max]` covers the config's `COMPUTE_CANDLES` range
   (compare with head/tail timestamps of that CSV). Derive `<suffix>` from the filename.
4. Launch with `PREDICTION_CACHE_SUFFIX=<suffix>` in the environment.
5. **No matching cache → ask the user.** A rebuild is 1-9h+; never start one silently.

### 1. Start

```
bash .claude/skills/run-simulation/scripts/start_sim.sh <config.ini>
```

Confirm the script printed `pid:`, `config:`, and `log:`. If it says "simulation already running", run `stop_sim.sh` first or wait. If the config file is missing, it errors out — surface that to the user.

### 1b. Launching several sims in parallel (staggered, in tmux)

1. Each instance gets its own tmux session AND its own sim-state:
   ```
   tmux new-session -d -s sim_<name> \
     "TUNE_SESSION=<name> PREDICTION_CACHE_SUFFIX=<suffix> \
      bash .claude/skills/run-simulation/scripts/start_sim.sh <config.ini>"
   ```
2. Poll the new instance's log every ~60s. The load phase is finished when the
   log shows the cache-hit line, data loaded (`len_df=...`), and the first
   `Progress: X%` (main simulation loop running).
3. Only then launch the next instance. Repeat until all are up.
4. Never start a second instance while one is still loading — that is the RAM peak.

### 2. Wait, then check (every 5 minutes of wall-clock)

```
bash .claude/skills/run-simulation/scripts/check_sim.sh
```

The output gives you everything you need to decide whether to keep going. Read it carefully — especially `Sim period`, `Sim days`, `Last balance`, and `Errors detected`.

### 3. Decide

Apply these rules in order on every check. Stop the simulation if any apply:

**Hard stop A — strategy is unviable on this config.** Both must be true:
- `Sim days` ≥ 150  *(this is the "5 months simulated time" threshold; 5 × 30 days)*, AND
- `Last balance` < starting balance.

The starting balance is what `simulate_market_making(...)` was called with. By default in `trade_simulator.py`'s `__main__` block, that's **100000**. If a config changes it, the user will tell you; otherwise assume 100000.

**Hard stop B — simulator has crashed.** The `Errors detected` block contains a `Traceback (most recent call last):` line or a Python exception class name (`FileNotFoundError`, `KeyError`, `ValueError`, `RuntimeError`, etc.). The simulator may continue running unproductively after some kinds of errors — better to stop and report.

**Hard stop C — process is gone but no final report.** `Status: FINISHED` but `progress < 100%`. The process died silently; the log usually has the cause near the tail.

If none of the above, continue. Wait another 5 minutes and re-check.

### 4. If aborting

```
bash .claude/skills/run-simulation/scripts/stop_sim.sh
python .claude/skills/run-simulation/scripts/final_report.py
```

Then summarize the report concisely to the user.

### 5. If the run finishes naturally

When `check_sim.sh` shows `Status: FINISHED` and `Progress: 100%` (or close to it):

```
python .claude/skills/run-simulation/scripts/final_report.py
```

Summarize the report.

## Edge cases worth knowing

**Warmup before any trades.** A fresh config with no cached predictions does ~10–60 minutes of `PredictionModule._predict_single_candle` work before the simulator's main loop starts emitting `Progress: X%` and `Dt ...` lines. During this phase `check_sim.sh` shows `Sim period: (none yet)` and `Last balance: (no fills yet)`. **This is not a failure — do not abort.** The 5-month rule only applies once `Sim days` is computable.

**Strategy in warmup.** Some strategies need ≥ N candles before generating any signal (for `FFTStrategy` that's `FFT_LENGTH = 128` compute bars × `SHORT_TIMEFRAME` minutes, plus `VMA_LENGTH * 5 = 325` bars at the VMA timeframe for stable VMA color). On a 3-minute compute timeframe and 4H VMA, this is several days of simulated time before the first trade. Again, no fills yet ≠ failure.

**Missing CSV.** `start_sim.sh` succeeds but the simulator dies in seconds with `FileNotFoundError`. `check_sim.sh` will surface the traceback. Stop, tell the user which file is missing — never guess or rename CSVs.

**Stalled simulator.** If `check_sim.sh` returns the same `Last sim time` and `Progress` for 10+ minutes in a row while still showing `Status: RUNNING`, something is wrong (RAM exhaustion, deadlock, network call retrying). Stop and report what was last in the log.

**Progress at 0% but Dt lines present.** This happens during the cache-warming phase: the simulator prints fill-line debug from inside the prediction module before main-loop progress starts. Treat it as warmup; the 5-month clock is not yet meaningful.

## Reading the log when more context is needed

`check_sim.sh` is usually enough, but if a specific question requires more context (e.g. "did this entry happen during a high-volatility regime?"), run a tight `grep` against `$(cat .sim_state/log_path)` — *not* a full `cat`. Examples:

- `grep -E "ENTER (LONG|SHORT)" $(cat .sim_state/log_path) | head -20` — first 20 entries
- `grep -E "CLOSE (LONG|SHORT)" $(cat .sim_state/log_path) | tail -20` — last 20 closes
- `grep "stop_loss" $(cat .sim_state/log_path) | wc -l` — count SL fills

## Reporting back to the user

When you summarize, lead with the bottom line:

- Did the strategy make or lose money? Final balance vs starting balance, in % return.
- How long did it run for, in simulated time (days / months)?
- Number of trades, profit factor, max drawdown.
- Any errors? If yes, one-line description each.

Skip the raw log dump. Skip per-trade breakdowns unless asked. The user reads `final_report.py` output if they want details — your job is to surface the verdict.

## Why we auto-stop on "5 months and still losing"

A real-world trading strategy that can't hold its own across a substantial historical window — even one as small as 5 months on a multi-year dataset — is broken at the parameter level, not at the calibration level. Continuing to burn CPU on it just delays the rewrite. The threshold is conservative enough that brief drawdowns within a strong overall run won't trigger it (they happen near the start of a long backtest, and balance recovers by the time we hit 5 simulated months).
