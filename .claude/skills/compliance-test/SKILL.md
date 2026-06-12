---
name: compliance-test
description: Three-way reconciliation between (1) local trade_simulator.py replay, (2) prod live trades, and (3) prod shadow-simulator trades for a specific time window. Use when the user wants to "verify the simulator matches prod", "run a compliance test", "сверить локальную симуляцию с продом", "сверить с теневым симулятором", "проверить расхождения local vs live vs shadow", or otherwise wants to validate that the simulator reproduces real-world bot behavior. The skill never modifies trade_simulator.py — it calls simulate_market_making() via a wrapper.
---

# Compliance test: local sim vs prod live vs prod shadow

Three-way reconciliation of trade lists for a specific [start, stop] window on a specific COIN.

## Hard rules

- **Do not modify `trade_simulator.py`, `clients/okx.py`, or any strategy code.** The skill is a *consumer* of the simulator's `simulate_market_making()` function. If the simulator crashes, surface the traceback — don't patch.
- **Do not commit anything from inside Cowork sandbox.** All artifacts go into `runs/compliance_<ts>_<COIN>/` which is gitignored. If you need to share results, copy them to chat or hand the path to the user.
- **One test = one directory.** Never reuse `runs/compliance_*/` for two different windows. The init state is frozen per-run.
- **The simulator MUST run with EXACTLY the same `[SETTINGS]` the prod bot had during the window.** Step 00 freezes `live_configs/<strategy>_<COIN>.ini` into `<run_dir>/live_config_snapshot.ini`. Step 03 composes `runtime_sim_config.ini` by reading **the snapshot, NOT the live config** — so any user edits to `live_configs/*.ini` between 00 and 03 cannot leak into the run. The only additions to `[SETTINGS]` are `SEC_CANDLES` and `COMPUTE_CANDLES` (paths to downloaded candles). Step 03 prints the final SETTINGS into the simulator log so any drift is visible in the audit trail.
- **Do not edit `live_configs/<strategy>_<COIN>.ini` between bot stop and compliance run.** If you must, take the snapshot first (re-run step 00 or copy the file manually into `<run_dir>/live_config_snapshot.ini`).
- **Out of scope:** env vars, runtime flags, OS-level state on prod. The skill only reconciles things captured by the config and the candles. Funding payments, OKX queue position, and intra-second order are structurally unreachable.

## What the scripts do

All scripts live under `scripts/` next to this SKILL.md. They are called by `orchestrate.py` in order, but each is also runnable standalone for debugging.

