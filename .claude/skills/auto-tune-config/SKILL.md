---
name: auto-tune-config
description: Automatically search for optimal FFTStrategy parameters by running many trade_simulator backtests and following a random→coarse→fine grid-search policy. Use whenever the user asks to "tune", "optimise", "find best parameters", "оптимизировать конфиг", "подобрать параметры", or wants the strategy improved by parameter sweeps. Also use when continuing a previous tuning session via `tuner.py status` / `tuner.py run`.
---

# Auto-tuning FFTStrategy parameters

This skill drives a structured parameter search over `config_fft.ini` using `trade_simulator.py` as the evaluator. It reuses the `run-simulation` skill under the hood — it does not duplicate start/stop/check logic.

## Phase selection

| Phase | When to use |
|---|---|
| **random** | No profitable baseline exists yet — sample broadly across the parameter space to find a profitable seed. |
| **coarse** | Random found a profitable seed — multi-parameter coarse refinement around it. |
| **OFAT**   | A production baseline is locked in — perturb one parameter at a time around the baseline to map the local gradient cleanly (no combination noise). |

**For Classic MM (as of 2026-05-18): phase = OFAT.** Baseline = Variant U (`live_configs/classic_BTC.ini`, +61.81% / DD 3.19% / PF 1.33 / Calmar ~19). The tier-cascade in `scripts/overnight_research.py` has been removed and replaced with a flat 16-trial OFAT grid (`TRIALS` list). Each trial = bit-identical Variant U baseline + EXACTLY one parameter override. 16 trials × 3 parallel ≈ 22h on 1s BTC.

## Hard rules

- **Never modify FROZEN parameters.** They are listed in `PARAMS.md` and `scripts/params_schema.json`. Touching them invalidates the prediction cache (1-9 hour rebuild). The tuner enforces this; you should not work around it.
- **Prediction-cache parameters MUST stay frozen — mutating them is a silent phantom.** Any parameter that feeds the cached prediction (timeframes, candle sources, and notably `VOLUME_CONFIRMATION_ALPHA` — used only in `prediction_module.py` `volume_mult`, never in `order_web_counter.py`) is baked into the cache at build time. During a sim the prediction is READ from the cache, so mutating such a param changes the config value but NOT a single sim outcome — the tuner "optimizes" a number with zero effect on the score. Worse, live recomputes predictions fresh, so the mutated value silently diverges live from everything that was validated. These params are frozen in all `params_schema*.json`; never move them to the mutable set, and the best/seed config's value for them must equal the value the CACHE was built with (check the cache-build config, not a later tuned config).
- **Never modify the strategy code or simulator code as part of tuning.** This skill only changes config values.
- **One tuning session per session-name.** Default state lives in `tuning_state/` and `.sim_state/`. To run multiple tuners in parallel against the same project root (e.g. one per coin), pass `--session NAME` (or set env `TUNE_SESSION=NAME`) — paths become `tuning_state_<NAME>/` and `.sim_state_<NAME>/`. The `run` subcommand still refuses to start a second tuner under the same name.
- **Resolve the prediction cache before `run` — never silently rebuild.** Same rule as run-simulation: unless the user explicitly asked for a recompute, locate the existing `pred_cache_<COIN>_<tf_label><suffix>.db` covering the template's `COMPUTE_CANDLES` window and `export PREDICTION_CACHE_SUFFIX=<suffix>` in the tuner's environment (trial subprocesses inherit it). Verify the FIRST trial's log shows a cache hit, not a rebuild. If no matching cache exists — stop and ask the user.
- **After `seed-from-archive`, verify the early abort is ARMED.** Check `state.json`: `best.checkpoints` must be non-empty (the seeder recovers them from the seed's trial log and warns loudly if it can't). If empty, every obviously-dead coarse trial will run to 100% (~4h wasted per trial) instead of dying at 20%. Arm it before launching `run`: get a sim log equivalent to the seed (e.g. a control re-run, once it passes ~30% progress) and, with the tuner STOPPED, run `tuner.py --session <name> backfill-checkpoints --from-log <log>`, then resume. Never delete a best/seed trial's sim log while its checkpoints haven't been persisted into state.
- **Don't `cat` long logs.** Use `tuner.py status` for snapshot summaries; `check_sim.sh` for the in-progress trial; `final_report.py` for a finished trial.

