# Sim-realism v3 — детальная спецификация задач

Дата: 2026-06-11. Скоуп после закрытия A1/A7/A8 (см. REALISM_AUDIT_2026-06-10.md): **A3 (equity/DD по барам), A2 (funding), A4 (SL-семплинг и гэпы), A5 (TP-fee), A6 (open-step fee)**.

**Статус 11.06: A5, A4 — внедрены; A3 — внедрена в редакции Никиты** (adverse-mark: long по low бара / short по high; O(1) на бар; точка в equity_curve добавляется ТОЛЬКО при углублении max DD — минимальная память; репорты берут max(кривая, трекер)). SL exit = breach-sample × (1∓slippage) с гардом «не лучше уровня» — in-range чуть хуже старого fill-at-level, гэп по реальному сэмплу. **A6 и A2 — НЕ одобрены, не внедрять без отдельного решения.** Все ссылки на код проверены. После пакета — полный перепрогон iter_9 (новый базлайн v3) и пере-seed тюнинга; `reeval_tuning_state` не применим (меняются цены/комиссии/equity, а не формула скора).

---

## A5. TP-fee: мёртвая maker-ветка из-за опечатки. ПЕРВЫМ — 1 строка

**Текущее поведение.** `_close_position` (trade_simulator.py:1340-1344):
```python
if reason == "take profit":      # ← строка с ПРОБЕЛОМ
    fees = trade_value * self.exchange_fee_maker
else:
    fees = trade_value * self.exchange_fee_taker
```
Все вызовы передают `reason="take_profit"` (с подчёркиванием — та же функция ниже: `elif reason == "take_profit":` :1352). Maker-ветка недостижима → **все TP-закрытия платят taker 0.05% вместо maker 0.02%**.

**Направление.** Сим ПЕССИМИСТИЧЕН (агентская оценка «оптимизм» была ошибкой — агент не заметил опечатку). Live TP — резюмирующий reduceOnly-лимит → в типичном случае maker. Масштаб: на old-прогоне TP-объём $1.44B → переплата (0.0005−0.0002)×V; на v2-прогонах — пропорционально меньше, но это прямой вычет из каждого TP.

**Изменение.** `if reason == "take_profit":` — одна строка. Опциональное уточнение (не обязательно в v3): gap-кейс, когда TP-лимит ставится уже marketable (цена пролетела уровень между циклами перестановки TP) → taker; требует прокидывания флага из check_take_profit — отложить, частота мала.

**Верификация.** Юнит-прогон 90d: суммарные fees↓, PnL TP-бакета без изменений (pnl считается до fees), final balance ↑ ровно на Δfee×TP_volume.

---

## A3. Equity/DD по каждому бару — честный знаменатель Calmar

**Текущее поведение.** `update_equity_curve` (:1462-1469) вызывается только на fill/close-событиях; между ними открытая просадка невидима. База непоследовательна: из `execute_order` приходит `balance + position.get_pnl(fill_px)` (equity в момент fill), из `_close_position`/cooldown-пути — голый `self.balance` (cash). Итоговый «Max Drawdown» (:1582) берётся из `max(drawdown_series)` (:1539), посчитанного по этим точкам; вторая независимая калькуляция DD — :2484-2490 (results). Позиция, ушедшая против на часы без fills, не увеличивает DD → **знаменатель Calmar систематически занижен** (Calmar 128 у iter_9 — верхняя оценка).

**Целевая семантика.** Equity = `balance + position.get_pnl(close)` на закрытии **каждого** 1s бара; peak/max_dd — инкрементально O(1); кривая для графиков — даунсемпл (полные 63M точек за 2y-1s = сотни MB, хранить нельзя).

**Изменения.**
1. Новые поля в `__init__` (:320 рядом с peak_balance): `self._eq_peak`, `self._eq_max_dd = 0.0`.
2. В конце `simulate_candle` (после всех шагов бара, рядом с существующим вызовом :1459):
```python
eq = self.balance + (0.0 if self.position.is_flat() else self.position.get_pnl(candle.close))
if eq > self._eq_peak: self._eq_peak = eq
else: self._eq_max_dd = max(self._eq_max_dd, (self._eq_peak - eq) / self._eq_peak)
```
3. Кривая для plot: добавлять точку в `equity_curve` раз в K баров (K=60 на 1s данных → поминутно) + как сейчас на fills (точки событий сохраняются).
4. **Репорт**: `Max Drawdown` в PERFORMANCE SUMMARY (:1582) и в results (:2500) берут `self._eq_max_dd` — обе калькуляции заменить ОДНИМ источником (убрать дубль :2484-2490 и :1539-цепочку, оставить инкрементальный трекер).
5. База точек equity_curve унифицировать: всегда equity (balance+unrealized на момент точки), не cash.