| Script | Step | Purpose | Gate behavior |
|---|---|---|---|
| `scripts/00_collect_init_state.py` | 1 | Take CLI args (or future: parse live-bot startup log) → write `compliance_init.ini` into the run-dir. Captures start_balance, start_position, start_pos_price, window timestamps, HEAD-sha. | Stops if any required field is missing. |
| `scripts/01_download_candles.py` | 2+3 | Download SHORT TF (1m by default) and 1s candles for the window via `OKXClient.get_candles`. Appends SHORT TF to the master historical CSV (no time gaps); writes per-test 1s window CSV into `inputs/`. | Stops on API error. |
| `scripts/02_check_candle_integrity.py` | pre-flight | Detects gaps and duplicates in both SHORT and 1s series for the window. Pure read-only check. | **STOPS** if any gap is found. Surface to user — don't auto-fix. |
| `scripts/02b_align_window_to_grid_trace.py` | 3.5 (optional) | If `<run_dir>/outputs/grid_trace_live.jsonl` is present, tighten `TEST_START_UTC` / `TEST_STOP_UTC` in `compliance_init.ini` to the first/last record timestamps (1s precision) and trim `SEC_CANDLES_CSV` to that exact window. Writes `inputs/sec_window_aligned.csv` and repoints `SEC_CANDLES_CSV` at it; preserves the raw CSV. Backward-compatible: passes with a notice when no grid trace exists. | Stops on malformed grid trace or empty post-trim CSV. |
| `scripts/02c_trim_compute_csv_to_window.py` | 3.7 (optional) | For short runs (TEST window ≤ `--max-trim-window-days`, default 2), trim `MASTER_SHORT_CSV` to `[window_start − lookback_days, window_end + 2min]` and write to `inputs/compute_short_window.csv`. Sets `CANDLES.COMPUTE_CANDLES_CSV` so step 03 prefers this slice over master. `lookback_days = max(core.enums.data_timespan[timeframes[TF]] for TF in [SHORT, MEDIUM, LONG, GLOBAL]) + buffer_days` — adapts automatically when the strategy reconfigures TFs; never hardcoded. Long windows or near-master-sized slices: skip with notice. | Stops if master misses required lookback or window. |
| `scripts/03_run_simulator.py` | 4+5 | Composes `runtime_sim_config.ini`, sets `sys.argv[1]` to it, imports `trade_simulator`, calls `simulate_market_making(...)` with init state from `compliance_init.ini`. Tees stdout to `outputs/simulator.log`. | Stops on simulator exception. |
| `scripts/04_download_prod_db.py` | 6 | `scp` `orders_<COIN>.db` from prod server into `inputs/orders_<COIN>.db`. | Stops on ssh error. |
| `scripts/05_extract_canonical.py` | 7a | Converts all 3 sources to canonical CSV format (`ts_ms, side, price, size, order_type, position_after, balance_after, source`). | Stops if any source is empty. |
| `scripts/06_compare_three_way.py` | 7b | Runs 3-way diff at multiple tolerance windows from `[COMPARE] TOLERANCE_SECONDS`. Outputs per-pair-per-tolerance diff CSVs + `analysis/summary.csv`. | Always continues. |
| `scripts/07_generate_report.py` | 8 | Writes minimal `REPORT.md` — metadata + summary table + paths to CSVs. No narrative. | Always continues. |

## Workflow

### Standard run (orchestrated)

```
python .claude/skills/compliance-test/orchestrate.py \
    --coin BTC \
    --strategy classic \
    --start "2026-05-21T09:17:10" \
    --stop  "2026-05-21T10:30:00" \
    --server 18.167.90.81 \
    --start-balance 475.93 \
    --start-position -0.0018 \
    --start-pos-price 77919.6
```

This creates `runs/compliance_<YYYYMMDD_HHMMSS>_BTC/` and runs steps 00→07 in order. Between steps it prints `[GATE] step XX passed: <summary>` or `[GATE] step XX FAILED: <reason>` and exits non-zero on failure.

### Standalone script invocation

Every script accepts `--run-dir <path>` and reads `compliance_init.ini` from there. Use for debugging a specific step:

```
python .claude/skills/compliance-test/scripts/02_check_candle_integrity.py \
    --run-dir runs/compliance_20260521_103000_BTC
```

### Re-running a single step

Delete the corresponding output files inside the run-dir and re-invoke the script. The skill never silently overwrites — each script either errors if its outputs exist or accepts `--force`.

## Inputs the user provides

- `--start` / `--stop` — UTC window (`YYYY-MM-DDTHH:MM:SS`). Required.
- `--coin` — BTC, ETH, etc. Required.
- `--strategy` — `classic`, `fft`, etc. Picks `live_configs/<strategy>_<COIN>.ini`. Required.
- `--server` — prod IP for `scp`. Defaults to 18.167.90.81.
- `--start-balance`, `--start-position`, `--start-pos-price` — bot state at start. Required.

## Outputs

