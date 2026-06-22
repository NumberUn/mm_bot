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

## 2026-06-15 — SOL deploy: TP-fill grid reset (sim parity, audit §4.1) + grid-log fix folded into git (commit ba7700a)

Restart: **2026-06-15 22:03:49 UTC** (pid 5510, log classic_SOL_1781561028.log,
prod HEAD `ba7700af`). Package = **TP-fill grid reset (sim parity, CODEBASE_AUDIT
§4.1)**: в `main.py` MMBot.update_order_web полностью исполненный take-profit
теперь сбрасывает order web (cancel resting bid/ask через `_cancel_orders_mixed`,
чистка bid/ask_orders, обнуление first_bid/ask_price, last_executed_order=None,
trend_regime=False, очистка take_profit_order) ДО rebuild — зеркалит
sim `_close_position`. Раньше live оставлял трендовую лестницу висеть после
пассивного TP-филла и переподавал её каждую свечу (live↔sim расхождение по
TP-закрытиям). Привязано СТРОГО к client_id тейк-профита → trigger_* flip-edge
(REALISM_AUDIT §B1) не затронут. SL/timeout уже сбрасывались через close_position.

Также в коммит вошёл grid-trace logging fix (no-op при пустом trace_dir +
try/except, чтобы сбой записи трейса не ронял торговый цикл; main.py/
trade_simulator.py прокидывают trace_dir) — раньше жил ТОЛЬКО как SCP-патч.
ВАЖНО: гоча «git pull на проде re-breaks grid-fix» теперь УСТАРЕЛА — фикс в git.

Деплой-механизм (НЕ простой git pull — прод был SCP-управляемым):
прод HEAD был `47c10cf` (−2 коммита) + рабочее дерево сильно расходилось
(main.py 249-стр. дифф от своего HEAD, но == ba7700a за вычетом TP-блока;
grid_trace.py == ba7700a; trade_simulator.py — прод-онли блок SHADOW DISAGREES;
secrets.ini/classic_SOL.ini — боевые прод-локальные; classic_BTC.ini удалён).
По решению Никиты — РЕКОНСИЛИРОВАЛ git-стейт прода к ba7700a:
backup всего → `git stash` → `git merge --ff-only origin/alt-main` (ff
47c10cf..ba7700a; conflicting untracked forensic_order_query.py заархивирован
и убран) → восстановил secrets.ini + classic_SOL.ini из stash (md5 ✓) → re-rm
classic_BTC.ini. Итог: HEAD == ba7700a, код (main/grid_trace/trade_simulator/
forensic) == HEAD, конфиги/секреты прод-локальные сохранены, stash@{0}
оставлен как страховочная сеть. ПОБОЧНО: реконсиляция trade_simulator.py к
ba7700a УБРАЛА прод-онли SHADOW DISAGREES telegram-нотификатор (в git он
удалён как «only noise», 06-11) + добавила shadow trace_dir line; прод-версия
в archive/.../trade_simulator.py.prod (обратимо).