**Краевые случаи.** Старт: `_eq_peak = start_balance`. Floor у DD в compute_score (0.5%) остаётся в тюнере — не трогаем. Intrabar-экскурсия (low хуже close) сознательно НЕ учитывается — стандартная практика close-based DD; опция «mark long по low бара» (MAE-style, ещё консервативнее) — отдельным флагом, в v3 не входит.

**Верификация.** На коротком окне посчитать DD внешним скриптом по логу/кривой и сравнить с трекером (совпадение до eps). На iter_9: return не меняется вообще, Max DD ↑, Calmar ↓ — это ожидаемый и единственный эффект.

---

## A2. Funding payments — недостающая статья PnL

**Текущее поведение.** В симе funding нигде не списывается (единственное вхождение — трейс-дамп :777). `FundingLoader` (funding_loader.py) используется только как сигнал в prediction. Live-баланс OKX учитывает funding автоматически каждые 8h → системный сдвиг sim-vs-live на направленных позициях (~0.01%/8h по BTC типично; 1-3% капитала на месяцах удержания).

**Целевая семантика.** На границах сеттлмента OKX (00:00/08:00/16:00 UTC): `payment = position.total_size × mark × rate`; long (size>0) платит при rate>0, short получает; `balance -= payment` (знак учитывается автоматически: payment отрицательный для шорта при rate>0).

**Изменения.**
1. Конфиг: `FUNDING_PNL` (default **1** — v3 и есть пакет честности; `0` — для A/B и обратной совместимости старых конфигов через `settings.get('FUNDING_PNL', 1)`).
2. В `__init__` сима: при FUNDING_PNL=1 создать `FundingLoader(csv)` (путь: `funding_<COIN>USDT.csv`, ключ конфига FUNDING_CSV с этим дефолтом) и `self._next_funding_ts` = ближайшая граница 8h ≥ старта данных.
3. В `simulate_candle`: 
```python
if self.funding_loader and candle.timestamp >= self._next_funding_ts:
    rate = self.funding_loader.get_rate_at(self._next_funding_ts)
    if rate is None:
        raise ValueError(f"FUNDING_PNL=1, no funding rate at {self._next_funding_ts}")  # no silent fallbacks
    if not self.position.is_flat():
        pay = self.position.total_size * candle.open * rate
        self.balance -= pay
        self.funding_paid += pay            # отдельная строка статистики
    self._next_funding_ts += 8 * 3600 * 1000
```
4. Статистика: `funding_paid` (суммарно + counter) в PERFORMANCE SUMMARY отдельной строкой.
5. Данные: проверить покрытие `funding_BTCUSDT.csv` на 2y-окно ДО прогона (loader: первый/последний ts vs окно данных; при дыре — fail на старте, не в середине прогона). При необходимости — добор через OKX `/api/v5/public/funding-rate-history` (скрипт fetch_funding, ~50 строк, в scripts/).

**Краевые случаи.** Несколько границ внутри гэпа данных (пропуск баров) → while вместо if. Позиция flat на границе → платежа нет. Live-shadow режим: НЕ применять (live-баланс уже содержит funding с биржи) — гейт `and not live_mode`.

**Верификация.** Ручная сверка 2-3 платежей с CSV-ставкой × позицией. На iter_9: сдвиг = Σ funding по фактической траектории позиций; знак зависит от нетто-направленности стратегии (увидим).

---

## A4. SL: проверка только на close-сэмпле + фантазийная цена на гэпах

**Текущее поведение.** `check_stoploss` (:947-966) вызывается из simulate_candle 6 раз, но всегда с `candle.close`. Срабатывание: `current_price < stop_loss_price`, где уровень = `(1−stoploss)·avg_entry·(1−slippage)` (slippage вшит в УРОВЕНЬ). Fill всегда по `stop_loss_price` — даже если бар гэпнул глубоко ниже. Два следствия: (а) пробой low внутри бара с возвратом к close выше уровня — SL не срабатывает вовсе (в live市场-ордер уже ушёл бы); (б) на гэпе fill по уровню, которого путь не торговал → оптимизм на крэшах. (Примечание: `check_take_profit` уже проверяется на всех сэмплах — асимметрия только в SL. Внутри check_stoploss также мёртвый двойной `if stoploss_treshold:` :955/:958 — убрать заодно.)

