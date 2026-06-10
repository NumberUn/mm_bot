# Аудит кодовой базы `mm_position_bot` — 2026-06-10

Повторный аудит (предыдущий: `CODEBASE_AUDIT_2026-05-22.md`). Скоуп: весь репозиторий без `venv/`, `.claude/worktrees/`, `__pycache__/`, runtime state. Все утверждения проверены по коду (file:line).

---

## 1. Сводка

С прошлого аудита — 48 коммитов за 3 недели, очень высокая velocity. Профиль проекта сместился: **research-контур стал заметно честнее и сильнее, live-движок остался на прежнем уровне надёжности**. Ядро выросло до ~15 900 строк (main.py 1946→2271, trade_simulator.py 2936→3211, prediction_module.py 1219→1465, order_web_counter.py 1057→1133).

Главные достижения периода:
- **Compliance live↔sim: с 24% до 95.6% совпадений fill-событий** (runs/compliance_*: 2026-06-07 — 17/69 @60s; 2026-06-09 — 22/23 @60s). Это результат системной работы: grid_trace, find_divergence, compare_deals_canonical, форензика прод-ордеров.
- Trigger-ордера переведены на родной OKX algo endpoint (place/amend/cancel + WS `orders-algo`, okx.py:1950–2050, 956, 1614) с cleanup исполненных algo-ордеров и regenerate client_id при place fail.
- Серия lookahead-фиксов: kill 1-candle lookahead в run_simulation, CHoCH без `center=True`, POC-окна batch==incremental, multi-thread race на DF-reference (prediction_module.py:942–961).
- Политика «no silent fallbacks» частично внедрена: fit_price/fit_size strict (okx.py:394–433), строгая запись 67 полей в live pred_cache с Telegram-алертом (main.py:1601–1690), ValueError на NaN funding.
- Тюнер: dedup триалов, recover checkpoints, reeval_tuning_state, champion-консолидация.

Главная проблема не изменилась: **P0 прошлого аудита практически не тронут**, а оптимистичная fill-модель симулятора теперь стала основным источником риска принятия решений — чемпионы с Calmar 276–430 отобраны на модели, которая признана завышающей (см. §3.1).

---

## 2. Live-статус

- В проде: `live_configs/classic_BTC.ini`, BTC, LEVERAGE=1, баланс ~$425–470 USDT, DD-halt $102 (automation/bot_state.json). Малый размер — осознанный поведенческий тест.
- Активный тюнинг: oow3h_refine a/b/c (sim_state обновлён 10.06 07:39).
- Режим: `MM_WEB_ENABLE=0` → **trend-prevention only** (order_web_counter.py:153, 834–835). Classic-MM ветка (Phase 2–6 плана) по-прежнему не активирована и не тюнилась в проде. Это осознанно и задокументировано в коде, но переход на MM_WEB_ENABLE=1 потребует отдельного тюнинга непродюнингованных параметров.

---

## 3. Критические находки

### 3.1 Fill-модель: лимитная нога пессимистична, триггерная — оптимистична
- Лимитные fills — **пессимистичны** (поправка к первой версии этого пункта): строгое пересечение (`<`/`>`), касание ≠ fill (back-of-queue допущение), исполнение по limit-цене даже когда touch-цена выгоднее (trade_simulator.py:595–700). Это осознанная компенсация отсутствия queue-модели.
- Trigger fill (production-путь в trend-only) — был **оптимистичен**: `min(order.price, current_price)`, в коде был помечен «optimistic clamp». В live trigger → **market order** (`orderPx=-1`, okx.py:1979) по стакану со spread+slippage. **Исправлено 10.06 (v2, fire-at-touch)**: первая версия фикса (`current_price ± SLIPPAGE`) бронировала входы по интрабарному сэмплу (high/low бара) вместо уровня триггера — на быстрых барах вся лестница trigger_open входила по экстремуму (~размах бара вместо ~2bps), что перевернуло +3329%/2y конфиг в минус. Итоговая семантика: база = `trigger_price` при пересечении внутри бара, `open` при гэпе через уровень на open-step; слиппедж против трейдера поверх. Чемпионы, оттюненные до фикса, требуют пере-eval перепрогоном.
- Ликвидность бесконечна: full fill любого размера (execute_order, :999), partial fills нет → источник compound-артефакта ($769M).
- Сам проект это признаёт: `config_b4_classic_med.meta.txt` — «in-sim balance is fill-model inflated ($769M from $100k … NOT a real return expectation)».
- Следствие: **Calmar 276 (fx2) и 430 (oow3h) — метрики модели, не рынка**. Тюнер систематически отбирает конфиги, эксплуатирующие оптимизм fill-модели (max количество fills). Event-level compliance 96% не закрывает это: совпадение событий ≠ совпадение цен исполнения и размеров.

