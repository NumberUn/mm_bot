# План разработки: HyperliquidClient (паритет с OKXClient)

**Дата:** 2026-06-17
**Цель:** Полностью идентичный по интерфейсу и поведению клиент для Hyperliquid,
наследующий все функции и логику `clients/okx.py` (~2832 строк, ~90 методов),
чтобы `main.py`, `trade_simulator.py`, `order_web_counter.py` и стратегии работали
без изменений своей логики — только через переключатель биржи.

**Решения пользователя (2026-06-17):**

- Подход: чистый `aiohttp`/`requests`, **без** `hyperliquid-python-sdk`. EIP-712 подпись — вручную (только `eth_account` для secp256k1, как `hmac` в okx.py).
- Объём: полный 1:1 паритет сразу (маркет-дата, лимит/маркет, algo/trigger, батч, фандинг, fee-tier, все WS-стримы).
- Сеть: mainnet сразу с торговлей (малый объём на этапе валидации).
- Интеграция: переключатель биржи в `main.py` (настройка `EXCHANGE`).

> ⚠️ Текущий `clients/hype.py` (1020 строк, март) — устаревший скелет: отсутствуют
> ~42 метода нынешнего okx.py (подпись, все `_subscribe_*`, все algo/trigger,
> `update_fee_rates`, `get_current_funding_rate`, watchdog свежести свечей, батч).
> План предполагает **переписывание с нуля** в новый `clients/hyperliquid.py`,
> а не доработку скелета (старый файл оставить как референс до приёмки).

---

## 1. Критерии успеха (goal-driven)

Клиент считается готовым, когда:

1. `HyperliquidClient(config['HYPERLIQUID'], settings, bot)` инициализируется и возвращает те же типы/ключи, что `OKXClient` (см. §3).
2. `main.py` с `EXCHANGE=hyperliquid` проходит весь жизненный цикл: подключение WS → приём свечей/ордербука/трейдов → расчёт сетки → постановка/отмена/исполнение ордеров → обновление позиции и баланса → запись сделок в БД.
3. Параллельный smoke-прогон OKX↔HL на одной стратегии: расхождения только из-за рыночных данных, не из-за формы возвращаемых структур (тип/ключи/единицы совпадают).
4. Размещён, изменён и отменён реальный ордер на mainnet малым объёмом; fill корректно дошёл до `insert_deal`.

Каждая фаза (§7) имеет собственный verify-шаг.

---

## 2. Ключевая проблема: OKX и Hyperliquid — разные модели API

| Аспект | OKX (текущий) | Hyperliquid | Влияние на порт |
| --- | --- | --- | --- |
| Аутентификация | HMAC-SHA256 (`api_key`+`secret`+`passphrase`) | EIP-712 подпись действия приватным ключом (нет passphrase) | Переписать `signature`/`get_private_headers`/`_login` → `_sign_l1_action` |
| Чтение данных | REST `GET /api/v5/...` | REST `POST /info` (тело `{"type": ...}`), без подписи | Все геттеры → POST на `/info` |
| Размещение ордеров | по **WebSocket** (`orders_ws.send_json`) | REST `POST /exchange` (подписанное действие) | Транспорт ордеров меняется WS→REST; очередь/`queue_response` сохраняются |
| Единица размера | **контракты** (`ctVal`, конверсия в монету) | **монета напрямую** (`szDecimals`) | `contract_value = 1.0`, размеры в монете проходят насквозь |
| Точность цены | фикс. `tickSz` (round-to-tick) | 5 значащих цифр И ≤ `6 - szDecimals` знаков | Переопределить `fit_price` под правило HL |
| Algo/trigger | отдельный algo-эндпоинт (`algoClOrdId`) | trigger встроен в тип ордера (`t.trigger`, `tpsl`) | `place_trigger_algo_order` → order c `trigger` |
| Client order id | `clOrdId` (строка) | `cloid` (128-бит hex, `0x`+32 hex) | `convert`/`_to_cloid` |
| Идентификатор инструмента | `instId`/`instIdCode` | индекс в `meta.universe` (`a`) | резолв `coin → asset_index` |
| Фандинг | 8 часов | **1 час** | ⚠️ семантика; см. §8 (риск F) |
| Комиссии | VIP-тиры `/account/...` | `{"type":"userFees"}` | `update_fee_rates` переписать |
| Эндпоинты | public/private/business WS | один WS `wss://api.hyperliquid.xyz/ws` | объединить 3 WS-цикла в один |
| Мин. ордер | по `minSz` | **$10 нотионала** | `min_size` = 10/цена |