БД: orders_SOL.db → `orders_SOL_pre_tpfix_20260615T220244Z.db` (архив), таблицы
(buy_deals/sell_deals/simulator_deals) пересозданы пустыми (схема та же; в этой
БД нет id/sequence → отдельного last_id для сидинга нет). Логи+грид-трейсы
заархивированы в `archive/pre_tpfix_20260615T215932Z/` (logs_live/*.log.gz,
trace/*.jsonl.gz). pred_cache_SOL...live.db НЕ тронут.

Старт-чеклист (всё зелёное): cancel_all «Cancelling 0 orders» + algo
trigger/conditional 0/0; FEE RATES с биржи maker 0.0002 / taker 0.0005 (не
дефолты); первый web У РЫНКА — current_price 74.52, first_bid 73.41 / first_ask
75.31 (±~1.3%, БЕЗ смещения; «+$1000» был BTC-сигнатурой); all_orders:16
стабильно; grid_trace_{live,shadow}.jsonl пересозданы свежими (hardened
grid_trace работает); ноль Traceback/51016/clearing/RESYNC/mismatch.
ПОЗИЦИЯ: REST get_position = NONE/flat (баланс $438.61 USDT), а НЕ ожидавшиеся
~−0.54 SOL — позиция закрылась в ходе прошлого рана (pid 2802); бот корректно
синкнулся с биржей (flat=flat, mismatch тривиально 0). Не регрессия.
orphan_probe_prod.py НЕ применим к SOL (стейл BTC-эры: отдаёт цены ~63564 / ts
Jun-12); orphan-проверка через бота — check_ghost_orders → all_orders:16 без
флагов.

T0 нового compliance-окна = **2026-06-15 22:03:49 UTC**. Прогнать compliance-скилл
на SOL после ≥24h (после 2026-06-16 ~22:05 UTC), `--server 95.40.42.40`, чтобы
подтвердить, что расхождение по TP-закрытиям (§4.1) уменьшилось.

---

## 2026-06-18 — SOL redeploy: trigger_open avgPx recording (+ Hyperliquid switch)

**Restart: 2026-06-18 11:02:36 UTC** (pid **4735**, log `classic_SOL_1781780556.log`,
config `classic_SOL_1781780556.ini`, LEVERAGE 1). Прод HEAD **`0353df64`** (ветка
alt-main; было ba7700af). Чистый стоп прошлого инстанса (pid 1102) через
`stop_live_multi.sh classic_SOL` — graceful SIGTERM, мёртв за 5с. БД НЕ чистили.

**Package = «TP-fill grid reset + trigger_open avgPx recording»** — но TP-fill уже
был на проде (ba7700a), так что фактическая новизна этого деплоя:
- `clients/okx.py` (`f6d6f46`): trigger_open algo-филлы пишут **child avgPx**
  (реальный VWAP дочернего ордера из канала `orders`, раньше выбрасывался на
  `algoId!=''`) вместо `actualPx` (триггер-референс) → чинит инфляцию дневного
  отчёта (replay −18.34 vs OKX −9.81). Loud-WARN fallback на actualPx, если
  child-пуш ещё не пришёл. ТАЙМИНГ-ДОПУЩЕНИЕ: child orders-пуш до algo-пуша.
- `main.py`+`clients/hyperliquid.py`+`clients/hl_signing.py` (`0353df6`): опц.
  Hyperliquid-клиент за `settings['EXCHANGE']`. ⚠️ исходный незакоммиченный
  main.py имел **top-level** `from clients.hyperliquid import HyperliquidClient`,
  а на проде НЕТ eth_account/eth_utils/msgpack → положил бы SOL-бота при старте.
  Перевёл импорт в **lazy** (внутрь ветки hl) — okx-путь пакеты не требует.
  Проверено на проде: `import main` с classic_SOL.ini = OK.
- CODEBASE_AUDIT_2026-06-15.md в этот деплой НЕ входил (уже в git, 82c2daf).

**Старт-чеклист (всё зелёное):** cancel_all «Cancelling 0 orders» + cancel_all_algo
0/0; FEE RATES с биржи maker 0.0002 / taker 0.0005 (не дефолты); первый web У
РЫНКА — first_bid 70.87 / first_ask 72.05 (mid ~71.46, симметрично, без смещения);
Position REST = NONE/flat (баланс **428.80 USDT**), RESYNC mismatch 0 (flat==flat);
check_ghost_orders → all_orders:16 без флагов; ноль Traceback/51016/clearing.

**ВАЛИДАЦИЯ avgPx-фикса — АРМИРОВАНА, ждёт первого trigger_open после рестарта**
(trend-входы редки; b3-эра: 8 trend-входов / 44 триггера / 1 филл):
- (а) мониторить «WARN algo fill … child avgPx not seen»: если на большинстве
  trigger_open → child-пуш приходит ПОСЛЕ algo-пуша → фикс падает в fallback на
  actualPx → нужен retry/defer. На момент рестарта trigger_open ещё не было.
- (б) на первом trigger_open: сверить записанную цену в buy/sell_deals по order_id
  с child avgPx через `forensic_okx_query.py` (должно совпасть, НЕ actualPx).
- (в) после окна — compliance-скилл на SOL: replay/real_pnl должен трекать OKX
  realized без ~2× инфляции на trigger_open-эпизодах.

**Откат:** `git revert f6d6f46 0353df6` + redeploy ba7700a + рестарт.

---

## 2026-06-18 (вечер) — SOL redeploy: effective-TP web reset (main.py)

**Restart: 2026-06-18 19:24:33 UTC** (pid **7353**, log `classic_SOL_1781810673.log`,
config `classic_SOL_1781810673.ini`, LEVERAGE 1). Прод HEAD **`b9c6a659`** (было
0353df64). Чистый стоп прошлого инстанса (pid 4735) через `stop_live_multi.sh
classic_SOL` (graceful 5с). БД НЕ чистили (85 buy / 11 sell сохранены).

**Package = «effective-TP web reset + trigger_open avgPx recording».** avgPx
(okx.py `f6d6f46`) уже был на проде с дневного деплоя; НОВОЕ здесь — main.py
`b9c6a65`:
- `update_order_web` теперь сбрасывает сетку + выходит из тренда на **ЭФФЕКТИВНОМ**
  ТП, робастно к потерянному client_id ТП. Проблема: ТП живёт в
  `take_profit_order`, при быстром каскаде `check_takeprofit` отменяет/переставляет
  ТП → филл приходит с несовпадающим id, `get_order_subtype` пишет reason
  'limit order' → старый client_id-reset промахивался → остаточная close-лестница
  ПЕРЕВОРАЧИВАЛА позицию (replay 2026-06-18 deals 60→61/62: +0.22/+0.44), веб ждал
  минуту. Теперь: полностью исполненный *limit* НЕ из web-списков (`matched_in_web`
  False) + позиция ~флэт (`abs(get_position) ≤ 2·step_size`) → `_effective_tp` →
  reset как sim `_close_position` + немедленный пересчёт. Заскоуплено под out-of-web
  филлы → in-web mid-sweep флип (B1-edge, REALISM_AUDIT §B1) НЕ трогается.
- Лог-маркер на ТП-закрытии: `Trend close -> grid reset + exit trend (sim parity;
  tp_id_match=.. effective_tp=..); fresh rebuild`.

Деплой: `git pull --ff-only` 0353df64→b9c6a659, конфиги/секреты прод-локальные не
тронуты (incoming не касается live_configs); py_compile OK; `import main` с
classic_SOL.ini = OK (lazy HL-import цел). Проверено `get_position()`→скаляр
(`position['amount']`), `instrument['step_size']` валиден → `_pos_now` на каждом
филле не падает.

**Старт-чеклист (всё зелёное):** cancel_all «Cancelling 0 orders» + cancel_all_algo
0/0; FEE RATES с биржи maker 0.0002/taker 0.0005; первый web У РЫНКА bid 67.85/ask
69.48 (mid ~68.66, симметрично); Position REST NONE/flat (баланс **426.17 USDT**),
RESYNC mismatch 0; check_ghost_orders all_orders:16; ноль Traceback/51016/clearing;
ложных resetов 0, avgPx WARN 0.

**ВАЛИДАЦИЯ — event-gated, ждёт событий:**
- effective-TP (main.py): на первом ТП-закрытии ждём строку `Trend close -> grid
  reset + exit trend (... effective_tp=...)` + немедленный rebuild; особенно кейс
  reason 'limit order' (теперь effective_tp=True всё равно триггерит). НЕ должно
  быть reset на обычных in-web trigger_limit филлах (B1 mid-sweep флип сохраняется).
  Если reset на каждом мелком лестничном филле — баг.
- avgPx (okx.py): WARN «child avgPx not seen» на большинстве trigger_open → child
  push после algo push → доложить. На первом trigger_open — forensic-сверка.
- compliance-скилл на SOL (`--server 95.40.42.40`) после окна (≥24h, после
  2026-06-19 ~19:25 UTC): ТП-закрытия должны матчиться (live сбрасывает+пересобирает
  как sim), trigger_open-цены = OKX VWAP.

**Откат:** `git revert b9c6a65` (+ при необходимости f6d6f46/0353df6) + redeploy
0353df6 + рестарт.

---

## 2026-06-21 — BTC trend-only champion deploy (НОВЫЙ IP 95.40.15.149, SOL retired)

**TS:** 2026-06-21 13:52:43 UTC · **pid:** 2517 · **HEAD:** `ed6177a` (alt-main) ·
**IP:** `95.40.15.149` · **log:** `logs/live/classic_BTC_1782049963.log`

**Модель:** trend-only `champion_b` (report **1782037507**: +248% / PF **1.18** /
DD **15.86%** на ЧЕСТНОМ симе — stale-anchor rebuild откатан, `last_prediction=None`
закомментирован). **MM_WEB_ENABLE=0** → бот торгует ТОЛЬКО в трендовом режиме, вне
тренда стоит ПЛОСКО (норма). LEVERAGE **1**, ТЕСТОВЫЙ деплой (малый размер).
Ключевые параметры: OOW 10, TREND_ORDER_WEB_DEPTH 16, SL_MULT 0.4235, TP_MULT 1.6844,
TREND_TRESHOLD 0.3735, TREND_EXIT_FACTOR 0.8529, TREND_REGIME_GAIN 1.2303, TF-веса
0.6434/0.2183/0.5396/0.6744, TRESHOLD_DISTANCE SHORT, VCA 0.30.

**Сервер:** «новый прод» 95.40.15.149 = ТОТ ЖЕ AWS HK box (internal `ip-172-31-44-14`);
публичный IP сменился `18.167.90.81`/`95.40.42.40` → `95.40.15.149`. Старый IP
95.40.42.40 больше не отвечает. Деплой = `git pull --ff-only` (b9c6a65 → ed6177a),
не чистый провижн. secrets.ini не тронут.

**SOL retired:** pid 1177 остановлен через `stop_live_multi.sh` (graceful: «All orders
cancelled», 0 открытых ордеров, аккаунт ПЛОСКИЙ — imr/mmr 0, availBal 426.24 USDT).
Конфиг → `classic_SOL.ini.disabled` (обратимо). SOL крутился сломанным (KeyError
`'amount_usd'` в manage_stop_loss + stale WS candles) — ещё один повод ретайра.

**Автозапуск:** daily reboot `0 0 * * *` + `@reboot start_live_multi.sh` СНОВА АКТИВНЫ
(в памяти были закомментированы 2026-06-15 — пользователь вернул). `live_configs/*.ini`
теперь = только `classic_BTC.ini` → ребут поднимет ТОЛЬКО BTC (проверено `--dry-run`).

**Старт-чеклист (всё зелёное):** cancel_all_algo 0/0; FEE RATES с биржи maker
0.0002/taker 0.0005; check_ghost_orders `all_orders: 0` (orphan чисто); реальный
баланс **426.24 USDT**; bootstrap свечей с биржи (~66k 1m, historical CSV не нужны);
ноль Traceback/51016/CRITICAL (единственный «51016» — ложное совпадение цифр во
float). «First bid/ask: 0» — норма для trend-only/MM-off в плоском состоянии.

**TODO:** compliance-скилл на BTC (`--server 95.40.15.149`) после окна (≥24h, после
2026-06-22 ~14:00 UTC) — сверить live↔sim (честный сим: ТП-сброс без немедленного
rebuild). Latent: main.py:1549 `position['amount_usd']` падал на SOL — проверить, не
триггерится ли на BTC (champion имеет тренд-входы со stop_loss).

**Откат:** `git revert` коммитов 199c83a/7aa26ca/b97fa77/ed6177a + redeploy прежнего
+ рестарт; вернуть `classic_SOL.ini.disabled` → `classic_SOL.ini` для возврата SOL.

---

## 2026-06-22 — BTC замена чемпиона на trend_v2_c iter4 (ТЕСТ переноса EDGE)

**TS:** 2026-06-22 08:17:21 UTC · **pid:** 2888 · **HEAD:** `0f03e87` (alt-main) ·
**IP:** `95.40.15.149` · **log:** `logs/live/classic_BTC_1782116241.log`

**Config:** `trend_v2_c iter4` (tuning_state_trend_v2_c/best_config.ini → champion_trend_v2_c.ini):
sim **+3854% / PF 1.1451 / DD 13.72%**, trend-only (MM off), TREND_TRESHOLD **0.354**,
LEVERAGE 1.

**⚠️ ЭТО ТЕСТ, return sim-inflated:** +3854% = compound ВЫСОКОГО ОБОРОТА (низкий
TREND_TRESHOLD 0.354 → больше тренд-входов); в live такой return НЕ ожидается. Тест
проверяет **перенос EDGE**: live **PF / win-rate** и **долю комиссий** (оборот выше
чемпиона +248% → fee-риск). НЕ смотреть на return — смотреть PF/WR/fees.

**13 дельт vs +248% чемпиона:** TF-веса 0.6396/0.2330/0.5370/0.6932,
PROFIT_ORDER_WEB_MULTIPLIER 0.5270, SUP_RES_MIN_STEP 6.0, CLOSE_START_TRESHOLD 0.8394,
TREND_TRESHOLD 0.3735→0.3539, TREND_EXIT_FACTOR 0.8307, VOL_THRESHOLD 1.1971→0.8454,
TREND_REGIME_GAIN 1.1234, STOP_LOSS_MULTIPLIER 0.4235→**0.4031** (туже), TAKE_PROFIT_MULTIPLIER
1.6844→**1.5949**.

**Прежний чемпион (+248% / PF 1.17)** в `champ_archive/classic_BTC_champ248_20260622T081455Z.ini`
для отката.

**Деплой:** git pull --ff-only (ed6177a → 0f03e87, через 7fca970), py_compile main.py
clients/okx.py OK, secrets не тронут. Прежний BTC был pid 1102 (поднялся @reboot после
daily-reboot 00:00 UTC — durability подтверждена), остановлен gracefully (0 ордеров,
clean cleanup), мёртв; рестарт → pid 2888.

**Старт-чеклист (всё зелёное):** cancel_all_algo 0/0; FEE RATES с биржи maker 0.0002/taker
0.0005; check_ghost_orders `all_orders: 0` (orphan чисто); «historical data ready»; реальный
баланс **426.24 USDT**, imr/mmr 0 (плоско); ноль Traceback/51016/CRITICAL (единственное
совпадение — лог-строка `Position {... 'amount_usd': 0 ...}`, не ошибка). «First bid/ask»
ещё нет — норма для trend-only/MM-off в плоском. **NB:** position-dict BTC СОДЕРЖИТ
`amount_usd` → SOL-style KeyError на manage_stop_loss BTC НЕ грозит.

**TODO compliance:** после набора окна (≥24h, после 2026-06-23 ~08:20 UTC) — прогон
compliance на BTC `--server 95.40.15.149`. Сравнить live **PF и WR с sim**; если live
**PF < 1** ИЛИ комиссии съедают edge (доля fee высока из-за оборота) → **откат** на
архивированного +248% чемпиона.

**Откат:** восстановить `champ_archive/classic_BTC_champ248_20260622T081455Z.ini` →
`live_configs/classic_BTC.ini`, stop_live_multi.sh classic_BTC + рестарт.