## What the tooling does

| Component | Purpose |
|---|---|
| `scripts/params_schema.json` | Machine-readable schema: which params are tunable, ranges, steps |
| `PARAMS.md` | Human-readable companion |
| `scripts/tuner.py` | Core engine: phase machine, propose/run/score/abort/snapshot |
| `scripts/start_tune.sh` | Convenience wrapper |
| `tuning_state/state.json` | Persistent state — current phase, best config, history, checkpoints |
| `tuning_state/configs/iter_<N>_<phase>.ini` | Generated configs for every trial |
| `tuning_state/logs/tuner.log` | Detailed tuner log (separate from per-trial sim logs) |

## Workflow

### 1a. Initialise a new coin (auto cross-seed if peers exist)

```
python .claude/skills/auto-tune-config/scripts/tuner.py --session sol init \
    --template config_fft_sol.ini
```

Tuner automatically scans for peer sessions (`tuning_state_*/`) and queues their best configs to try FIRST on the new coin's data, before falling back to random sampling. If no peers exist (or if you want pure random), pass `--no-cross-seeds`.

Output of init shows how many cross_seeds were queued; subsequent `run` will iterate through them.

### 1b. Warm-start from an archived best (skip random, refine an existing seed)

```
python .claude/skills/auto-tune-config/scripts/tuner.py --session btc seed-from-archive \
    --from-archive tuning_state_btc_archive_20260507_2100/
```

Use when you already have a good config from a previous run and want to **continue tuning from it** (not start over with random search). Reads the archive's best entry, re-evaluates its log under the CURRENT parser + scoring (so old broken-PF or pre-Calmar scores get refreshed), and writes a new state with `phase=coarse`, `best=<re-evaluated>`, `history=[that entry]`. Subsequent `tuner.py run` refines coarse-then-fine around this seed.

`init --template` and `seed-from-archive` are NOT interchangeable. The first is "fresh random search", the second is "warm-start from existing best". If a user says "продолжить тюнить от archived best" / "start with old best", that's `seed-from-archive`, not `init --template`.

**Multi-coin tuning.** To run several tuners in parallel against the same project root, pass `--session NAME` to every subcommand:

```
python .claude/skills/auto-tune-config/scripts/tuner.py --session sats init \
    --template config_fft_sats_1m_intrabar.ini
python .claude/skills/auto-tune-config/scripts/tuner.py --session sats run
```

Each session gets its own `tuning_state_<NAME>/` and `.sim_state_<NAME>/`, and tuner subprocess calls propagate `TUNE_SESSION` to `start_sim.sh` / `stop_sim.sh` / `check_sim.sh` so the per-trial sim tracking files don't collide. The currently running BTC tune (no `--session`) and a new SATS tune (`--session sats`) can coexist with no shared state.

### 2. Run

```
python .claude/skills/auto-tune-config/scripts/tuner.py run \
    [--max-iters 50] \
    [--wall-clock-hours 24] \
    [--max-trial-minutes 1440]
```

Loops: propose → write config → start sim → monitor → score → update state. Returns when one of: phase reaches `done`, `--max-iters` reached, `--wall-clock-hours` exceeded, or `Ctrl+C`. Re-running picks up where it left off. **`--max-trial-minutes`** caps each individual trial's wall-clock (default 1440 = 24h). It MUST exceed the runtime of a full trial or winning trials get silently killed mid-run and scored 0 — a 2y-1s trial takes ~4-5h, so never set this below ~360 for that window. Size it to the data window; the default is safe for 2y-1s.

### 3. Check status (compact, low-token)

```
python .claude/skills/auto-tune-config/scripts/tuner.py status
```

Prints: current phase, best score / config diff vs default, history length, ETA. Useful between long-running iterations.

### 4. Inspect the best config when done

```
python .claude/skills/auto-tune-config/scripts/tuner.py best
```