**Целевая семантика (зеркало v2-конвенции триггеров).** Проверка на каждом сэмпле обхода (open→ext1→ext2→close, как TP). Цена исполнения: long → `min(stop_loss_price, current_sample·(1−slippage))`; short → `max(stop_loss_price, current_sample·(1+slippage))`. На внутрибарном пробое current≈уровню → почти как сейчас; на гэпе — по реальной цене сэмпла со слиппеджем.

**Изменения.**
1. simulate_candle: добавить вызовы `check_stoploss(sample,...)` на тех же точках, где зовётся `check_take_profit` (сейчас 4 точки), убрав close-only вызовы.
2. `check_stoploss`: exit_price из формулы выше вместо голого `stop_loss_price`; убрать мёртвый второй `if`.
3. Slippage не дублировать: уровень-условие оставить как есть (порог срабатывания), но в exit_price слиппедж применять к сэмплу, а `stop_loss_price` в min/max использовать БЕЗ повторного дисконта (он уже в уровне) — итог: `exit = min(stop_loss_price, sample*(1−slippage))` (long).

**Направление.** Смешанное: (а) больше срабатываний (внутрибарные пробои) — реалистичность↑, результат может и упасть и вырасти (ранний стоп мельче позднего); (б) гэп-цены хуже → пессимизация хвостов. Ожидаемо: Max DD честнее, SL-bucket PnL ↓ на крэш-эпизодах.

**Верификация.** Найти в 90d-окне 2-3 бара с low<SL<close — убедиться: v3 закрывает на этих барах, v2 нет; на гэп-барах exit == sample·(1−slip), не уровень. Сравнить количество SL до/после (рост = внутрибарные пробои, перечислить топ-5 эпизодов глазами).

---

## A6. Marketable-at-open лимитки: maker-fee при taker-природе

**Текущее поведение.** `should_order_execute` open-step: BID с price>open исполняется по open (:698-700) — это кросс книги (taker), но `order_subtype='limit'` → execute_order берёт maker (:1026: `if order.is_algo_order or order_subtype == 'limit_taker'`). `limit_taker` ставит только FFTStrategy. Возникает на бар-гэпах: первый уровень веба, построенного на закрытии бара N, оказывается marketable на open бара N+1 — в live такой лимит снимет ликвидность → taker.

**Изменение (минимальный механизм).**
1. `core/enums.py` Order: новое поле `taker_fill: bool = False`.
2. `should_order_execute`, обе open-step ветки (:698-700, :712-714): перед `return True, current_price` → `order.taker_fill = True`.
3. `execute_order` fee-условие: `if order.is_algo_order or order.order_subtype == 'limit_taker' or order.taker_fill:` → taker.
4. Сбрасывать флаг не нужно (ордер исполняется один раз и удаляется).

**Направление.** Пессимизация (маленькая): только open-step fills, частота = частота межбарных гэпов через первый уровень. На 1s данных гэпы мелкие — единицы процентов fills.

**Верификация.** Счётчик `taker_fill` fills в статистике; на 90d сравнить fees↑ ≈ Δfee × объём open-step fills.

---

## Порядок, ожидаемые сдвиги, упаковка

| Шаг | Задача | Диф | Ожидаемый эффект на iter_9 |
|---|---|---|---|
| 1 | A5 опечатка TP-fee | 1 строка | Balance ↑ (минус переплата taker на всём TP-объёме) |
| 2 | A3 equity/DD по барам | ~30 строк | Return =, Max DD ↑, **Calmar ↓** — главный эффект пакета |
| 3 | A4 SL-семплинг+гэпы | ~25 строк | SL чаще/честнее, хвосты хуже; DD честнее |
| 4 | A6 taker на open-step | ~10 строк | Fees ↑ чуть |
| 5 | A2 funding | ~40 строк + данные | Направленный сдвиг по фактической экспозиции |

- Коммит на шаг (атомарно), после каждого — 90d smoke (golden-числа в коммит-месседж), после всего пакета — полный 2y iter_9 → **базлайн v3**, затем пере-seed тюнинга (oow3hv2 → v3).
- Live-код не трогается вообще; shadow-sim получает те же правки автоматически, кроме funding (гейт `not live_mode`).
- Направления честности разнонаправленны (A5 вверх, A3/A4/A6/A2 вниз/нейтрально) — это нормально: цель не «пессимизировать», а убрать известную ложь в обе стороны.
