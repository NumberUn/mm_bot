---
name: compliance-test
description: Three-way reconciliation between (1) local trade_simulator.py replay, (2) prod live trades, and (3) prod shadow-simulator trades for a specific time window. Use when the user wants to "verify the simulator matches prod", "run a compliance test", "сверить локальную симуляцию с продом", "сверить с теневым симулятором", "проверить расхождения local vs live vs shadow", or otherwise wants to validate that the simulator reproduces real-world bot behavior. The skill never modifies trade_simulator.py — it calls simulate_market_making() via a wrapper.
---

# Compliance test: local sim vs prod live vs prod shadow

Three-way reconciliation of trade lists for a specific [start, stop] window on a specific COIN.

## Hard rules

- **Do not modify `trade_simulator.py`, `clients/okx.py`, or any strategy code.** The skill is a *consumer* of the simulator's `simulate_market_making()` function. If the simulator crashes, surface the traceback — don't patch.
- **Do not commit anything from inside Cowork sandbox.** All artifacts go into `automation/compliance_<ts>_<COIN>/` which is gitignored. If you need to share results, copy them to chat or hand the path to the user.
- **One test = one directory.** Never reuse `automation/compliance_*/` for two different windows. The init state is frozen per-run.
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

This creates `automation/compliance_<YYYYMMDD_HHMMSS>_BTC/` and runs steps 00→07 in order. Between steps it prints `[GATE] step XX passed: <summary>` or `[GATE] step XX FAILED: <reason>` and exits non-zero on failure.

### Standalone script invocation

Every script accepts `--run-dir <path>` and reads `compliance_init.ini` from there. Use for debugging a specific step:

```
python .claude/skills/compliance-test/scripts/02_check_candle_integrity.py \
    --run-dir automation/compliance_20260521_103000_BTC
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
automation/compliance_<ts>_<COIN>/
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

## Known limitations

- **Queue position not modelled** in either local or shadow simulator. Both will overstate fill probability relative to live → expect more `only_in_local` / `only_in_shadow` rows than `only_in_live` rows.
- **1s candles may have intra-second sub-trades** that the simulator doesn't see. This is structural — the gap check catches missing full seconds, not sub-second order.
- **Funding payments** are not in the deal tables — neither source compares them. Out of scope for this skill.