Outputs the winning config to stdout. The best config file also lives at `tuning_state/best_config.ini`.

### 5. If something goes wrong

```
python .claude/skills/auto-tune-config/scripts/tuner.py reset
```

Wipes `tuning_state/` after confirmation. Cached prediction databases (`pred_cache_*.db`) are left untouched — they're keyed by FROZEN settings and survive between sessions.

## How the phase machine works

**Phase CROSS_SEED** (new in this version) — when a brand-new coin is being tuned, FIRST try the best configs from already-tuned peer coins as initial trials. The premise: a config that's known to be profitable on coin X has a non-zero chance of working on coin Y, and a single peer-config trial is way cheaper than 30+ random samples.

Two different gates apply at two different points:
- **Queue inclusion gate** (at `init` time): only configs with `PF > 1 AND Calmar > 5` from peer sessions are added to `cross_seed_queue`. This gate is stricter because we have many peers to choose from — only top-quality ones are worth importing across coins. Sorted best-first by Calmar.
- **Cross_seed promotion gate** (during `run`, after each cross_seed trial): `PF > 1` ONLY. Same as the random→coarse gate. A seed transferred to a new coin may give moderate Calmar (2-4) without being broken — coarse can refine it.

Mechanism:
- At `init`: scan every `tuning_state*/` directory (excluding own session), filter by inclusion gate, queue.
- If queue non-empty → initial phase = `cross_seed`; otherwise initial phase = `random`.
- During `run`, each cross_seed iteration pops one config, overlays the current session's identity (COIN, ENV, SEC_CANDLES, COMPUTE_CANDLES) onto it, runs a full trial. Strategy params (FFT_*, VMA_*, AROON_*, BB_*, etc.) come from the foreign seed; data paths come from the current template.
- **Early termination**: if any cross_seed trial reaches `PF > 1` and becomes new best, the queue is dropped and phase jumps to coarse. No need to try remaining seeds.
- **Fallback**: if queue exhausts without any seed reaching `PF > 1`, fall through to random.

Disable with `init --no-cross-seeds` if you want pure random exploration (e.g., the very first coin you tune, before any peers exist).

**Timeframe weights are a sum-to-1 simplex.** The four `*_TIMEFRAME_WEIGHT` params are declared in `constraints.sum_to_one` (both `params_schema*.json`) and renormalized to Σ=1.0 in every proposed config (`normalize_sum_to_one_groups`, called in `propose_random` + `propose_step`). This is a CANONICAL rule, not a behavior change: the runtime already divides the weighted trend/vol signal by Σ(weights) (`order_web_counter.get_weighted_trend_strength`), so absolute scale is a degenerate search dimension. Sum==1 makes configs canonical and stops random from wasting iterations on scale. The per-param sampling min/max bound the PRE-normalization sample, not the final ratio.

**Phase RANDOM** — sample TUNABLE parameters from their ranges uniformly (continuous), uniform choice (categorical), 50/50 (binary), with FROZEN held to template values. Run trials until the current best passes:

`profit_factor > scoring.phase_promotion_pf`  (default 1.0)

That's it. PF>1 means the strategy makes money on per-trade aggregates — that's the "entry point" worth refining around. Calmar score is used to RANK trials (state.best is highest-Calmar among PF>1 trials) but does NOT gate the phase transition. Both `random` and `cross_seed` use the same PF>1 gate now — symmetric, both phases search for an entry point and let coarse/fine do the actual quality work.

Earlier we tried a stricter (PF>1 AND Calmar>5) gate, but it kept random spinning long after a working strategy had been found. The premise of refinement is that a working seed CAN be improved — there's no need to demand a near-final-quality seed before starting refinement.

When promotion fires, the qualifying trial becomes the seed for COARSE.

**Phase COARSE** — for each TUNABLE-continuous parameter, try ±20%/±50% multiplicative steps (or ±N for integer params). Keep mutations that improve `score` by ≥2% over current best; continue along the winning direction with the same step until further moves stop helping. Then move to the next parameter. After a full pass with no improvement, advance to FINE.

**Phase FINE** — same as COARSE but with ±5%/±10% steps. After a full pass with no improvement, mark `done`.

