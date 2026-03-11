# Анализ обрезания датафрейма и экспоненциальных индикаторов в live-воркфлоу

## 1. Места обрезания (truncation) датафрейма

### 1.1 main.py — CSV и исторические данные

| Место | Код | Эффект |
|-------|-----|--------|
| `_save_candles_to_csv` | `combined_df = combined_df.iloc[-max_candles:]` | Обрезка с начала: оставляются последние N свечей |
| `update_historical_csv_from_api` | `dataframe = dataframe[dataframe.index >= two_weeks_ago]` | Обрезка старых данных: остаётся последние ~14 дней |
| `_fetch_candles_incremental` | `combined_df = combined_df.iloc[-max_candles:]` | Обрезка при сохранении в CSV |

### 1.2 main.py — критическая замена compute_data_df (gap path)

```python
# append_candle_to_csv, при обнаружении gap:
self.prediction_module.compute_data_df['short'] = self.update_historical_csv_from_api(
    self.prediction_module.compute_data_df['short']
)
```

- Полная замена `compute_data_df['short']` на результат API (сырые OHLCV из CSV).
- Medium/long/global не пересобираются — остаётся рассинхрон с short.
- Новый short не содержит колонок индикаторов (ema, macd, rsi и т.д.).

### 1.3 market_extremes_calculator.py

```python
valid_df[timeframe] = df[timeframe].iloc[-data_timespan_candles:].copy()
```

- Обрезка для расчёта экстремумов.
- Используются уже посчитанные индикаторы, обрезка не влияет на их значения.

### 1.4 prediction_module / c_prediction_wrapper

- В `extend_dataframe_with_candle` обрезки нет, только append.
- Дедупликация по индексу: `df[~df.index.duplicated(keep='last')]` — не меняет историю.

---

## 2. Экспоненциальные индикаторы (EMA, MACD)

### 2.1 Защита в prediction_module

В `_update_indicators_for_last_row` (строки 287–315) явно учтена обрезка:

```python
# Exponential moving averages - using manual recursive method to maintain infinite history
# This avoids "resetting" the EMA when the dataframe is trimmed (truncating early history)
# Get previous EMA values (from the second to last row)
if len(df) > 1:
    prev_row = df.iloc[-2]
    prev_ema = prev_row.get('ema', np.nan)
    ...
```

- EMA считается рекурсивно: `new_ema = alpha * current + (1-alpha) * prev_ema`.
- При обычном append `prev_ema` берётся из предыдущей строки — история сохраняется.
- При обрезке с начала: если `prev_ema` есть в `iloc[-2]`, EMA не сбрасывается.

### 2.2 Когда EMA может «сброситься»

1. **Полная замена short (gap path, main.py:593)**  
   - Новый short — сырые OHLCV без колонок ema/macd/rsi.  
   - `prev_row.get('ema', np.nan)` → NaN.  
   - Используется fallback: `close_series.ewm(span=span, adjust=False).mean().iloc[-1]`.  
   - EMA пересчитывается по обрезанному окну — фактически «сброс» на новую историю.

2. **Первый запуск / get_start_dataframe**  
   - `_add_technical_indicators` вызывает `df['close'].ewm(...)` на полном датафрейме.  
   - Если датафрейм уже обрезан (например, 14 дней), EMA считается только по этому окну — это ожидаемо.

3. **Нет обрезки внутри prediction_module**  
   - `extend_dataframe_with_candle` только добавляет строки.  
   - Регулярный live-путь не обрезает данные и не сбрасывает EMA.

---

## 3. Выводы

| Сценарий | Сброс EMA? | Риск |
|----------|------------|------|
| Обычный live (append) | Нет | Низкий |
| Обрезка CSV (`iloc[-max_candles]`) | Нет (данные в prediction_module не обрезаются напрямую) | Низкий |
| Gap path: замена `compute_data_df['short']` | Да | Высокий |
| market_extremes (iloc[-N:]) | Нет | Низкий |

### Критическая проблема: gap path (main.py:593)

При обнаружении gap в `append_candle_to_csv`:

1. `compute_data_df['short']` полностью заменяется на сырые OHLCV.
2. Medium/long/global не пересобираются — рассинхрон таймфреймов.
3. Индикаторы (в т.ч. EMA) пересчитываются только для последней строки; при `prev_ema=NaN` EMA инициализируется заново по обрезанному окну.
4. Возможны некорректные предсказания до стабилизации индикаторов.

---

## 4. Рекомендации

1. **При замене short в gap path:**
   - Пересобирать medium/long/global из нового short.
   - Вызывать `_add_technical_indicators` для всего нового short (или хотя бы для последних N строк с учётом lookback), а не только для последней строки.

2. **Сохранение EMA при замене:**
   - Либо не заменять весь short, а только дополнять/исправлять данные.
   - Либо после замены выполнять полный пересчёт индикаторов через `_add_technical_indicators` на новом short.

3. **Проверка:**
   - Добавить логирование при срабатывании gap path.
   - После замены проверять наличие колонок индикаторов и при их отсутствии вызывать пересчёт.