### 3.2 Состояние позиции в live может разойтись с биржей
- Позиция обновляется только инкрементально из WS-fills; `get_http_position` вызывается один раз в `__init__`. **Исправлено 10.06**: периодический REST-resync в ghost-цикле (~раз в минуту, только в «тихом окне» ≥5s без изменений позиции), при расхождении ≥ лота — adopt REST + Telegram-алерт.
- `close_position` обнуляет `position['amount']=0` локально до подтверждения исполнения. Смягчающий факт: market-close уже шёл с `reduceOnly=True` (повторное закрытие не может перевернуть позицию). **Исправлено 10.06**: добавлена `_verify_position_closed` — REST-проверка через 3s, восстановление состояния + алерт, если позиция реально не закрылась.
- При `restart_ws=True` задачи, отправленные на биржу без полученного ответа, остаются в queue и будут отправлены повторно после reconnect (okx.py orders_processing_loop) — сценарий двойного выставления. **НЕ исправлено** (требует редизайна очереди: idempotency по client_id).
- `check_ghost_orders` не видел algo-ордера. **Исправлено 10.06**: `_get_all_algo_orders_async` (orders-algo-pending) + отмена ghost-algo через cancel-algos.
- Amend algo при смене side / после исполнения: ошибка только логировалась, `o.to_change` залипал навсегда. **Исправлено 10.06**: amend-fail → deferred cancel старого id + чистый re-place с новым id.

### 3.3 P0 прошлого аудита: не сделано
| Пункт | Статус |
|---|---|
| Busy-loop `time.sleep(0.0001)` в async manage_orders | НЕ исправлен — это межпоточный queue-мост (order_loop в другом потоке), нужен редизайн, не патч |
| Bare except | **Исправлены 10.06**: все 5 → `except Exception` (+ лог причины в orders_processing_loop и _ping) |
| 5 event loops на 4 потока + module-level uvloop policy | НЕ исправлен (okx.py:26, 65, 1854–1884) |
| Хардкод комиссий 0.0002/0.0005 | **Исправлено 10.06**: `update_fee_rates()` тянет trade-fee с биржи при старте (3 попытки, при неудаче — дефолты + громкий WARN) |
| `time.sleep(86400)` в run() | На месте (main.py:2229) |
| logging вместо print | Нет ни одного `import logging` в ядре |
| Тесты ядра (main, owc, okx, simulator, prediction) | 0 строк; CI нет |
| Схема конфига (pydantic) | Нет |
| Stale `last_executed_order` после trigger fill (docs §4) | **Исправлен** (638f6f7): algo-fills в web-листах идут через cleanup/rebuild, анкер чистится; якорение делегировано shadow-sim state (main.py:1255). Docs §4 обновлён 10.06 |

### 3.4 `@try_exc_regular` нейтрализует «no silent fallbacks»
Декоратор (core/wrappers.py:16–26) ловит все исключения, печатает и **возвращает None**. Им обёрнуты в т.ч. `fit_price`/`fit_size` — строгие ValueError внутри превращаются в silent None снаружи. **Частично исправлено 10.06**: декоратор снят с `fit_price`/`fit_size`; остальные strict-функции под декоратором — проверить по мере надобности. Политика декларирована, но на уровне декоратора отменена. Также: `_directional_normalize_from_extremes` → `return 0.0` (market_extremes_calculator.py:268–277), atr/pv_ratio fallback на 1.0 (prediction_module.py:1091, 1100) маскирует вырожденные данные.

### 3.5 Две схемы prediction-кеша
`prediction_cache.py` (legacy, 17 колонок, агрегированные скоры) vs `PredictionCacheDB` v2 в trade_simulator.py:2527 (динамическая схема из 65+ prediction_fields). Legacy содержит мёртвый код: `ensure_up_to_date` обращается к несуществующему `prediction_module.candles_df` (скрытый AttributeError), `get_prediction_by_ts` теряет `start_price`. Миграций нет.

### 3.6 Прочее (подтверждено)
- Двойной путь триггеров: `check_for_triggers` (main.py:1507) сосуществует с `_manage_algo_order` (main.py:1993) — риск дублирования сигнала при ордере с `trigger_price` и `is_algo_order`.
- `_manage_algo_order` — sync HTTP внутри async-пути: event loop замораживается на 50–200 мс на каждый REST-вызов.
- ~~Cooldown atr_short vs atr_global~~ — ложная тревога первой версии аудита: `_activate_cooldown` и `_check_cooldown` оба используют `atr_short`, консистентно (`atr_global` — только дистанция SL/TP, другая величина).
- Мёртвый double-`if stoploss_treshold` (trade_simulator.py:930, 933).
- `database.py`: f-string SQL (:86, 423, 439), захардкоженный `'2025-'` в логе (:46), `try_exc_regular` на insert'ах.
- `PocProfileStrategy`: `POC_LOOKBACK_CANDLES`/`POC_PRICE_BINS`/`POC_VALUE_AREA_PCT` unused — тюнить их бессмысленно.
- binance.py — только скачивание свечей; hype.py — неподключённый PoC. Single-exchange dependency сохраняется.

