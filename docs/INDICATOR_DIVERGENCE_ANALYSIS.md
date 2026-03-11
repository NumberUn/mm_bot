# Анализ расхождения индикаторов: Log (offline) vs Sim (live)

## 1. Наблюдаемые расхождения

При сравнении через `compare_deals_indicators.py`:

| Индикатор | Типичное расхождение | Пример |
|-----------|----------------------|--------|
| trend_s   | 55–84%               | Log=0.84, Sim=0.48 (Δ=+55%) |
| trend_g   | ~31% (постоянно)     | Log=1.13, Sim=1.54 (Δ=-31%) |
| trend_m   | 17–70%               | Log=0.46, Sim=0.55 (Δ=-17%) |
| vol_s     | 2–3%                 | Log=0.67, Sim=0.69 (Δ=-2.7%) |
| atr_g     | ~0.64% (почти константа) | Log=3153, Sim=3133 |
| first_ask/first_bid | Sim=0 при stop_loss | Log имеет orderbook, Sim сброшен |

---

## 2. Корневые причины

### 2.1 Разные источники данных (главная причина)

| Режим | 1s данные (симуляция) | Compute (3m/15m/1H для индикаторов) |
|-------|------------------------|-------------------------------------|
| **Log (offline)** | `pars_backtest.csv` | `3m_BTC_4y.csv` |
| **Sim (live)**   | OKX WebSocket (real-time) | Агрегация 1s из WebSocket |

**Проблема:** Offline использует два разных файла. Свеча 3m в `3m_BTC_4y.csv` может отличаться от 3m, построенной из `pars_backtest.csv`:
- Разные источники (REST API vs trades)
- Разная агрегация OHLCV
- Разные границы свечей

### 2.2 Смещение по времени (timestamp alignment)

- **Log:** timestamp сделки = граница 1s свечи (17:31:00)
- **Sim:** timestamp = точное время исполнения (17:31:31)

При «совпадении» Log 17:31:00 и Sim 17:31:31 сравниваются индикаторы с разницей 31 секунда. За это время могли прийти новые 1s свечи → другие индикаторы.

### 2.3 Разный pred_ts (prediction timestamp)

- **Log:** pred_ts=16:30 (UTC), deal в 17:31 (local)
- **Sim:** pred_ts может отличаться на 1–2 минуты из-за разного момента закрытия 3m свечи

### 2.4 first_ask/first_bid = 0 в Sim

При stop_loss/take_profit вызывается `_close_position` → сброс `first_bid_price=0, first_ask_price=0` перед следующим web. Diagnostics сохраняются до сброса, но при некоторых сценариях Sim может иметь 0.

---

## 3. Цепочка данных

```
Log (offline):
  pars_backtest.csv (1s) ──► run_simulation (candle-by-candle)
  Ẋ
  3m_BTC_4y.csv (3m) ──► compute_predictions ──► pred_cache ──► prediction
  (НЕ связан с pars_backtest!)

Sim (live):
  WebSocket 1s ──► extend_dataframe ──► prediction_module.predict() ──► prediction
  (Единый источник)
```

**Вывод:** В offline два независимых источника. В live — один. Это и даёт расхождение индикаторов.

---

## 4. Рекомендуемые исправления

### 4.1 [Критично] Единый источник для offline: COMPUTE_FROM_SEC_CANDLES

Строить compute_data (3m/15m/1H) из того же 1s файла, что и симуляция:

```
pars_backtest.csv (1s) ──┬─► run_simulation
                         └─► resample to 3m ──► compute_predictions ──► pred_cache
```

Добавить в config:
```ini
; Строить 3m/15m/1H из SEC_CANDLES вместо COMPUTE_CANDLES (для консистентности)
COMPUTE_FROM_SEC_CANDLES = 1
```

### 4.2 [Важно] Сравнение по pred_ts

В `compare_deals_indicators.py` при сравнении индикаторов:
- Группировать по `pred_ts` (3m candle), а не по deal timestamp
- Сравнивать только пары с одинаковым pred_ts

### 4.3 [Опционально] Replay live в offline

Для точного сравнения Log vs Sim:
1. Записывать live 1s candles в CSV во время работы бота
2. Запускать offline backtest на этом CSV с `COMPUTE_FROM_SEC_CANDLES=1`
3. Сравнивать с simulator_deals, записанными в тот же период

---

## 5. Ожидаемый эффект

| Исправление | Эффект |
|-------------|--------|
| COMPUTE_FROM_SEC_CANDLES | Индикаторы offline станут консистентны (один источник). Сравнение Log vs Sim по-прежнему будет отличаться (live vs historical), но расхождение уменьшится при использовании записанного live CSV. |
| Сравнение по pred_ts | Более честное сравнение — одинаковый момент предсказания. |

---

## 6. Итог

Расхождение индикаторов вызвано **разными источниками данных**, а не ошибкой в коде. Критичное улучшение — использовать один и тот же 1s источник для симуляции и для compute при offline backtest.
