# Фундаментальный аудит кодовой базы `mm_position_bot`

Дата: 2026-05-22  
Скоуп: весь репозиторий за исключением `.claude/worktrees/`, `venv/`, `__pycache__/`, runtime state (`.sim_state_*`, `automation/`, `logs/`).

---

## 1. Краткая сводка

Это рабочий MM-бот для OKX perpetual swaps с собственным симулятором, рассчитанным «зеркалить» живое исполнение для бэктестов. Архитектурно проект тяготеет к серьёзному инструменту: есть полиморфные стратегии (`BaseStrategy` + 5 наследников), общий `OrderWebCounter` для live и sim, явные guards против lookahead-биаса в `prediction_module.py`, дисциплинированный план развития (`PLAN_CLASSIC_50PCT.md`) и документ-расхождение `docs/REAL_VS_SIMULATOR_ORDER_LOGIC.md`. Это уже выше среднего уровня для исследовательского HFT-кода.

Одновременно проект несёт груз быстрого роста: пять файлов (`trade_simulator.py` 2936, `clients/okx.py` 2589, `main.py` 1946, `prediction_module.py` 1219, `order_web_counter.py` 1057) дают ≈9 700 строк из ≈26 500 общего объёма — 37% кода сконцентрировано в монолитах. Тесты покрывают только `strategies/`; ни `main.py`, ни `order_web_counter.py`, ни `clients/okx.py` тестами не покрыты. Конфигурация — 77+ ключей INI читаемых руками через `settings['...']`. CI нет, линтера нет, type-check нет, structured logging нет.

Главная находка — собственный комментарий в `order_web_counter.py:137-146`: MM-логика (`create_order_web` ниже trend-branch) была отключена безусловным `return [], [], False` начиная с коммита 1743388 и оживляется только при `MM_WEB_ENABLE=1`. По умолчанию флаг = 0. Это значит, что значительная часть бэктестов и тюнинг-итераций «classic MM» прогонялись по unreachable code path. Аналитика baseline -3.11% и «bit-exact same result» в Phase 2/5/6 — прямое следствие.

Итоговая оценка: **проект жив, экономически осмыслен, но накопил критическую массу технического долга, который начал маскировать сигналы стратегии**. Дальнейшее развитие без рефакторинга и тестов будет упираться в шум, а не в edge.

---

## 2. Сильные стороны

**Архитектура исполнения.** `OrderWebCounter` действительно построен как «один мозг» — и live `MMBot.create_and_manage_order_web`, и `MarketMakingSimulator` инициализируют его и вызывают одни и те же методы. Это правильное решение и его надо защищать.

**Иерархия стратегий.** `strategies/base_strategy.py` — настоящий ABC с `@abstractmethod create_order_web` и общими утилитами (`get_weighted_trend_strength`, `unpack_prediction`). Пять наследников (`ClassicStrategy`, `EmaGridStrategy`, `PocProfileStrategy`, `FftStrategy`, плюс `__init__.create_strategy` factory) реализуют контракт. Это даёт расширяемость без рисков для существующих стратегий.

**Защита от lookahead-биаса.** В `prediction_module.py` явные guards (например, partial-bar lookahead at line 28, 775). Это редкость для исследовательского кода и крайне важно для честных бэктестов.

**Документ-расхождение.** `docs/REAL_VS_SIMULATOR_ORDER_LOGIC.md` явно перечисляет известные различия между live и sim (no partial fills, no slippage, trigger uses candle vs orderbook, `last_executed_order` stale на trigger fill). Сам факт существования такого документа — отличная инженерная практика.

**`.gitignore` дисциплинированный.** Игнорируются runtime state (`.sim_state_*/`, `automation/`, `.live_pids/`), генеримые INI-снимки (`config_*_DIAG*.ini`, `_SWEEP_*`, `_smoke`), Claude worktrees, prediction caches `.db`, исторические CSV. Секреты вынесены в `live_configs/secrets.ini` и исключены явно.

**Requirements пиннованы с обоснованием.** Комментарий в `requirements.txt` объясняет, почему `pandas<2.0` и `numpy<2.0` (`bool_t`, `np.int`, `DataFrame.append`). Это спасает от «обновил и сломалось».

