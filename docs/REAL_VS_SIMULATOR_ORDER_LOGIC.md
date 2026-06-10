# Real Trade vs Trade Simulator – Order Logic Comparison

This document summarizes differences between **real trading** (main.py + OKX client) and **trade_simulator** in how orders are placed and executed.

---

## 1. Order creation (placing)

| Aspect | Real | Simulator |
|--------|------|-----------|
| **Source of orders** | Same: `OrderWebCounter.create_order_web()` → `prepare_order()` with `client.fit_price()`, `client.fit_size()` | Same – simulator uses the same `order_web_counter` and client for building the web |
| **Batch limit orders** | `ws_batch_orders` / `place_batch_orders`: sends `order.price`, `order.size` (no `reduceOnly` in request body; OKX defaults to false) | N/A – orders live in memory only |
| **Single orders (trigger, market, close)** | `create_order(..., reduceOnly=True)` for close; trigger/market use `reduceOnly=False`; close uses `get_position()` for size (not `fit_size`) | N/A |
| **reduceOnly** | Batch: not sent (effectively open-only). Single: `True` for close, `False` for trigger/market | No concept – position is updated in `execute_order()` |

**Difference:** Real close uses raw `get_position()` size; trigger/market orders use `o.size` from the (already fitted) order. If exchange has a minimum size, close could in theory fail; usually closing full position is fine.

---

## 2. Execution trigger (when an order “fills”)

| Aspect | Real | Simulator |
|--------|------|-----------|
| **Driver** | Exchange fill events (WebSocket / REST) | Candle OHLC: `simulate_candle()` walks open→high→low→close and calls `check_asks` / `check_bids` at each price |
| **Price used** | N/A (exchange decides) | Single `current_price` per step (open, high, low, or close) |
| **Limit fill condition** | Exchange matches limit price with market | `should_order_execute`: bid if `order.price >= current_price`, ask if `order.price <= current_price` |
| **Trigger fill condition** | `check_for_triggers`: bid when `orderbook['asks'][0][0] <= trigger_price`, ask when `orderbook['bids'][0][0] >= trigger_price`; then send **market** order | `should_order_execute`: algo bid when `current_price >= trigger_price`, algo ask when `current_price <= trigger_price`; execute at `order.price` (no market order) |

**Difference:** Real triggers use **orderbook** best bid/ask; simulator uses **candle** price. So trigger timing can differ (e.g. wicks vs last trade). Simulator also assumes trigger fills at limit price; real trigger sends a market order so fill price is different (slippage).

---

## 3. Execution result (price, size, fees)

| Aspect | Real | Simulator |
|--------|------|-----------|
| **Execution price** | `deal['factual_price']` (avg fill from exchange; can differ from limit) | Limit: `order.price`. Trigger: `order.price`. No slippage model |
| **Execution size** | `deal['factual_amount_coin']` (can be partial fill) | Always full `order.size` |
| **Partial fills** | Supported: order stays in list until `fully_executed`; position updated with `factual_amount_coin` each fill | Not supported: always full fill, then order removed |
| **Fees** | `factual_fee` from exchange; used in DB and reporting | Maker/taker from config; applied in `execute_order()` (no exchange fee feed) |

**Difference:** Simulator is “ideal”: full size, limit price, config fees. Real has slippage, partials, and actual fees.

---

## 4. Post-execution: order web and `last_executed_order`

| Aspect | Real | Simulator |
|--------|------|-----------|
| **Update order** | `update_order_web(deal)`: sets `o.execution_price = deal['factual_price']`; does **not** set `o.size = deal['factual_amount_coin']` | `execute_order`: uses `order.size` as-is; order removed after execution |
| **Remove from list** | Only when `deal['status'] == OrderStatus.FULLY_EXECUTED` | Immediately after execution |
| **Rebuild web** | Only when `deal['order_type'] == 'limit'`: `create_and_manage_order_web(..., deal['factual_price'], self.last_executed_order)` | After every execution: `create_order_web(...)` (with `last_executed_order` set to None for trigger) |
| **last_executed_order** | Set only for **limit** fills (`order_type == 'limit'`). For **market** (trigger/close) deals, `update_order_web` returns early and **does not** update or clear `last_executed_order` | Set for limit-like subtypes: `last_executed_order = order if order.order_subtype.startswith('limit') else None`; so trigger clears it |

**Important difference:** After a **trigger (market) fill** in real trading:

- `update_order_web` returns at `if deal['order_type'] != 'limit'`, so it never updates or clears `last_executed_order` and never rebuilds the web for that deal.
- `last_executed_order` can remain the **previous limit order** until the next limit fill.
- The next time `create_and_manage_order_web` runs (e.g. next candle or another flow), it uses that stale `last_executed_order`, so `first_bid_price` / `first_ask_price` in `OrderWebCounter` may be wrong.

**Recommendation:** In real flow, when `deal['order_type'] != 'limit'` (trigger/close), either:

- set `self.last_executed_order = None` (and optionally still call `create_and_manage_order_web` with current price), or  
- at least set `last_executed_order = None` so the next web build does not anchor to an old limit order.