Базовые URL:

- REST mainnet: `https://api.hyperliquid.xyz` (`/info`, `/exchange`)
- WS mainnet: `wss://api.hyperliquid.xyz/ws`
- testnet: `https://api.hyperliquid-testnet.xyz`, `wss://api.hyperliquid-testnet.xyz/ws`

---

## 3. Контракт интерфейса, который нельзя ломать

`main.py`/симулятор зависят от точных форм возврата. HL-клиент обязан их повторить:

- **`get_instrument(symbol)`** → `{instrument_id, instrument_id_code, coin, state, settleCcy, tick_size, step_size, contract_value, quantity_precision, min_size, price_precision}`. Для HL: `instrument_id=coin`, `instrument_id_code=asset_index`, `contract_value=1.0`, `step_size=10^-szDecimals`, `quantity_precision=szDecimals`, `min_size=10/markPx`, `tick_size`/`price_precision` — производные (см. §5).
- **`get_http_position()`** → `{side: 'LONG'|'SHORT'|'NONE', amount_usd, amount, entry_price, pnl, timestamp, last_entry_price, last_timestamp, top_pnl, last_change_time(ms)}`. Из `clearinghouseState.assetPositions[].position`: `amount=szi`, `entry_price=entryPx`, `pnl=unrealizedPnl`, `amount_usd=±positionValue`, `side=sign(szi)`.
- **`get_http_balance()`** → `{free, total, timestamp}`. `total=marginSummary.accountValue`, `free=withdrawable`.
- **`get_orderbook()` / `get_orderbook_http()`** → dict с `asks=[[px, sz], ...]`, `bids=[[px, sz], ...]`, `timestamp(ms)`. Из `l2Book.levels=[bids, asks]` (каждый уровень `{px, sz, n}`).
- **`reformat_order(order)`** → крупный dict (`datetime_exchange, timestamp, timestamp_ms, local_timestamp, order_id, status, side, market, expect_price, expect_amount_coin, expect_amount_usd, factual_price, factual_amount_coin, factual_amount_usd, factual_fee, client_id, order_type`). Источники: `openOrders` + `userFills` (WS) + `orderUpdates`.
- **`OrderStatus`** строки (`New/Processing/Partially Executed/Fully Executed/Cancelled/...`) ← маппинг из HL-статусов (`open/filled/canceled/triggered/rejected/marginCanceled/...`).
- **`create_order(price, size, side, client_id, reduceOnly, ...)`** → возвращает `order_id` (str) либо `None`. `side` приходит как `OrderType.BID/ASK`.
- **Геттеры-обёртки** (`get_position`, `get_fee`, `get_tick_size`, `get_min_size`, `get_balance`, `get_balance_btc`, `get_current_price`, `get_contract_value`) — те же сигнатуры.
- **`get_candles(timeframe, days, symbol, start_date)`** → формат, который потребляет `DataFetcher`/`prediction_module` (список свечей, выровненных под `core.enums.Candle`: `[ts, o, h, l, c, vol_coin, vol_usd]`).
- **Строгие инварианты:** `fit_price`/`fit_size`/`_contracts_to_coin` бросают исключение на `None/NaN/Inf` — **никаких silent fallback** (см. memory `feedback_no_silent_fallbacks`). HL-реализация обязана сохранить это поведение.

---

## 4. Зависимости и конфигурация

**Зависимости (минимум):**

- `aiohttp`, `requests`, `uvloop` — уже есть.
- `eth_account` (+ транзитивно `eth_keys`, `eth_utils`) — только для secp256k1-подписи EIP-712. Это не «SDK Hyperliquid», а крипто-примитив (аналог `hmac`/`base64` в okx.py).
- `msgpack` — сериализация L1-действия перед хешированием.
- Добавить в `requirements.txt`: `eth-account`, `msgpack`.

**Конфиг.** Новая секция (например, в `config_*.ini`):