**Plan-driven development.** `PLAN_CLASSIC_50PCT.md` — структурированный план с фазами 0–8, явными rollback-условиями и табличкой статуса. Коммит-история (`atrshort_bm2`, `compliance-test skill`, `spacing compression matrix`) показывает атомарные эксперименты с описанными гипотезами.

**Cooldown после стоп-лосса.** `main.py:90-95` — адаптивный 3-10 минут cooldown с проверкой ATR — попытка избежать каскадных стопов на flash-crash. Это правильная защита.

**Walk-forward инфраструктура.** `scripts/walk_forward.py`, `scripts/run_multi_backtest.py`, `scripts/overnight_research.py` — это серьёзная research-infrastructure, не игрушка.

---

## 3. Критические слабые места

### 3.1 «Мёртвая» MM-логика как baseline для тюнинга

`order_web_counter.py:137-146` — собственный комментарий разработчика: вся ветка `create_order_web` ниже trend-проверки была закрыта `return [], [], False` коммитом 1743388 и активируется только `MM_WEB_ENABLE=1` (default = 0). Все эксперименты Phase 2/5/6 показывали идентичные результаты, потому что код был unreachable. Это самая опасная находка: тюнинг шёл против тени стратегии, а не самой стратегии.

### 3.2 Тесты не покрывают load-bearing код

Всего два файла: `tests/test_strategies.py` (40 KB) и `tests/test_fft_strategy.py` (47 KB). Покрыты юнитами `strategies/` и фабрика, но **не покрыты**:
- `main.py` (1 946 строк) — ни одной строки
- `order_web_counter.py` (1 057 строк) — ни одной строки
- `clients/okx.py` (2 589 строк) — ни одной строки
- `trade_simulator.py` (2 936 строк) — ни одной строки
- `prediction_module.py` (1 219 строк) — ни одной строки

Нет `pytest.ini`, `pyproject.toml`, `conftest.py`. Нет `.github/workflows/`, `.gitlab-ci.yml`, `.pre-commit-config.yaml`. CI отсутствует полностью.

### 3.3 Монолитные файлы

| Файл | Строк | Содержимое |
|---|---|---|
| `trade_simulator.py` | 2 936 | `MarketMakingSimulator`, `AccumulatingPosition`, фабрики worker-процессов, кеш предсказаний, отрисовка PDF |
| `clients/okx.py` | 2 589 | REST, WS public/private/business, candle watchdog, soft-reload, order management, fit_price/size — всё в одном классе |
| `main.py` | 1 946 | `MMBot` runtime + загрузка CSV + bootstrap API + cleanup + signal handlers |
| `prediction_module.py` | 1 219 | Мульти-TF индикаторы + кеш + lookahead guards |
| `order_web_counter.py` | 1 057 | 77 параметров из конфига, инвентарь, funding, регимы, POC anchors |

49 функций в `main.py`, 24 в `OrderWebCounter`. Поиск, refactor и тестирование таких файлов почти невозможны без декомпозиции.

### 3.4 Расхождение live ↔ sim несмотря на «same brain»

`docs/REAL_VS_SIMULATOR_ORDER_LOGIC.md` явно фиксирует:
- Симулятор **не** поддерживает partial fills
- Симулятор **не** имеет slippage model (limit/trigger fillят по `order.price`)
- Trigger fills в live — по orderbook, в sim — по candle
- `last_executed_order` в live **не очищается** после trigger/market fill — следующий web-build анкорится по stale ордеру

Документ датируется текущим состоянием и помечен «Recommendation: …» — то есть проблемы знакомы и не исправлены. Это значит, что результаты бэктеста на 1% оптимистичнее чем live (и неизвестно насколько ещё, без проб).

### 3.5 Логирование `print()` без `logging`

| Файл | print-вызовов |
|---|---|
| `trade_simulator.py` | 99 |
| `clients/okx.py` | 28 |
| `main.py` | 4 (плюс `self.print(...)`-обёртки везде) |
| `prediction_module.py` | 4 |