Categorical and binary parameters get their own dedicated passes between continuous passes — each option / 0-1 toggle is a separate trial.

## How the auto-abort works

Each running trial is monitored every ~60 seconds. The tuner reads progress from the simulator's log (the same lines `check_sim.sh` parses). Two abort rules apply:

**1. Random-phase underwater rule** — only active during `random` phase, where there is no `best.checkpoints` to compare against yet. If the simulation has covered more than `RANDOM_UNDERWATER_DAYS` (= 120, ≈ 4 months) of data **and** the running balance is still below the start balance ($100,000), the trial is killed and a fresh random sample is drawn. Rationale: a parameter set that cannot break even after 4 months of trading is broken, not unlucky — saving the remaining 25-50 minutes of compute is worth more than waiting for a final score that will be ≤ 0.

**2. Best-relative checkpoint rule** — active in `coarse` and `fine` phases (and `random` once the first probe completes successfully). On reaching one of the checkpoints `{20%, 25%, 30%}` of dataset progress (and after at least 90 simulated days), the tuner compares running balance to `best.checkpoints["20%"].balance` etc. If it's below `0.95 × best`, the trial is killed via `stop_sim.sh` and recorded as `aborted`.

Both rules call `stop_sim.sh` and mark the trial as `aborted` (score=0, never becomes best). Typical sim takes 30-60 minutes; aborting at 20% saves ~24-48 minutes.

**Disarmed mode (warned loudly).** If `best.checkpoints` is empty (e.g. a seeded best whose log lacked checkpoints), rule 2 silently has nothing to compare against — the tuner now logs `WARNING: best.checkpoints EMPTY — progress-based early abort DISARMED` at every trial launch. Fix with `backfill-checkpoints --from-log <sim log equivalent to best>` while the tuner is stopped.

When a trial finishes **and is the new best**, the tuner re-parses its full log to record balance / trade-count / profit-factor at `{5, 10, 15, 20, 25, 30}%` of progress. Subsequent trials compare against these checkpoints.

## Score function

```
score = (final_balance / starting_balance − 1) / (max_drawdown_pct / 100, floored at 0.5%)
```

Pure Calmar ratio. Higher = better risk-adjusted return. No trade-count multiplier, no PF bonus, no caps. Examples:
- +35% return, 7% DD → score 5.0
- +115% return, 11% DD → score 10.5
- +50% return, 5% DD → score 10.0
- −20% return, 30% DD → score −0.67 (negative; legitimate way to mark losing strategies)

Earlier composite-score variants (n_factor × pf_bonus) discriminated against high-trade-count winners (capped at 200) and rewarded PF=∞ artifacts. Pure Calmar is what you actually want to optimise on a leveraged trading strategy.

## Reading status output efficiently

`tuner.py status` is the canonical way to ask "what's happening" — it returns under 30 lines. If a specific question requires more context (e.g., "which parameters did the last 5 trials touch?"), prefer the JSON in `tuning_state/state.json` over `cat`-ing the long `tuning_state/logs/tuner.log`.

## Common failure modes

- **Pre-existing simulation running**: tuner refuses to start. Run `bash .claude/skills/run-simulation/scripts/stop_sim.sh` first. Note: this also leaves a `.sim_state/` directory; tuner cleans it before each new trial.
- **Prediction cache not built yet**: first trial will trigger a cache rebuild (5-15 minutes for 1H compute). The tuner accounts for this — it reads `Progress: X%` only after `Predict cache: complete` line in the log.
- **Trial aborted but tuner says no improvement**: aborted trials get `score = 0` and never become best. Expected.
- **Wall-clock budget exceeded mid-trial**: tuner finishes the current trial then exits cleanly. State is consistent at all times.

## Why this matters

Manually tuning takes hours of operator attention per parameter. The composite score and abort policy ensure ~5x compute savings vs naive grid search, and the random→coarse→fine staging avoids local optima while not exploding into a full bayesian-optimisation infrastructure. This is a reasonable hands-off starting point; if it converges to a stable optimum, that's a strong signal the strategy has a real edge.