---

## 4. Сильные стороны (вне прошлого списка)

- **Compliance-методология** — лучшее, что появилось: канонические CSV сделок, 3-way matching c tolerance sweep, divergence-trace по causal-секциям (state_in→prediction→trade_params→calc_chain→grid), форензика прода без рестарта бота (orphan_probe, forensic_okx_query). От 24% к 96% совпадений за 3 недели — это работающий процесс, а не разовая акция.
- **Детерминизм симулятора** подтверждён bit-exact воспроизведением (3× идентичный результат $161,811.36 / 8527 сделок).
- **Research-цикл** seed→coarse→refine→champion→deploy полуавтоматизирован: тюнер со state/checkpoints/dedup, health+watchdog+TG-мониторинг, reeval ретроспективно.
- Lookahead-дисциплина в prediction_module сейчас на хорошем уровне (upper_bound per-frame, инкрементальные пути выровнены с batch по EMA/BB/POC/CHoCH/touches).
- Ops-зрелость: stagger start, reseed с бекапами `_pre_reseed_*`, DD-halt в live.

---

## 5. Гигиена репозитория

В корне: ~2.5 GB исторических CSV, ~1.8 GB pred_cache (6 вариантов + .bak, binval/algowire вероятно устарели), 30 каталогов tuning_state_* (половина — бекапы), 27 sim_state, 19 compliance-runs (актуальны 2–3 последних), ~17 разовых скриптов в scripts/, `test.py`-заглушка. Работе не мешает, но порог входа и шум при поиске растут.

---

## 6. Рекомендации (приоритет — деньги, не красота)

**Блокирует масштабирование капитала:**

1. **Пессимизация fill-модели + ретюнинг.** Trigger fill = worst(touched price, market slippage model), partial fills по объёму бара, опционально queue-penalty. После этого — пере-eval чемпионов (reeval_tuning_state уже умеет). Пока этого нет, Calmar 276–430 нельзя использовать для решения о размере. Это прямое продолжение compliance-работы: события совпали, теперь должны совпасть цены/размеры.
2. **State-sync live:** (а) REST-resync позиции и ордеров после каждого WS-reconnect; (б) не обнулять позицию в `close_position` до подтверждения fill; (в) ~~включить algo-ордера в ghost-check~~ — сделано 10.06 (`_get_all_algo_orders_async` + cancel в check_ghost_orders); (г) ~~сброс `last_executed_order`~~ — уже был реализован (638f6f7), docs §4 обновлён.

**Сильно желательно (1–2 недели):**

3. Убрать busy-loop (`await asyncio.wait_for(queue.get(), timeout)`), bare except → конкретные исключения, вынести REST из async-пути (`asyncio.to_thread`).
4. Снять `@try_exc_regular` с fit_price/fit_size и других strict-функций — либо decorator с re-raise списком.
5. Комиссии с биржи (`/api/v5/account/fee-rate`) на старте + в конфиг симулятора.
6. Минимальный CI: pytest (хотя бы regression incremental==batch для prediction_module + fill-кейсы симулятора) + ruff. Это дешёвая страховка перед ретюнингом из п.1.

**Фоном:** logging вместо print, единая схема pred_cache (выпилить legacy prediction_cache.py), уборка корня (data/, caches/, archive/), удалить test.py.

---

## 7. Оценка

| Подсистема | 2026-05-22 | 2026-06-10 |
|---|---|---|
| Research-цикл и compliance | 3.5/5 | **4.5/5** |
| Сигнальный слой (prediction) | 3/5 | 3.5/5 |
| Live-движок (надёжность) | 2.5/5 | 2.5/5 |
| Симулятор (честность fill) | 2.5/5 | 2.5/5 (события ✓, цены ✗) |
| Тесты/CI | 1/5 | 1/5 |
| **Итог** | **3/5** | **3.25/5** |

Проект жив, дисциплинирован и движется в правильную сторону — редкий случай, когда расхождение live↔sim не игнорируют, а системно загоняют к нулю. Но сейчас он стоит на развилке: продолжать тюнить на льстящей fill-модели (накапливая «бумажный» edge) или потратить 1–2 недели на пессимизацию модели и state-sync. Первое — путь к дорогому разочарованию при увеличении размера; второе делает цифры тюнера пригодными для решений о капитале. Всё остальное (logging, декомпозиция монолитов, тесты широким фронтом) — важно, но не блокирует.