Ни один модуль не импортирует `logging`. Все логи — `print()` + Telegram alerts. Это:
- Не даёт уровней (DEBUG/INFO/WARN/ERROR) → невозможно глушить шум в production
- Не структурируется → нет JSON-логов для Loki/CloudWatch
- Не агрегируется по trace_id / order_id → дебаг по логам = grep+глазами
- Метрик нет вообще — ни Prometheus, ни textfile exporter

### 3.6 77+ INI-ключей читаются строками без схемы

`grep settings\[\'...\'\]` показывает 77 уникальных ключей, разбросанных по `main.py`, `order_web_counter.py`, `trade_simulator.py`, `prediction_module.py`. Опечатка в любом — `KeyError` в проде. Нет:
- `pydantic`/`dataclass`-схемы конфигурации
- Validation на startup (типы, диапазоны, обязательность)
- Auto-generated документации по параметрам
- Defaults в одном месте (часть через `settings.get(..., default)`, часть — нет)

### 3.7 Конфиг-помойка в корне

Только в корне репозитория:
- `config_btc.ini` + `.bak6/.bak7/.bak8/.bak9/.bakA/.bakB` (6 бэкапов)
- `config_btc_classic_1m_binance.ini` + 12 бэкапов (`.bak`, `.bak2…bak9`, `.bakA/.bakB`, `.bak.1778318684`, `.bak2.20260509_1718`)
- `config_btc_classic_1s_binance.ini` + аналогичные 12 бэкапов
- Серии `_DIAGC`, `_DIAG2_WIDE`, `_DIAG3_E`, `_DIAG_NO_SLTP`, `_SWEEP_A/B/C/D`, `_GRID_*`, `_oneshot_*`, `_tune_*`, `_atrshort_*`, `_U_*`

`.gitignore` это всё фильтрует — поэтому в repo они не попадают. Но на диске они есть, мешают `find`/`grep`, путают новых читателей кода, и сам факт их генерации означает, что workflow эксперимента построен на «sed-in-place + rename», а не на структурированной системе sweep'ов.

### 3.8 Конкретные баги/code-smells в `main.py`

- **`time.sleep(86400)` в конце `run()`** (строка 1904). Async-бот завершает синхронный `run()` 24-часовым sleep вместо `await asyncio.Future()` или явного event-loop join. Хак вокруг lifecycle.
- **Hot-polling на async queue** (строки 1680–1687, 1705–1711):  
  ```python
  while self.batch_orders_response.get(request_id, None) is None:
      try:
          response = self.queue_response.get_nowait()
          self.batch_orders_response.update(response)
      except:
          time.sleep(0.0001)
  ```
  Это блокирующий `time.sleep` внутри async-функции (`@try_exc_async`). Event loop замораживается на 0.1 мс на каждый промах. Должно быть `await queue.get()`.
- **Bare `except:`** — 5 штук (`main.py:1685, 1710, 1833`; `clients/okx.py:1051, 1225`). Глотают `KeyboardInterrupt` и `SystemExit`, маскируют реальные баги.
- **Дублирование state**: `self.bid_orders` / `self.ask_orders` + `self.batch_orders_response` + `OrderWebCounter`-внутреннее состояние = три источника правды.
- **Закомментированные блоки логики** — `main.py:1722-1733, 1779-1793, 1809-1814` — это пятна некоммитченных откатов, читать файл больно.

### 3.9 `clients/okx.py:26 + 65` — двойной event loop

```python
asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())  # module-level
...
self.order_loop = uvloop.new_event_loop()  # внутри __init__
```

Это конструкция «глобальная политика + локальный второй loop» — потенциальный источник race conditions, особенно при shutdown и при ошибках в WS-задачах.

### 3.10 Хардкод комиссий

`clients/okx.py:58-59` — `self.fee_maker = 0.0002; self.fee_taker = 0.0005`. OKX VIP-уровни меняют это в обе стороны. Не запрашивается с биржи — все P&L расчёты могут систематически расходиться с фактом.

### 3.11 Funding-pipeline не существует

Phase 4 в `PLAN_CLASSIC_50PCT.md` — «code in place, data not wired». В `prediction_module._build_prediction_for_candle` `current_funding_rate=0` всегда. Бэктест Phase 4 невозможен без CSV historical funding, который надо собрать.