```
runs/compliance_<ts>_<COIN>/
├── META.md
├── compliance_init.ini
├── live_config_snapshot.ini
├── runtime_sim_config.ini      # synthetic, used by simulator at run time
├── inputs/
│   ├── short_tf_window.csv     # SHORT TF candles for the window (subset of master)
│   ├── sec_window.csv          # 1s candles for the window
│   └── orders_<COIN>.db        # prod DB
├── outputs/
│   ├── simulator.log
│   ├── local_sim_deals.csv     # extracted from simulator.log
│   ├── live_deals.csv          # buy_deals UNION sell_deals
│   └── shadow_sim_deals.csv    # simulator_deals
├── analysis/
│   ├── canonical_local.csv
│   ├── canonical_live.csv
│   ├── canonical_shadow.csv
│   ├── diff_<pair>_tol<N>s.csv  # 3 pairs × N tolerances files
│   └── summary.csv              # pair, tol_s, matched, only_a, only_b, total_a, total_b
└── REPORT.md
```

## Sources of truth

- **Live trades:** `buy_deals` + `sell_deals` tables in `orders_<COIN>.db` (timestamp in ms with full precision).
- **Shadow trades:** `simulator_deals` table in the same DB (timestamp in ms, floored to seconds).
- **Local trades:** parsed from `simulator.log` via regex on the "Deal executed" / "EXECUTED" lines.

### Canonical extraction rules (live side)

The live bot writes **each partial fill as its own deal row**, all sharing one
`order_id`. The simulator models the parent order as a single fill, so without
collapsing them a 3-partial order shows as 3 live rows vs 1 sim row → 2 spurious
`only_live` "partial-dup" rows. `05_extract_canonical.py` aggregates **by
`order_id`**:

1. **order_id aggregation** — for rows sharing an `order_id`:
   `size = Σ fillSz`, `price = VWAP (Σ price·size / Σ size)`, `ts = last fill`.
   Rows with no `order_id` are never merged.
2. **Cumulative fields = last row (never summed)** — `position_after` and
   `balance` are running cumulative values, so the aggregate takes the **last**
   partial's value, not a sum. Live `buy_deals`/`sell_deals` carry no per-fill
   `fee` column (only `profit` and cumulative `balance`); `balance`-last is the
   canonical close-out value. Per-fill `fee` exists only on the shadow side
   (`simulator_deals.fees`).

## Grid-trace alignment workflow (optional)

For the most precise local↔live comparison, the prod bot can emit a
short-form grid trace JSONL on every `create_order_web` rebuild. The
first record's `ts_ms` then defines the EXACT second the bot placed its
first order grid; the last record's `ts_ms` defines the last rebuild
before stop. Aligning the compliance window to these two timestamps
removes the off-by-some-seconds jitter you get when the user picks
`--start`/`--stop` by hand.

**Pre-flight cleaning (on prod, BEFORE starting the bot for the window):**

Remove the prod-side state files so the three sources start independent and
free of stale carry-over. NOT cleaning these is a silent confound:

```
cd /home/ubuntu/mm_position_bot
rm -f orders_<COIN>.db                                       # live + shadow deal tables
rm -f pred_cache_<COIN>_<tf_label>_live.db                   # prod live prediction cache (suffix _live, e.g. 1-15-60-240)
rm -f automation/pending_compliance/outputs/grid_trace_live.jsonl \
      automation/pending_compliance/outputs/grid_trace_shadow.jsonl
```

- `orders_<COIN>.db` — else old buy/sell/simulator_deals leak into the window.
- `pred_cache_<COIN>_<tf_label>_live.db` — else the bot reuses predictions
  computed under a previous code/scale version; with fresh code you want it
  recomputed.
- `grid_trace_*.jsonl` — `_grid_trace_write` APPENDS. Without a wipe the new
  run's records pile onto stale ones (we have seen 05:13 records bleed into a
  09:29 window), so the first record's ts no longer marks the window start and
  step 02b alignment breaks.

**On prod (when starting the bot):**

```
COMPLIANCE_GRID_TRACE_DIR=$PWD/runs/<run_id>/outputs \
  nohup python3 main.py classic_BTC > logs/classic_BTC.log 2>&1 &
```