```ini
[HYPERLIQUID]
private_key   = 0x...        ; ключ API/agent-кошелька (рекомендуется approveAgent, без права вывода)
account_address = 0x...      ; основной публичный адрес (для /info запросов и user-стримов)
vault_address =              ; опционально (торговля от vault/subaccount)
base_url = https://api.hyperliquid.xyz
```

> Безопасность: рекомендуется торговать **agent/API-wallet** ключом (создаётся действием
> `approveAgent`), который может ставить ордера, но не выводить средства. `account_address`
> при этом — адрес основного кошелька, под которым висит позиция.

---

## 5. Размеры, цены, точность (тонкая корректность)

- **Размер:** округление вниз до `szDecimals` знаков (`fit_size` уже делает Decimal-floor к `step_size=10^-szDecimals` — подходит как есть при `contract_value=1`).
- **Цена (перп):** допустимы целые цены; иначе максимум **5 значащих цифр** И не более **`6 - szDecimals`** знаков после запятой. Это **не** фиксированный тик — переопределить `fit_price` под это правило HL (round к 5 sig figs, затем clamp числа знаков).
- **`tick_size`/`get_tick_size`:** потребители (`order_web_counter`, спейсинг сетки) ждут фиксированный тик. Для HL вычислять «эффективный тик» от текущей цены (гранулярность 5-й значащей цифры) и обновлять его при изменении цены. ⚠️ риск C в §8.
- **`min_size`:** из правила мин. нотионала **$10** → `min_size = 10 / mark_price`, пересчитывать при ребилде инструмента.
- **`asset_index`:** позиция coin в `meta.universe` (кэшировать на старте, как `instrument_id_code`).
- **`cloid`:** 128-бит hex (`0x` + 32 hex). `_to_cloid(client_id)` — детерминированно из текущего int-`client_id`.

---

## 6. Подпись L1-действий (самый рискованный модуль)

**Действия торговли (order/cancel/modify) — «L1 action»:**

1. `msgpack`-сериализовать объект action (порядок ключей важен).
2. Дописать `nonce` (8 байт, big-endian uint64).
3. Дописать vault: `0x00` если нет, иначе `0x01` + 20 байт адреса.
4. (Если есть) `expiresAfter`: `0x00`/`0x01`+8 байт.
5. `keccak256(...)` → `connectionId` (bytes32).
6. EIP-712:
   - domain: `{name: "Exchange", version: "1", chainId: 1337, verifyingContract: 0x0000...0000}`
   - тип `Agent`: `[{name: "source", type: "string"}, {name: "connectionId", type: "bytes32"}]`
   - message: `{source: "a" (mainnet) | "b" (testnet), connectionId: hash}`
7. Подпись `eth_account` → `{r, s, v}`.
8. POST `/exchange` с телом `{action, nonce, signature, vaultAddress?, expiresAfter?}`.

**Действия кошелька (usdSend/withdraw/approveAgent) — «user-signed»:** обычный EIP-712,
domain `{name: "HyperliquidSignTransaction", version: "1", chainId: <signatureChainId, напр. 42161>, verifyingContract: 0x0000...0000}`, со схемой типов конкретного действия и полем `hyperliquidChain: "Mainnet"`. Нужны только если потребуется программный перевод средств (вне базового паритета).

**Nonce:** мс-таймстамп, строго возрастающий на адрес. Все ордерные пути сериализовать через единый счётчик/лок (HL отвергает неупорядоченные/повторные nonce).

**Форматы действий (подтверждено из доков):**

```jsonc
// order
{"type":"order","orders":[{"a":Number,"b":Bool,"p":"px","s":"sz","r":Bool,
  "t":{"limit":{"tif":"Alo"|"Ioc"|"Gtc"}} /* или */
      {"trigger":{"isMarket":Bool,"triggerPx":"px","tpsl":"tp"|"sl"}},
  "c":"0x..cloid (опц.)"}],
 "grouping":"na"|"normalTpsl"|"positionTpsl"}
// cancel по oid
{"type":"cancel","cancels":[{"a":asset,"o":oid}]}
// cancel по cloid
{"type":"cancelByCloid","cancels":[{"asset":asset,"cloid":"0x..."}]}
// modify
{"type":"modify","oid":oid,"order":{...как в order...}}   // или batchModify
```