### 3.12 Сырой `test.py` в корне

```python
a = b = 1
print(a)
print(b)
```

Не тест и не код. Должен быть удалён.

### 3.13 `.claude/worktrees/` несёт ≈146 000 строк дублей

В каждом из 7 worktrees лежит полная копия `main.py`/`trade_simulator.py`/`clients/okx.py`. Они в `.gitignore`, но на диске они есть и мешают любому глобальному поиску (например, на 173k LOC в первом замере 84% было из worktrees).

---

## 4. Архитектурные риски

1. **Single-exchange dependency.** OKX-клиент полнофункциональный (REST+WS+algo). `clients/binance.py` (582 строки) и `clients/hype.py` (1020 строк) — почти наверняка неполные/неактуальные. Если OKX выкатит breaking change в WS — бот лёг.

2. **Tunning без compliance-чека.** Логика «правильный backtest = правильный live» опирается на симулятор, который явно расходится с live. Без partial-fill и slippage модели результаты walk-forward оптимистичны на неизвестную величину.

3. **Бесшумные сбои из-за bare except + busy loop.** Если WS на минуту порвался, `time.sleep(0.0001)` крутит CPU, а bare `except` глотает причину. Telegram alert не сработает, пока кто-то не заметит, что фид не обновляется.

4. **Конфиг — единая точка отказа.** Один опечатанный ключ при деплое = бот не стартует или, что хуже, стартует с дефолтом, который где-то не определён, и тихо берёт `KeyError` в первом же бар-тике.

5. **Кеш предсказаний 200+ МБ.** Это нормально, но миграции схемы кеша нет — если изменится формат `PredictionResult`, перерасчёт = ночь работы CPU.

---

## 5. Рекомендации по развитию (приоритизированные)

### P0 — корректность (1–2 недели)

**0.1.** Включить CI: GitHub Actions с `pytest`, `ruff check`, `mypy --ignore-missing-imports`. Запускать на каждый PR. Создать `pyproject.toml` со всем нужным.

**0.2.** Написать тесты для критических путей:
- Lifecycle ордеров в `main.py` через fake-OKX fixture (поставить, изменить, отменить, частично исполнить).
- Intrabar fill-логика симулятора (open→high→low→close, trigger vs limit, edge cases границ бара).
- `update_order_web` после trigger fill — assertion, что `last_executed_order` правильно сбрасывается.

**0.3.** Починить документированный баг `last_executed_order` stale anchor на trigger fill (см. `docs/REAL_VS_SIMULATOR_ORDER_LOGIC.md` секция 4). Это простой fix, но он чинит наблюдаемое расхождение.

**0.4.** Заменить все `except:` на `except Exception:` минимум, а лучше на конкретные исключения. Логировать в Telegram перед глотанием.

**0.5.** Убрать `time.sleep` из async путей. Заменить busy-loop `queue_response.get_nowait() + sleep` на `await asyncio.wait_for(queue.get(), timeout=...)`.

**0.6.** Схема конфига через `pydantic.BaseSettings` (или `dataclasses` + `cerberus`). Валидация на startup, дефолты в одном месте, типы автоматически, ошибка с указанием ключа и допустимых значений.

**0.7.** Стандартизировать MM_WEB_ENABLE. Если фича готова — включить по умолчанию и убрать флаг. Если нет — описать, что именно недозрело и почему default=0.

### P1 — поддерживаемость (2–4 недели)

**1.1.** Разнести `clients/okx.py` на:
- `clients/okx/rest.py` — HTTP endpoints
- `clients/okx/ws_public.py` — публичные WS (orderbook, candles, trades)
- `clients/okx/ws_private.py` — приватные WS (orders, positions, account)
- `clients/okx/candles.py` — local candle aggregation + watchdog
- `clients/okx/__init__.py` — фасад, сохраняющий текущий API

