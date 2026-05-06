# MM Position Bot

A **market-making** trading system for **OKX** perpetual swaps. It combines **multi-timeframe technical analysis**, **dynamic order webs** (maker limits and **algo trigger** orders), and a **trade simulator** that mirrors live logic for backtests and shadow fills on 1s candles.

---

## Core idea

1. **Signals** — On each short-timeframe bar close, a `PredictionModule` updates OHLCV across **short / medium / long / global** horizons and computes indicators (trend strength, volatility scores, Bollinger-style bands, ATR-based support/resistance, momentum with optional **volume confirmation**).

2. **Two regimes**
   - **Classic MM** — When trend is weak or volatility is below thresholds, the bot places a **symmetric limit web** around an inventory-adjusted mid: bids below and asks above, with spreads driven by ATR, BB distance, trend, and volatility knobs from config.
   - **Trend regime** — When **weighted trend strength** and **volatility score** exceed configured thresholds, `OrderWebCounter` switches to **trend prevention**: **trigger** (algo) ladders toward resistance/support, plus a separate “take-profit” style grid to reduce exposure along the trend. Intent: avoid being run over by strong directional moves while still participating with controlled size.

3. **Execution on OKX** — Limits and **trigger** orders are sent via `OKXClient` (REST + WebSocket): order book, positions, closed candles, fills, and algo lifecycle. Trigger semantics follow OKX (trigger price vs last at placement); the simulator models that with `trigger_price`, `trigger_ref_last_px`, and an intrabar **price envelope** (current 1s bar plus optional union with the previous bar) so fills do not assume prices the path never traded.

4. **Same brain, two runtimes** — `OrderWebCounter` builds orders for both **live** (`main.py` / `MMBot`) and **`MarketMakingSimulator`** (`trade_simulator.py`), so research and production share sizing, spreads, and regime rules.

---

## Main components

| Piece | Role |
|--------|------|
| `main.py` | Async bot: WS loops, `create_and_manage_order_web`, stop-loss / take-profit handling, optional CSV history, prediction cache, Telegram alerts. |
| `clients/okx.py` | OKX REST/WS: balances, positions, orders, **candle-aligned** local timestamps, closed-bar watchdog, soft reload on stale feeds. |
| `prediction_module.py` | Multi-TF DataFrames, `PredictionResult` per bar, incremental `extend_dataframe_with_candle`. |
| `order_web_counter.py` | `calculate_trading_parameters`, classic web, `create_trend_prevention_web` (trigger ladders + regime closes). |
| `trade_simulator.py` | Backtest / 1s live mirror: equity curves, PnL by order type, intrabar path (open→high/low→close), algo fill rules. |
| `core/enums.py` | `Candle`, `Order`, `PredictionResult`, timeframes, shared indicator windows. |
| `database.py` | Persistence for orders/deals where used. |
| `core/timeframe_candles.py` | Building higher timeframes from the short TF. |

---

## Configuration

Settings live in an INI file (e.g. `config_btc.ini`) passed as the first argument:

```bash
python main.py config_btc.ini
```

Important groups include **leverage**, **SHORT/MEDIUM/LONG/GLOBAL** timeframes, **MM_WEB_DEPTH**, spread multipliers (ATR, BB, trend, volatility), **TREND_TRESHOLD** / **VOL_THRESHOLD** / **TREND_REGIME_GAIN**, **SLIPPAGE**, and **OKX** API keys. Comments in the INI files document each knob.

---

## Data flow (live)

1. **Closed** short-TF candles from WebSocket feed `PredictionModule` and append to rolling history.
2. New **prediction** → `OrderWebCounter.create_order_web` → place/update/cancel orders on the exchange.
3. Fills and positions feed back into the next web (position, balance, last fill).

---

## Simulator vs live

- The simulator uses the **same** order construction and fee assumptions where possible.
- **Intrabar** logic walks the 1s candle in a fixed order (bearish vs bullish path) and applies algo rules with a **path** envelope so trigger fills align with **touched** prices, not a single naive inequality.

Use the simulator for strategy tuning; validate on paper or small size before relying on live triggers.

---

## Utilities

The repo includes scripts for **historical CSV** maintenance, merging caches, plotting indicators, and combining performance reports. They are optional operational tooling around the core bot.

---

## Requirements

- Python 3.10+ recommended (see your environment for `pandas`, `numpy`, `aiohttp`, `uvloop`, etc.).
- OKX API credentials with permissions matching how you run the bot (trade / read).

---

## Disclaimer

This software is for **research and automation** at your own risk. Cryptocurrency trading involves substantial loss risk. No warranty is implied; test thoroughly and comply with exchange rules and local regulations.
