# compliance-test skill

Three-way reconciliation: **local `trade_simulator.py` replay** vs **prod live trades** vs **prod shadow-simulator trades**.

## Why

We need to know whether the local simulator reproduces what the bot actually did on prod. Without this, every backtest improvement is a leap of faith: we tune parameters against a simulator that may diverge from production execution in subtle ways (queue position, fill timing, candle gaps, init-state drift).

This skill reconciles three trade lists from the same time window and tells you, for each tolerance band, how many trades match across pairs of sources and which trades exist in only one.

## What it does NOT do

- Does not modify `trade_simulator.py`. The wrapper calls `simulate_market_making()` via the existing API.
- Does not interpret the diff — output is dry CSV data, no "expected drift" narrative.
- Does not run on a schedule — invoke manually after stopping a live bot.

## Quick start

After stopping a live bot, from the repo root:

```
python .claude/skills/compliance-test/orchestrate.py \
    --coin BTC \
    --strategy classic \
    --start "2026-05-21T09:17:10" \
    --stop  "2026-05-21T10:30:00" \
    --start-balance 475.93 \
    --start-position -0.0018 \
    --start-pos-price 77919.6
```

Outputs land in `automation/compliance_<YYYYMMDD_HHMMSS>_BTC/`. See `REPORT.md` inside that dir.

## Where each thing lives

- **The skill code**: this directory (`.claude/skills/compliance-test/`).
- **Per-test artifacts**: `automation/compliance_<ts>_<COIN>/` at repo root (gitignored).
- **Master candle CSVs**: `historical_1m/1m_<COIN>_<N>d_okx.csv` at repo root (existing convention — `01_download_candles.py` appends to it).
- **Prediction cache**: `pred_cache_<COIN>_1-15-60-240_okx_verify.db` at repo root (shared, append-only).

## Step-by-step

See `SKILL.md` for the canonical workflow doc that Claude reads when triggering the skill. Below is the human-readable summary.

1. **00 collect_init_state** — write `compliance_init.ini` from CLI args.
2. **01 download_candles** — pull SHORT TF + 1s from OKX for the window.
3. **02 check_candle_integrity** — detect gaps. **HARD STOP** if any gap exists.
4. **03 run_simulator** — wrapper invokes `simulate_market_making()`. Output → `outputs/simulator.log`.
5. **04 download_prod_db** — `scp orders_<COIN>.db` from prod.
6. **05 extract_canonical** — convert all 3 sources to common CSV format.
7. **06 compare_three_way** — 3-way diff at each tolerance from `[COMPARE] TOLERANCE_SECONDS`.
8. **07 generate_report** — write `REPORT.md` with summary table + CSV paths.

## When to add a new tolerance

Edit `[COMPARE] TOLERANCE_SECONDS = 2, 10, 60, 120` in `compliance_init.ini` and re-run step 06 only:

```
python .claude/skills/compliance-test/scripts/06_compare_three_way.py \
    --run-dir automation/compliance_20260521_103000_BTC
```

This regenerates `analysis/diff_*.csv` and `analysis/summary.csv` without rebuilding canonicals.