**1.2.** Разнести `main.py` на:
- `runtime/lifecycle.py` — bootstrap, signal handlers, cleanup
- `runtime/historical_csv.py` — load/update/gap-fill
- `runtime/order_loop.py` — `manage_orders`, `update_new_orders`
- `runtime/risk.py` — stop loss, take profit, cooldown
- `runtime/bot.py` — тонкий `MMBot` оркестратор (≤300 строк)

**1.3.** Вынести fill-логику симулятора в `core/fill_model.py`. Live использует exchange fills, sim — модель. Но **обе стороны** должны проходить через один интерфейс `apply_fill(order, fill_price, fill_size)` для синхронизации post-fill side effects (`last_executed_order`, position update, web rebuild).

**1.4.** Стандартизировать логирование: `import logging`, `getLogger(__name__)`, root-config с уровнем из env. `print()` оставить только для самописных утилит в `scripts/`. Telegram — отдельный handler на уровне WARNING+.

**1.5.** Добавить базовые метрики (Prometheus textfile или statsd):
- fill_count{side,subtype}
- pnl_realized / pnl_unrealized
- ws_disconnect_count, ws_age_seconds
- order_place_latency_seconds (histogram)
- position_ratio{coin}

**1.6.** Удалить `test.py` из корня. Перенести `automation/`, `.sim_state_*` в один внешний каталог (например `~/.mm_bot/runtime/`) и пробросить путь через env-переменную.

### P2 — research velocity (1–2 месяца)

**2.1.** Sweep-runner поверх схемы: вместо генерации `config_btc_*_SWEEP_A.ini` парой sed-вызовов — структурированный `scripts/sweep.py --base config_btc.ini --grid '{BASE_MULTIPLIER: [0.5, 0.8, 1.0], MAX_INVENTORY_RATIO: [0.6, 0.8, 1.0]}'`. Результат — `runs/<ts>/results.json` со всеми параметрами и метриками, не INI-копии.

**2.2.** Funding-pipeline (Phase 4 из плана):
- `scripts/fetch_funding.py` для OKX `/api/v5/public/funding-rate-history`
- `historical_funding/funding_<COIN>.csv` стандарт
- `prediction_module._build_prediction_for_candle` заполняет `current_funding_rate` по timestamp

**2.3.** Slippage и partial-fill модели в симуляторе:
- Slippage: trigger fill = touched price + max(half_spread, fee_taker) в худшую сторону
- Partial fill: при volume_on_bar < requested_size, заполнять пропорционально (или вычитать ликвидность по imbalance)

**2.4.** Compliance-suite: автоматический ежедневный прогон, сравнивающий вчерашний live-fill-log с симулятором на тех же входных данных. Расхождения > X% → alert.

### P3 — масштабирование (2+ месяца)

**3.1.** Orderbook-imbalance сигнал (L2 feed) — фаза «out-of-scope» из плана; реальное edge для MM.

**3.2.** Queue-position-aware quoting — отслеживать своё место в очереди и пересоздавать ордер только при выходе из top-N.

**3.3.** Strategy registry с UI: текущие `live_configs/*.ini` — это плоский набор. С нормальным API можно поднять простой web-dashboard с метриками per-coin.

**3.4.** Перевод части критики (fit_price, indicators) на Cython/Numba — `requirements.txt` уже содержит `cython` и `line-profiler`, но они не используются. Если бот реально pre-trade-latency-sensitive — это окупится.

---

## 6. Финальная оценка

В сегодняшнем виде кодовая база — **3 из 5**: рабочая, грамотно спроектированная в ключевых местах, но накопившая критическую массу долга, который начал ломать обратную связь между бэктестом и решениями (история с `MM_WEB_ENABLE=0` и «bit-exact same» Phase 2/5/6).

Без работы по P0 расширять стратегии и тюнить дальше — путь умножать шум. С завершённым P0 и хотя бы половиной P1 проект превращается в **4 из 5** — поддерживаемый продакшен-инструмент с честным research-loop. P2 уже про деньги, не про код.

Главный аргумент в пользу инвестиций в качество прямо сейчас: проект уже большой настолько, что любая новая фича делается дольше, чем месяц назад. Если этот тренд продолжится, через 3 месяца команда будет проводить большую часть времени, борясь с инфраструктурой, а не с рынком.