Ответ: `{"status":"ok","response":{"type":"order","data":{"statuses":[
{"resting":{"oid":N}} | {"filled":{"totalSz","avgPx","oid"}} | {"error":"..."}]}}}`.

---

## 7. Фазы разработки (каждая со своим verify)

### Фаза 0 — Каркас + подпись (де-риск)
- Создать `clients/hyperliquid.py` с классом `HyperliquidClient` и константами URL.
- `_post_info(body)`, `_post_exchange(action)`, `_sign_l1_action(action, nonce, vault)`.
- **verify:** изолированный тест — подписать тривиальное действие и отправить на mainnet `/exchange` (например, отмена несуществующего ордера или no-op `{"type":"cancel","cancels":[]}`); статус `ok` ⇒ подпись/nonce/домен верны. Это снимает 80% риска до любой торговли.

### Фаза 1 — Чтение: инструмент, баланс, позиция, ордербук, свечи, фандинг, комиссии
- `request_instruments`/`get_instrument` ← `meta`+`metaAndAssetCtxs`; `_contracts_to_coin`, `fit_size`, `fit_price` (правило §5).
- `get_http_balance`, `get_http_position`, `get_balance(_btc)`, `get_position`, `get_current_price`.
- `get_orderbook_http` ← `l2Book`; `get_candles`/`_candles_request` ← `candleSnapshot`.
- `update_fee_rates` ← `userFees`; `get_current_funding_rate` ← `metaAndAssetCtxs.funding`/`fundingHistory`.
- **verify:** для BTC/SOL распечатать все структуры и сверить ключи/типы/единицы 1:1 с OKX-выводом; прогнать `DataFetcher` на исторических свечах HL и сверить с CSV.

### Фаза 2 — Запись: create_order / cancel / статусы
- `create_order` (limit/market через `t.limit.tif`; market = `Ioc` с агрессивной ценой или `isMarket`), `cancel_order`, `cancel_all_orders`.
- `_get_all_orders(_async)` ← `openOrders`; `reformat_order`, `unpack_all_orders`, `get_order_status` (маппинг HL→`OrderStatus`).
- **verify:** на mainnet малым объёмом — поставить лимит далеко от рынка, увидеть его в `openOrders`/`reformat_order`, отменить; проверить `client_id`↔`cloid` roundtrip.

### Фаза 3 — WebSocket-стримы (единый цикл)
- `_run_ws_loop`/`_run_ws`/`process_ws_msg`/`_ping`; подписки: `l2Book`, `trades`, `candle`, `orderUpdates`, `userFills`, `userEvents`/`webData2`, `clearinghouseState`.
- Обработчики: `_update_orderbook`, `_update_public_trades`, `_update_candles`(+агрегация SHORT→MED/LONG/GLOBAL), `_update_orders`, `_update_positions`, `_update_account`; watchdog `_watch_closed_candles_freshness`/`_check_for_new_candle_end`.
- **verify:** 30-мин прогон — поток свечей бьётся с REST `candleSnapshot`; fill по тест-ордеру приходит в `userFills` и доходит до `insert_deal`; позиция в стриме = REST `clearinghouseState`.

### Фаза 4 — Algo/trigger + батч
- `place_trigger_algo_order`/`cancel_trigger_algo_order`/`amend_trigger_algo_order`/`get_algo_order_details`/`get_algo_orders_list`/`cancel_all_algo_orders`/`_get_all_algo_orders_async`/`get_algo_order_status`/`reformat_algo_order` → через `t.trigger`+`tpsl`+`grouping`.
- `ws_batch_orders`/`_modify`/`_cancel`, `place_batch_orders`, `modify_batch_orders` → один POST `/exchange` с массивом `orders`/`cancels` (HL поддерживает батч нативно). Сохранить сигнатуры (`list[Order]`, `queue_response`).
- `_subscribe_trigger_orders`/`_update_trigger_orders`.
- **verify:** поставить TP и SL, отменить; батч из 3 ордеров одним действием, проверить 3 `oid` в ответе.

### Фаза 5 — Интеграция в main.py
- В `main.py` заменить жёсткий импорт на фабрику по `settings['EXCHANGE']` (или `config`): `OKXClient` ↔ `HyperliquidClient`, передавать соответствующую секцию конфига.
- `set_leverage` ← действие `updateLeverage`; `close_position`, `run`, `close`, `orders_processing_loop`/`_run_order_loop`, `check_ghost_orders`.
- **verify:** `EXCHANGE=okx` — поведение не изменилось (регресс-прогон); `EXCHANGE=hyperliquid` — полный цикл бота в paper/малом объёме.