**Status (2026-06-10): implemented** (commit 638f6f7). In `main.py update_order_web`, algo trigger fills whose `client_id` is in the web lists go through the same cleanup/rebuild path as limit fills: the executed order is removed, `last_executed_order` is set to `None` for non-limit subtypes, and the web is rebuilt. Non-web market fills (SL / `close_position`) clear `last_executed_order` and return early. Note: when `create_and_manage_order_web` is called with a `None` anchor (including the routine per-candle call), it falls back to `self.simulator.last_executed_order` — anchoring is effectively delegated to the shadow simulator's state, which clears its own anchor on trigger fills per the simulator semantics above.

---

## 5. Fee logic (maker vs taker)

| Aspect | Real | Simulator |
|--------|------|-----------|
| **Source** | Exchange `factual_fee` (and fee rate derived from it) | Config: `exchange_fee_maker`, `exchange_fee_taker` |
| **Taker vs maker** | Determined by exchange (order type and execution) | In `execute_order`: taker if `order.is_algo_order or order.order_subtype == 'limit_taker'`, else maker |

Logic is aligned in intent (limit = maker, algo/limit_taker = taker); real uses actual fees, simulator uses config.

---

## 6. Size/price fitting

| Aspect | Real | Simulator |
|--------|------|-----------|
| **When building orders** | `OrderWebCounter.prepare_order()` uses `client.fit_price(price)` and `client.fit_size(fit_size)` | Same – same `order_web_counter` and client |
| **When sending to exchange** | Batch: `order.price`, `order.size` (no extra fit in `ws_batch_orders`). Single: `create_order(price, size, ...)` – price/size not re-fitted in client | N/A |
| **At execution (sim)** | Commented out: `# order.size = self.client.fit_size(order.size)` – execution uses `order.size` as-is | Same – no extra fit at execution |

So both paths rely on fitting at order **creation**; real does not re-fit when sending (orders are already fitted). Simulator does not re-fit at execution.

---

## 7. Summary of actionable differences

1. **Trigger/market fills (real):** `last_executed_order` is not updated or cleared, and the web is not rebuilt. This can leave a stale anchor for the next order web. Consider setting `last_executed_order = None` (and optionally rebuilding web) when `deal['order_type'] != 'limit'`.

2. **Execution price:** Simulator always uses limit/trigger price; real uses `factual_price`. If you want sim to be closer to real, you could add a simple slippage model (e.g. taker execution at worse price).

3. **Partial fills:** Real supports them; simulator does not. If you need backtests to reflect partial fills, you’d add partial-fill handling in `execute_order` and in web rebuild (e.g. reduce order size or add a “remaining size” concept).

4. **Close position size (real):** Uses `get_position()` without `fit_size`. Usually fine; if you hit exchange min-size on close, consider `fit_size(abs(get_position()))` (or similar) for the close order size.

5. **Batch orders (real):** `reduceOnly` is not in the batch body; OKX defaults to false, which matches “open only” for MM. No change needed unless you later add reduce-only batch orders.

If you want, the next step can be a small patch for (1) in `main.py` (set `last_executed_order = None` and optionally call `create_and_manage_order_web` for non-limit deals).

---

## 8. Live mode: main vs simulator order web divergence (FIXED)

| Aspect | Real (main) | Simulator |
|--------|-------------|-----------|
| **Trigger** | 3m (or non-1s) candle close → `count_order_web` | 1s candle close → `simulate_single_candle` |
| **Order lists passed to create_order_web** | `main.bid_orders`, `main.ask_orders` | Was: `simulator.bid_orders`, `simulator.ask_orders` |
| **Shared state** | Both use same `order_web_counter` | Mutates `trade_params`, `first_bid_price`, `similar_counts` |

**Problem:** Main runs first on 3m candle and creates the order web. Simulator runs shortly after on 1s candle. The shared `order_web_counter` has `params_changed = False` after main's run. When simulator calls `create_order_web` with its own (stale) `simulator.bid_orders`/`ask_orders`, it hits the early return at line 481 and returns those stale orders without rebuilding. Result: main has fresh prices (e.g. ASK #0 at 1.6063) while simulator keeps old prices (1.6108). Real order fills, simulator does not.

**Fix:** In live mode, the simulator passes `main.bid_orders` and `main.ask_orders` (and real `position`) to `create_order_web`. This ensures:
1. When the early return fires, it returns main's orders (correct, in sync).
2. When a full rebuild runs, it reuses main's client_ids and produces the same web.

---

## 9. Live mode: similar_counts / first_bid_price divergence (FIXED)

**Problem:** Main and simulator both call `create_order_web` and share `order_web_counter`. On a new compute candle (e.g. 3m close), main runs `count_order_web` → `create_order_web` and increments `similar_counts` when `prediction.timestamp` changes. Almost simultaneously, a 1s candle arrives and the simulator runs `simulate_single_candle` → `create_order_web` for the same new prediction. The simulator's call sees the already-incremented `similar_counts` (e.g. 4 > threshold 3), triggers the reset branch, and recomputes `first_bid_price` / `first_ask_price` from `current_price`. Main built its web with the old anchor; the simulator builds a different web with the reset anchor → different order prices, different fills (sim executes, real does not).

**Fix:** In `order_web_counter.create_order_web`, only reset `first_bid_price` / `first_ask_price` when **this invocation** increments `similar_counts` and exceeds the threshold. Track `did_increment`; if the timestamp did not change (same prediction as previous caller), we don't increment, so we don't reset. The simulator then uses the same `first_bid_price` / `first_ask_price` as main.
