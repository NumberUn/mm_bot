# Анализ расхождения данных и предсказаний

## Резюме

**Причина расхождения:** Используются два разных источника свечных данных:
- `historical_candles_BTC_3m.csv` — для live-бота (OKX API + WebSocket)
- `3m_BTC_4y.csv` — для offline-симулятора и pred_cache

Данные в этих файлах **различаются** для одних и тех же timestamp. В результате предсказания, рассчитанные на сервере (из 3m_BTC_4y) и локально (из historical_candles), расходятся уже с первой свечи.

---

## 1. Сравнение CSV-файлов

### Перекрытие
- **historical_candles_BTC_3m.csv:** ~72 484 строк, 2025-10-11 → 2026-03-11
- **3m_BTC_4y.csv:** ~833 709 строк, 2021-06-08 → 2026-03-11
- **Общих строк:** 72 484

### Различия в данных
| Тип | Количество |
|-----|------------|
| Отличия OHLC (open/high/low/close) | 467 ячеек в 427 строках |
| Отличия volume | 71 643 ячеек |

### Примеры расхождений (последние свечи)

| Timestamp | Поле | historical_candles | 3m_BTC_4y |
|-----------|------|-------------------|-----------|
| 2026-03-11 11:51 | close | 69289.5 | 69313.6 |
| 2026-03-11 11:51 | volume_coin | 765.12 | 622.58 |
| 2026-03-11 11:57 | low | 69117.3 | 69174.0 |
| 2026-03-11 11:57 | close | 69143.9 | 69222.0 |
| 2026-03-11 11:57 | volume_coin | 407.70 | 162.69 |

Различия в OHLC и объёмах приводят к разным индикаторам (SMA, ATR, ROC и т.д.) и, как следствие, к разным предсказаниям.

---

## 2. Сравнение предсказаний

### pred_cache (pred_cache_BTC_3-15-60-1440.db)
- Источник данных: **3m_BTC_4y.csv** (через `compute_predictions` в trade_simulator)
- Используется при offline-симуляции

### btc_log.txt (live-сервер)
- Источник данных: **historical_candles_BTC_3m.csv** (через `_historical_csv_path` в main.py)
- Предсказания считаются в реальном времени из текущего `compute_data_df`

### Пример для timestamp 2026-03-11 12:51:00

| Поле | pred_cache (3m_BTC_4y) | btc_log (historical_candles) |
|------|------------------------|------------------------------|
| current_price | 69260.7 | 69260.7 |
| volatility_score_short | 0.5377 | 0.5424 |
| trend_strength_short | -0.3143 | -0.2948 |
| atr_short | 97.44 | 100.07 |

Цена совпадает, но индикаторы и предсказания расходятся из‑за разных входных свечей.

---

## 3. Откуда берутся данные

| Файл | Использование | Источник |
|------|---------------|----------|
| historical_candles_BTC_3m.csv | Live-бот (main.py) | OKX REST API + WebSocket |
| 3m_BTC_4y.csv | Offline-симулятор, pred_cache | Отдельный исторический датасет (другая биржа/агрегация?) |

---

## 4. Рекомендации

### Вариант A: Единый источник для live и offline
1. Использовать **только** `historical_candles_BTC_3m.csv` и для live, и для симулятора.
2. Пересчитать pred_cache на основе `historical_candles_BTC_3m.csv`.
3. Удалить или не использовать `3m_BTC_4y.csv` в live/offline-пайплайне.

### Вариант B: Синхронизация источников
1. Выяснить происхождение `3m_BTC_4y.csv` (биржа, API, агрегация).
2. Если это другой источник — привести к одному (например, только OKX).
3. Либо заменить `3m_BTC_4y.csv` на данные из того же OKX-источника, что и `historical_candles`.

### Вариант C: Разделение сценариев
- Live: только `historical_candles` (OKX).
- Offline/backtest: отдельный датасет с явной пометкой источника.
- Не смешивать pred_cache между live и offline.

---

## 5. Технические детали

- **Live-бот:** `main.py` → `_historical_csv_path()` → `historical_candles_{COIN}_{SHORT_TIMEFRAME}m.csv`
- **Offline-симулятор:** `trade_simulator.py` → `config['SETTINGS']['COMPUTE_CANDLES']` → CSV из конфига (например `3m_BTC_4y.csv`)
- `compute_predictions()` → заполняет pred_cache из `compute_data`

Проверьте в `config_btc.ini` (или аналоге):
```ini
[SETTINGS]
COMPUTE_CANDLES = 3m_BTC_4y.csv   # ← источник для offline/pred_cache
```
Если `COMPUTE_CANDLES` указывает на `3m_BTC_4y.csv`, а live использует `historical_candles_BTC_3m.csv` — это и есть причина расхождения.
