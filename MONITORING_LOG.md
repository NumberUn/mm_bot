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

## 2026-06-11 — deploy C1+R2+C2 package (commits afd6cd0, 3a30cf7, 2d6fe2e)

Restart: **2026-06-11 20:04:48 UTC** (pid 12581, log classic_BTC_1781208299.log,
COMPLIANCE_GRID_TRACE_DIR on). This timestamp = конец окна для текущего
compliance-сравнения (предыдущий рестарт 14:25 UTC → окно 14:25→20:04).
Package: C1 [SYNC] close+cooldown sync removed (alert-only SHADOW DISAGREES);
R2 batch_orders_response 4 global resets dropped + janitor>64; C2 post-close
immediate web rebuild (live `_verify_position_closed` + `_cooldown_end_rebuild`,
sim cooldown-end bar mirror). Smoke window: 30-60 min, criteria in task; full
criterion: 24h zero 51016 outside legit scenarios, zero clearing storms.

## 2026-06-12 — v3-era deploy: combov3 iter3 champion + clean DB (commits 8330bb7, 1e0060f, c48b35b)

Restart: **2026-06-12 09:22:24 UTC** (pid 6342, log classic_BTC_1781256144.log).
This timestamp = T0 нового compliance-окна (≥24h, новый код, чистая база).
Package: A6 sim taker_fill — marketable-at-open limits платят taker (8330bb7);
shadow sim seeds last_executed_order=None — parity с local replay, убирает
stale-DB якорь +$1060 на init (1e0060f); config combov3_refine_a iter_3:
BASE_MULTIPLIER 3.7803 -> 4.0, Calmar 234.68 @ v3 honest fill (c48b35b).
DB: orders_BTC.db -> orders_BTC_pre_v3era_1781256116.db (архив, форензика);
таблицы пересозданы пустыми, last_id seed 0 — безопасно: старт сделал
cancel_all (0) + cancel_all_algo (0), биржа была чистой. Прод = 95.40.42.40.
Старт-чеклист: FEE RATES 0.0002/0.0005 с биржи OK; первый веб у рынка
(bid 63258.84 / ask 63928.31 @ px 63668) — БЕЗ +1000$ смещения; RESYNC
mismatch 0; orphan_probe: 16/16 ордеров принадлежат текущему вебу, algo 0;
ошибок (Traceback/51016/clearing) 0. Re-eval iter3 на финальном коде запущен
локально (session combov3_releval) = базлайн v3.1; combov3-треки НЕ
перезапущены — решение по lineage за Никитой. Compliance-скилл запускать
после 2026-06-13 09:25 UTC c --server 95.40.42.40 (дефолт скилла
18.167.90.81 устарел — таймаут). Ожидания: sync-echo 0, storm 0, clean ≥95%,
A size-parity 0 (remainder-floor f275110), B со знаковой конвенцией
(live−sim)/sim (4dbf187), D shadow init-якорь паритет (1e0060f), E органика
~1-2 флипа/день — контрольное число для решения по dwell-окну.

### 2026-06-12 — v3.1 baseline (re-eval iter3 на финальном коде)

Полный 2y-1s прогон best_config combov3_refine_a iter_3 на коде c48b35bd
(включая A6 taker_fill): final $457,281.57 (+357.28%), DD 1.54%, PF 3.94,
WR 27.71%, SL 1334 / TP 7299 / timeouts 0. **Calmar v3.1 = 232.001**
(iter3 pre-A6: 234.675, дельта −1.14% — чистый эффект A6, в норме).
Это новый базлайн lineage; решение продолжать/ресидить треки — за Никитой,
треки не перезапущены. Лог: logs/sim_combov3_releval_best_config_full_1781255733.log.

## 2026-06-12 — deploy size-фиксов (commits e491f8c, 66f3591)

Restart: **2026-06-12 19:13:39 UTC** (pid 12174, log classic_BTC_1781291619.log,
prod HEAD 66f35919). Package: native position из контрактного 'pos' (Decimal,
без floor) в HTTP+WS путях + raw /positions row в лог (root 2 сайз-форензики);
атомарный in-flight guard на algo place/amend + cancel→51400 = DOUBLE-FILL
SUSPECT → форс resync позиции (root 1). Init: cancel 0/0, FEE 0.0002/0.0005,
ошибок 0; raw /positions row НЕ напечатан — биржа флэт (OKX не отдаёт нулевые
позиции), проверка «остаток без съедания» отложена до первой ненулевой позиции.
Смоук 1-2h: на первом флипе — ноль двойных POST одного algoClOrdId, 51016=0,
clearing=0; 51400→RESYNC ≤15s если случится. База НЕ чистилась (та же эра).

## 2026-06-12 — deploy M2 candle-close ordering (commit b02c50f)

Restart: **2026-06-12 20:01:37 UTC** (pid 13124, log classic_BTC_1781294497.log,
prod HEAD b02c50f9). M2: extend всех закрывшихся TF → ОДИН rebuild (было:
rebuild в цикле по TF → первый билд каждой :15/:30/:45/:00 минуты на stale
medium/long/global; intra-minute скачок long на 10/10 часовых границ окна
06-12). Смоук: на ближайших границах часа — один вариант предикшена на минуту,
long свежий в первом билде; мультивариантные кластеры исчезают. M1 (скилл,
02c extremes-floor 60d) — в регрессе, коммит после зелёного прогона.
Size-фиксы e491f8c/66f3591 в проде с 19:13:39 (raw pos row — ждёт первой
ненулевой позиции). Мини-компплаенс 24h — после обоих фиксов.