The env var activates `_grid_trace_write(source="live", ...)` in
`MMBot.count_order_web` and `_grid_trace_write(source="shadow", ...)`
in the simulator wrapper. Both write into the configured directory.
Without the env var the writer is a no-op.

**On host (in the compliance flow):**

1. After stopping the prod bot, `scp` the grid trace files into the
   run-dir:

   ```
   scp prod:.../outputs/grid_trace_*.jsonl <run_dir>/outputs/
   ```

2. Run step 02b — it reads `<run_dir>/outputs/grid_trace_live.jsonl`,
   sets `TEST_START_UTC` / `TEST_STOP_UTC` to the first/last record, and
   trims `SEC_CANDLES_CSV` to that exact window. The original raw 1s CSV
   stays at `inputs/sec_window.csv`; the aligned one is at
   `inputs/sec_window_aligned.csv` and `SEC_CANDLES_CSV` in the ini
   repoints there. An `[ALIGN_FROM_GRID_TRACE]` audit block records
   the previous window and the trim row counts.

3. Step 02c (auto-run after 02b in `orchestrate.py`) computes per-run
   lookback days from the active strategy's timeframes and trims
   `MASTER_SHORT_CSV` into `inputs/compute_short_window.csv`, then
   repoints `COMPUTE_CANDLES_CSV` at it. For a 15-minute window with a
   4H global TF (45d lookback) this cuts predict-cache rebuild from a
   150-day churn down to ~47 days. Long compliance windows (>2d)
   skip this trim and fall through to the full master.

4. Step 03 (run_simulator) picks up the repointed `SEC_CANDLES_CSV` and
   `COMPUTE_CANDLES_CSV` automatically — no other changes needed.

If `grid_trace_live.jsonl` is absent, step 02b passes with a notice and
the downstream flow uses the user-provided window unchanged. So
existing runs without grid tracing keep working.

## Prediction-cache reconciliation (local vs prod)

Two layers, both should pass before trusting any grid comparison:

1. **Via the trace (already done by step 08).** `08_compare_traces.py` looks up
   each local prediction in the local `pred_cache` by `ts_ms` and diffs it
   against the prod prediction carried inline in `compliance_trace_live.jsonl`
   -> `analysis/trace_pred_field_stats.csv` (per-field n / n_diff / mean_abs /
   max_abs).

2. **Direct cache-to-cache (apples-to-apples on the cache itself).** Pull prod's
   live cache and diff it against the local sim cache with the existing
   `scripts/compare_pred_caches.py` (inner-join by `ts` over the overlap):

   ```
   scp prod:/home/ubuntu/mm_position_bot/pred_cache_<COIN>_<tf_label>_live.db \
       <run_dir>/inputs/prod_live_pred_cache.db
   python3 scripts/compare_pred_caches.py \
       --prod-cache  <run_dir>/inputs/prod_live_pred_cache.db \
       --local-cache pred_cache_<COIN>_<tf_label>_okx_verify.db \
       --out-dir     <run_dir>/analysis/pred_cache_diff
   ```

   If predictions diverge HERE, the grid divergence is upstream of the
   OrderWebCounter -> fix predictions first; the grid comparison is meaningless
   until the caches agree.

## Known limitations

- **Queue position not modelled** in either local or shadow simulator. Both will overstate fill probability relative to live → expect more `only_in_local` / `only_in_shadow` rows than `only_in_live` rows.
- **1s candles may have intra-second sub-trades** that the simulator doesn't see. This is structural — the gap check catches missing full seconds, not sub-second order.
- **Funding payments** are not in the deal tables — neither source compares them. Out of scope for this skill.

## B-criterion price convention (fixed 2026-06-12)

`dprice_bps = (live_px − sim_px) / sim_px × 1e4` — SIGNED, never abs().
Negative = live filled below the sim price. Report median/p90/mean with sign.
(History: 06-11 18:39 report −1.39 signed vs an interim +2.00 abs() of the
same-direction pairs — convention drift, not pair composition; fixed in
compare_deals_canonical.py Part B output.)