### Фаза 6 — Live-валидация (mainnet, малый объём)
- Запуск по live-конвенции имён (`<strategy>_<COIN>`, см. memory `feedback_live_naming_convention`).
- **verify:** сутки на малом объёме; сверить live-ордера/fill/позицию/комиссии/фандинг с веб-интерфейсом HL; сравнить с параллельным OKX через `compare_deals_canonical.py`.

---

## 8. Риски и митигации

- **A. Подпись L1 (критично).** Любая ошибка в msgpack-порядке/хешировании/домене → отказ или, хуже, чужой ордер. _Митигация:_ фаза 0 как gate; покрыть `_sign_l1_action` unit-тестами на известных векторах (сверка хеша с эталоном перед отправкой реальных средств).
- **B. Единицы размера.** Перепутать контракты/монеты → ордера в 10–1000× больше. _Митигация:_ `contract_value=1.0` жёстко, тест `fit_size`/`_contracts_to_coin` на BTC/SOL/мелких szDecimals.
- **C. Динамический тик.** `get_tick_size` отдаёт фикс. значение, потребители строят сетку. _Митигация:_ эффективный тик от цены + пересчёт; ⚠️ согласовать с пользователем, не сломает ли это спейсинг стратегии (открытый вопрос §10).
- **D. Транспорт ордеров WS→REST.** `orders_processing_loop` завязан на `orders_ws`. _Митигация:_ инкапсулировать отправку в `_send_order_action`; очередь/`queue_response` оставить, поменять только нижний слой; следить за латентностью REST vs WS.
- **E. Nonce-гонки.** Параллельные пути ордеров → дубли/отказ по nonce. _Митигация:_ единый возрастающий счётчик под локом; не переиспользовать nonce при ретраях.
- **F. Период фандинга 1ч vs 8ч.** `PredictionResult.current_funding_rate`, funding-CSV и `FUNDING_TARGET_BIAS` калиброваны под 8ч OKX. _Митигация:_ **не** масштабировать молча (memory `feedback_no_silent_fallbacks`); вынести как открытый вопрос §10 — нормализовать к 8ч-эквиваленту или хранить отдельным полем.
- **G. `volume_usd` свечей.** HL даёт только базовый объём `v`; USD-объём — производная (`v*close`), приближение. _Митигация:_ задокументировать формулу явно; флагнуть как известное приближение, не выдавать за точное.
- **H. mainnet сразу.** Капитал под риском с первого ордера. _Митигация:_ фазы 0–4 валидируются read-only и отменами; реальный fill — только малый объём в фазе 6.
- **I. Rate limits.** REST `/exchange` лимитируется (вес на адрес). _Митигация:_ батч-действия, переиспользование WS для чтения, бэкофф.
- **J. git из песочницы.** Коммиты/пуш — только на хосте Claude Code (memory `feedback_cowork_no_git_commit_from_sandbox`).

---

## 9. Приложение: пометодное соответствие okx.py → hyperliquid.py

**Init/util:** `__init__`, `get_client_id`, `unpack_prediction`, `get_and_update_candle_gaps`, `print`, `get_timestamp`, `id_generator`, `get_last_web_order` — переносятся почти без изменений (тело `__init__` адаптировать: нет passphrase, есть `account_address`/`asset_index`). `get_last_web_order(side)` читает локальный order-web бота, не биржу → переносится как есть.

**Аутентификация:** `signature`, `get_private_headers`, `_login` → `_sign_l1_action` (+ `_post_exchange`); WS public не требует логина, user-стримы используют `account_address`.

**Инструмент/маркет:** `request_instruments`→`meta`; `get_instrument`→`meta`+`metaAndAssetCtxs`; `get_tick_size`/`get_min_size`/`get_price_precision`/`get_contract_value` — обёртки (значения из §5).

**Баланс/позиция/комиссии/фандинг:** `get_http_balance`/`get_balance`/`get_balance_btc`→`clearinghouseState`; `get_http_position`/`get_position`→`clearinghouseState.assetPositions`; `get_fee`/`update_fee_rates`→`userFees`; `get_current_funding_rate`→`metaAndAssetCtxs.funding`.

