# Plan: Classic MM → 50%+ APR

Objective: take the existing `ClassicStrategy` (= `OrderWebCounter`) from
its current ~breakeven state to a 50%+/year backtest profile, and
validate it on tick data before live capital scaling.

Originating analysis: code review Apr 2026 (see git log around
`task #5 codebase audit`). Key gaps identified:

- `MIN_EDGE_MULTIPLIER = 0` → strategy quotes BELOW round-trip cost
- `INVENTORY_SKEW_FACTOR = 0` → Avellaneda–Stoikov off, no inventory bias
- `MEAN_REVERT_TREND = 1` always-on → catches falling knives in long trends
- Funding rate edge code is COMMENTED OUT in `order_web_counter.py:582-588`
- Spread is too wide for top-of-book MM (`BASE_MULTIPLIER=2 × ATR_medium`)
- POC/VAH/VAL/choch/support_touches indicators computed but never read
- No orderbook-imbalance signal (would need L2 feed in `prediction_module`)
- `POSITION_NO_CHANGE_TIMEOUT` exists in live, NOT simulated → backtest
  optimistic about stuck-position scenarios

Cumulative APR estimate (with realistic ~30% live haircut from backtest):
~33–88% — 50%+ is reachable but requires Phases 1–5 minimum.

---

## Phase 0: Probes (one-time diagnostics)

Validate hypotheses BEFORE making changes. Skip with care.

- 0.1 fill-rate distribution of resting limits at current `BASE_MULTIPLIER=2`
- 0.2 PnL bucketing by `|weighted_trend|` — confirm `|trend|>0.5` buckets are
  net-negative (the mean-revert-in-trend hypothesis)
- 0.3 % of time strategy is in `trend_regime` at `TREND_TRESHOLD=0.8`
- 0.4 PnL split: MM web vs `trend_prevention_web` — which earns?

Deliverable: `scripts/probe_classic_diagnostics.py` + 4-year BTC backtest
report. If 0.4 shows MM web is unprofitable but trend pivot earns, the
priority list below changes.

---

## Phase 1: Min-edge gate (~30 min) — DONE

Stop quoting below break-even.

- `config_btc.ini`: `MIN_EDGE_MULTIPLIER = 1.3` (was 0)
- Verifies clamp at `order_web_counter.py:281-285` already wires `min_edge`
  into `profit_spread = max(min_profit_spread*base_fee, profit_spread, min_edge)`

Validation: regression backtest. Expect fewer trades, higher avg PnL/trade.
Rollback: set to 0.

---

## Phase 2: Inventory skew + asymmetric bias (~2-3h)

Avellaneda–Stoikov is implemented (line 167-174) but disabled.

```ini
INVENTORY_SKEW_FACTOR = 0.7
BIAS_CLOSE_MULTIPLIER = 1.0
BIAS_OPEN_MULTIPLIER  = 0.1
MAX_INVENTORY_RATIO   = 0.8
```

Code change in `order_web_counter.py:270-280`: add hard-rule "no far-side
quote when |q| > MAX_INVENTORY_RATIO".

Validation: distribution of |q| in backtest history. Expect rare |q|>0.5.
Rollback: `INVENTORY_SKEW_FACTOR=0`, `BIAS_*=0.3`.

---

## Phase 3: Regime-aware mean-revert (~3-4h)

`MEAN_REVERT_TREND` becomes a function of weighted trend strength.

- `|trend| < 0.3` → mean-revert ON (current behavior)
- `|trend| > 0.6` → mean-revert OFF (or skip quoting entirely)
- `0.3 ≤ |trend| ≤ 0.6` → symmetric spread, no bias

Add hysteresis: enter trend regime at 0.6, exit at 0.3. New tunable
`TREND_THRESHOLD_LOW`/`_HIGH`. Trim `TREND_TRESHOLD = 0.8` to use as the
hard kill-switch only.

Validation: probe 0.2 (trend bucketing) on patched code. PnL by
|trend| bucket should be ≥ 0 everywhere.
Rollback: revert to `MEAN_REVERT_TREND=1` always-on.

---

## Phase 4: Funding rate adapter (~1 day)

Uncomment `order_web_counter.py:582-588`. Rewrite as DIRECT inventory
target (not trend modifier):

- `funding > +0.02%` → target short bias (collect funding)
- `funding < -0.02%` → target long bias

Add `current_funding_rate` field in `core/enums.py:PredictionResult`,
fetch funding from OKX via `prediction_module`.

Validation: 4-year backtest with historical funding. Expect +5–10% APR
ortho to other phases.

---

## Phase 5: Spread tightening + 1m short-TF + cancel hysteresis (~1 day)

ONLY AFTER Phase 1 (else we quote below break-even at narrow spread).

