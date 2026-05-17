# FFTStrategy Tuning Parameters Reference

Human-readable companion to `scripts/params_schema.json` (machine-readable).

The tuner only modifies parameters listed here as **TUNABLE**. Everything in **FROZEN** is off-limits during a tuning session — touching it invalidates the prediction cache (1-9 hour rebuild) or changes what's being tested.

## FROZEN — never modify

| Parameter | Why |
|---|---|
| `SHORT_TIMEFRAME`, `MEDIUM_TIMEFRAME`, `LONG_TIMEFRAME`, `GLOBAL_TIMEFRAME` | Cache key — `pred_cache_<COIN>_<S>-<M>-<L>-<G>.db`. Changing one forces full rebuild. |
| `COIN`, `COMPUTE_CANDLES`, `SEC_CANDLES` | Defines which data is being tested. Changing changes the experiment, not the strategy. |
| `FFT_TIMEFRAME`, `VMA_TIMEFRAME` | Coupled with the timeframe layout. Their meaning depends on the four `*_TIMEFRAME` settings above. |
| `FFT_LENGTH` | Power of 2 — discrete and small set, but each value triggers a meaningful re-shape of the band-pass output. Out of scope for fine-tuning; tested manually. |
| `LEVERAGE` | Linearly scales position size. The composite score (which uses `1 − max_dd_pct/100`) misreads smaller leverage as "lower drawdown" because dd is computed vs starting balance, not vs position. This creates a false gradient toward `LEVERAGE→0`. Pick manually based on risk tolerance — recommended default `0.5`. |
| Anything in `[OKX]` or `[TELEGRAM]` | Credentials / chat-IDs. |

## TUNABLE — continuous parameters

The tuner mutates these one at a time during the coarse and fine phases.

| Parameter | Type | Default | Range | Coarse step | Fine step | What it controls |
|---|---|---|---|---|---|---|
| `FFT_N_FIRST` | int | 1 | 0-5 | ±1 | ±1 | Lower band-pass frequency |
| `FFT_N_LAST` | int | 12 | 4-32 | ±4 | ±2 | Upper band-pass frequency |
| `VMA_LENGTH` | int | 65 | 20-200 | ±20 | ±5 | HTF VMA smoothing |
| `AROON_LENGTH_LONG` | int | 13 | 5-30 | ±5 | ±2 | Aroon period (longs) |
| `AROON_LENGTH_SHORT` | int | 13 | 5-30 | ±5 | ±2 | Aroon period (shorts) |
| `STOP_LOSS_LONG_PCT` | float | 7.5 | 2-20 | ±50% | ±10% | Hard SL for longs |
| `STOP_LOSS_SHORT_PCT` | float | 8.0 | 2-20 | ±50% | ±10% | Hard SL for shorts |
| `TAKE_PROFIT_LONG_PCT` | float | 105.0 | 10-200 | ±50% | ±10% | Hard TP for longs |
| `TAKE_PROFIT_SHORT_PCT` | float | 50.0 | 10-100 | ±50% | ±10% | Hard TP for shorts |
| `TRAILING_SL_*_PCT`, `TRAILING_TP_*_PCT` | float | various | 0.5-50 | ±50% | ±10% | Trailing SL/TP knobs (only when respective `USE_TRAILING_*=1`) |

`±50%`, `±10%` mean **multiplicative** steps — e.g. coarse step on `STOP_LOSS_LONG_PCT=7.5` tries `{3.75, 6.0, 9.0, 11.25}`.

## TUNABLE — categorical

Tested as discrete options (each value is its own trial in the choice phase):

| Parameter | Default | Options |
|---|---|---|
| `VMA_ALLOW_LONG` | "Green or Blue" | Green / Blue / Red / Green or Blue / Blue or Red / Red or Green |
| `VMA_ALLOW_SHORT` | "Blue" | same |
| `FFT_SOURCE` | "ohlc4" | ohlc4 / close / hl2 / hlc3 |

## TUNABLE — binary toggles

Each defaults shown; the tuner may flip any of them during a dedicated toggle pass:

| Parameter | Default |
|---|---|
| `USE_STOP_LOSS_LONG` / `_SHORT` | 1 / 1 |
| `USE_TAKE_PROFIT_LONG` / `_SHORT` | 1 / 1 |
| `USE_TRAILING_SL_LONG` / `_SHORT` | 0 / 0 |
| `USE_TRAILING_TP_LONG` / `_SHORT` | 0 / 0 |
| `VMA_USE_STOP_LOSS` | 0 |
| `VMA_USE` | 1 |
| `AROON_USE_LONG` / `_SHORT` | 1 / 1 |
| `ALLOW_LONG` / `_SHORT` | 1 / 1 |

## Score function (Calmar-style)

```
score = (return_ratio − 1) / max_dd × n_factor × pf_bonus

  where:
    return_ratio = final_balance / starting_balance
    max_dd       = max(max_drawdown_pct / 100, 0.005)   floored to avoid blow-up
    n_factor     = √( min(total_trades, 200) / 200 )    saturates at 200 trades
    pf_bonus     = 1.10 if PF=∞, 1.05 if PF≥2, 1.0 if PF≥1, 0.5 otherwise
```

This is **leverage-equivalent**: it ranks configurations by return-per-unit-of-risk, so a config that's "smaller-but-safer" only wins if scaling its leverage to the same DD as the alternative wouldn't beat the alternative's absolute return. Older naive `pf × dd_factor × n_factor` formula failed this test — it preferred a 93% / 2.05%dd config over a 135% / 2.25%dd one because PF was capped at 5 and only the dd-factor moved the needle.

The earlier `improvement_threshold = 1.02` (later relaxed to `1.0`) and the `final_balance` tie-break are both removed: Calmar already balances return and drawdown directly. Strict-greater on Calmar is the single canonical promotion criterion.

## Phase-promotion thresholds

- **random → coarse**: first run that reaches `score ≥ 1.0`.
- **coarse → fine**: a full pass over all TUNABLE-continuous parameters with no further improvement.
- **fine → done**: a full pass with no further improvement.

Improvement = new `score > best_score × 1.02` (prevents thrashing on noise).

## Auto-abort

A trial is killed early when, on any of the progress checkpoints `{20%, 25%, 30%}`, its current balance is **below `0.95 × best.checkpoint[same_pct].balance`**. Combined floor: at least 90 simulated days must have elapsed (`Sim days ≥ 90`) — this prevents aborting on warmup-noise.

When a trial finishes as the new best, the tuner records `{balance, total_trades, profit_factor}` snapshots at `{5%, 10%, 15%, 20%, 25%, 30%}` of progress. Future trials compare against these.