**Ордербук:** `get_orderbook`(кэш), `get_orderbook_http`→`l2Book`, `_update_orderbook`/`_subscribe_orderbook`→WS `l2Book`.

**Цена/размер:** `fit_price`(правило HL), `fit_size`(как есть), `_contracts_to_coin`(÷1.0), `convert_order_price_to_string`, `_to_cloid`, `get_current_price`.

**Свечи:** `get_candles`/`_candles_request`/`single_candle_request`→`candleSnapshot`; `_update_candles`/`_update_new_candle`/`_watch_closed_candles_freshness`/`_check_for_new_candle_end`/`compare_candles`/`create_alert_message`/`get_timeframe_from_channel`/`_tf_to_minutes`/`_get_timeframe_name`/`_to_ms`/`_subscribe_candles`→WS `candle` + агрегация (логика переносится без изменений).

**Трейды:** `_update_public_trades`/`_subscribe_public_trades`→WS `trades`.

**Ордера (ядро):** `create_order`→`order` action; `cancel_order`→`cancel`; `cancel_all_orders`→`cancel`(все oid); `_get_all_orders`/`_get_all_orders_async`→`openOrders`; `get_order_status`/`reformat_order`/`unpack_all_orders`/`get_order_subtype`/`_rest_client_id_for_fills`/`_client_id_int_for_sent_map`/`_avg_entry_after_fill`/`_algo_ws_storage_key`; `_update_orders`/`_subscribe_orders`→WS `orderUpdates`+`userFills`.

**Батч:** `ws_batch_orders`/`ws_batch_orders_modify`/`ws_batch_orders_cancel`, `place_batch_orders`, `modify_batch_orders`→батч `order`/`modify`/`cancel` одним POST `/exchange`.

**Algo/trigger:** `place_trigger_algo_order`/`cancel_trigger_algo_order`/`amend_trigger_algo_order`/`get_algo_order_details`/`get_algo_orders_list`/`cancel_all_algo_orders`/`_get_all_algo_orders_async`/`get_algo_order_status`/`reformat_algo_order`/`_subscribe_trigger_orders`/`_update_trigger_orders`→`t.trigger`+`tpsl`+`grouping`; pending-trigger через `openOrders`/`orderUpdates` (флаг trigger).

**Аккаунт-стрим:** `_update_account`/`_update_positions`/`_subscribe_account`/`_subscribe_positions`→WS `webData2`/`clearinghouseState`.

**WS-инфра/жизненный цикл:** `_run_ws_loop`/`_run_ws`/`process_ws_msg`/`_ping`/`orders_processing_loop`/`_run_order_loop`/`check_ghost_orders`/`run`/`close` — каркас переносится, 3 WS-эндпоинта OKX объединяются в один WS HL; нижний слой ордеров WS→REST.

**Позиция:** `set_leverage`→`updateLeverage` action; `close_position`→reduce-only market order.

**Тесты:** `run_tests`/`test_orders`/`test_batch_orders`/`_algo_rest_latency_demo`/`_test_algo_pending_list_and_cancel_all` — портировать как приёмочные смоук-тесты HL.

---

## 10. Открытые вопросы (нужно решение перед/во время реализации)

1. **Фандинг 1ч vs 8ч (риск F):** нормализовать HL-фандинг к 8ч-эквиваленту для совместимости с калибровкой стратегии, или хранить «как есть» и адаптировать `FUNDING_TARGET_BIAS`?
2. **Динамический тик (риск C):** приемлемо ли для спейсинга сетки, что `tick_size` на HL плавает с ценой (5 sig figs)? Возможно зафиксировать тик на старте по текущей цене.
3. **Ключ для торговли:** использовать agent/API-wallet (`approveAgent`, рекомендуется) или основной ключ кошелька? Влияет на конфиг и процедуру первого запуска.
4. **`market`-ордера:** HL не имеет «чистого» market — эмулировать через `Ioc` с проскальзыванием от mark, или через `trigger.isMarket`? Нужен допустимый slippage-бюджет.
5. **Спот vs перп:** паритет только для перпов (как OKX swap), верно? Спот — вне объёма.
