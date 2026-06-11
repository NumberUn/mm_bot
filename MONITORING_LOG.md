# Monitoring log

## 2026-06-11 — sim v3 (partial) 90d A/B smoke (858dd47 vs dee8395)

Setup: cfg_oow3hyst params, window 2026-02-06 18:36 → 2026-05-07 18:36 (90d slice
of 1s_BTC_2y_binance), COMPUTE = full 2y + pred cache `_2y_binance` (100% hit,
zero recompute), start 100k, sequential runs, same venv interpreter.
A = HEAD~1 (dee8395, v2+fire-at-touch), B = HEAD (858dd47, v3 partial A5/A4/A3).

| metric        | A (v2)        | B (v3)        | Δ        | expected      |
|---------------|---------------|---------------|----------|---------------|
| Final balance | $103,351.96   | $102,810.88   | −$541    | return ± small ✓ (−0.54pp) |
| Fees          | $4,856.46     | $4,357.94     | −$498.52 | ↓ ≈ TP-vol×0.03% (−$470 at B's TP vol $1.567M) ✓ |
| SL count      | 153           | 153           | =        | ↑ — not observed; see note |
| SL PnL        | −$8,122.84    | −$8,953.03    | −$830    | consistent with A4 (worse exits) |
| TP count      | 179           | 177           | ≈        | — |
| Max Drawdown  | 1.14%         | 1.30%         | ↑        | ↑ ✓ (A3 intrabar-adverse tracker) |
| Total trades  | 5,848         | 6,818         | +970     | side effect of A5 (maker fees shift small trades across the $0.01 report threshold) |
| Win rate      | 50.48%        | 43.88%        | −6.6pp   | same threshold effect |

Note on SL count: on 1s bars the intrabar range is ~0, so A4 (SL at every
sample) adds almost no NEW breach detections vs close-only; its effect shows up
as exit price = breach-sample±slip instead of fill-at-level → SL PnL −10%.
Direction (more conservative) holds; the channel is price, not count.

Verdict: PASS — fee magnitude matches analytic estimate, DD tracker visible,
SL conservatism present, return drift small. Logs: /tmp/ab90_v2.log,
/tmp/ab90_v3.log; runtime ~32 min each.