```ini
BASE_MULTIPLIER = 0.6                 # was 2
SPREAD_ATR_TIMEFRAME = SHORT          # was MEDIUM
SHORT_TIMEFRAME = 1                   # was 60
SIMILAR_COUNTS_TRESHOLD = N           # tune; was 0
SHORT_TIMEFRAME_WEIGHT = 0.20         # down from 0.35 (1m bars are noisier)
MEDIUM_TIMEFRAME_WEIGHT = 0.50        # up to compensate
```

Code change in `order_web_counter.py:630`: re-quote only if
`abs(new_anchor - existing_anchor) > N*tick_size` to preserve queue
position and avoid cancel/replace cost.

Validation: fill-rate up (>10%), trade count 2-5x, net PnL up not down.

---

## Phase 6: POC/VAH/VAL anchors (~1 day)

`PredictionResult.poc_short/medium/long` etc. already exist and are
computed in `prediction_module`. Connect to `OrderWebCounter`:

- bid anchor → `max(current_bid_anchor, val_medium)`
- ask anchor → `min(current_ask_anchor, vah_medium)`
- ladder levels → tied to POC/VAH/VAL

Validation: cluster fill density at ±1 tick around POC/VAH/VAL. If high,
the feature works.

---

## Phase 7: 1s validation (~1-2 days)

Backtest the Phase 1-6 config on 1-second BTC bars (Binance, ~2 yr
available). Compare to 1m run on same window.

Acceptable degradation: 1s result not worse than 1m by more than 30%.
If worse → we optimised under 1m intrabar-walk artefacts; need
re-tuning on 1s.

---

## Phase 8: Paper trading (~1 week)

Live shadow on minimal capital ($100-500/coin). Verify fill rate /
slippage / fee structure match backtest 1s. Only then increase capital.

---

## Out-of-scope (deferred)

These are real edges but architecturally heavy. Address after 50%+ APR
target hit.

- Orderbook imbalance / queue-position-aware quoting (needs L2 feed)
- Cancel-on-momentum tick detector (needs tick data infra)
- `POSITION_NO_CHANGE_TIMEOUT` in trade_simulator (correctness, not edge)
- Realized-vs-predicted vol feedback loop
- MTF-disagreement spread modifier
- VIP-tier rebate negotiation


---

## Implementation Status (live tracking)

| Phase | Code | Config | Validation | Notes |
|-------|------|--------|-----------|-------|
| 0 Probes | not started | — | — | could skip; not blocker for 1-7 |
| 1 Min-edge gate | done | done (3 configs, MIN_EDGE_MULTIPLIER=1.3) | confirmed no-op at current spread | won't bind until Phase 5 spread tightening |
| 2 Inventory skew | done (suppress_*_side at 3 returns) | done (3 configs: SKEW=0.7, BIAS_CLOSE=1.0/OPEN=0.1, MAX_INV=0.8) | unresolved: bit-exact identity to baseline | diagnostic prompt issued; possibly inventory never reaches threshold OR dispatch path issue |
| 3 Regime-aware MR | done (hysteresis + middle zone, mode=2 backward-compat) | done (MEAN_REVERT_TREND=2, REGIME_LOW=0.3 HIGH=0.6) | hysteresis logic unit-tested (12 cases) | needs end-to-end backtest |
| 4 Funding adapter | done (calculate_inventory_adjusted_midprice + funding_skew) | done (FUNDING_TARGET_BIAS=1.0, FUNDING_THRESHOLD=0.0001) | direction logic unit-tested | data pipeline not yet wired (live: OKX endpoint, backtest: needs funding history CSV) |
| 5 Spread tightening | partial: cancel hysteresis done | done (CANCEL_HYSTERESIS_BPS=1.5); BASE_MULTIPLIER/SHORT_TIMEFRAME left to user | hysteresis unit-tested | spread tightening proper needs A/B run after Phase 1+2 validation |
| 6 POC/VAH/VAL anchors | done (val/vah clamps in re-anchor block) | done (POC_ANCHORS_ENABLE=1, TF=MEDIUM) | clamp logic unit-tested (5 cases) | needs end-to-end backtest with VP-rich data |
| 7 1s validation | infra ready | — | one classic_1s_test run done with stale config | re-run needed after Phase 2/3/4/5/6 dispatch confirmed |
| 8 Paper trading | n/a | n/a | not yet | only after 7 |

## Pending data pipeline (Phase 4)

To get full Phase 4 backtest validation, need historical funding data:

1. Fetch from OKX `/api/v5/public/funding-rate-history` (8h cadence per symbol)
2. Save as `historical_funding/funding_BTC.csv` (timestamp, rate)
3. Wire into `prediction_module._build_prediction_for_candle` to populate
   `current_funding_rate` from the most recent funding entry ≤ candle time
4. For live: existing OKX client should already have funding endpoint — verify

Without step 1-3, Phase 4 will run with `current_funding_rate=0` always
(default) and the funding bias will never engage. Code is in place to
activate as soon as data is available.
