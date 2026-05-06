import math
import numpy as np
from strategies.base_strategy import BaseStrategy
from core.enums import Order, OrderType


class PocProfileStrategy(BaseStrategy):
    """
    POC + VAH/VAL (Volume Profile) market-making strategy.

    Computes a volume profile from recent candles to identify:
      - POC  : Point of Control — the price level with the most traded volume
      - VAH  : Value Area High  — upper boundary of the 70 % value area
      - VAL  : Value Area Low   — lower boundary of the 70 % value area

    Bids are placed near VAL, asks near VAH.  When price breaks through
    VAH or VAL by more than POC_BREAK_THRESHOLD the open position is
    closed and trading is paused until a new POC forms.
    """

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def __init__(self, prediction_module, settings, maker_fee, taker_fee,
                 min_size, last_id, client):
        super().__init__(prediction_module, settings, maker_fee, taker_fee,
                         min_size, last_id, client)

        # --- Strategy-specific config -----------------------------------
        self._lookback = int(settings.get('POC_LOOKBACK_CANDLES', '500'))        # unused (kept for compat)
        self._num_bins = int(settings.get('POC_PRICE_BINS', '100'))              # unused (kept for compat)
        self._value_area_pct = float(settings.get('POC_VALUE_AREA_PCT', '0.70'))  # unused (kept for compat)
        self._bid_offset = float(settings.get('POC_BID_OFFSET', '0.001'))
        self._ask_offset = float(settings.get('POC_ASK_OFFSET', '0.001'))
        self._break_threshold = float(settings.get('POC_BREAK_THRESHOLD', '0.002'))
        self._recalc_interval = int(settings.get('POC_RECALC_INTERVAL', '60'))   # unused (kept for compat)
        self._web_depth = int(settings.get('POC_WEB_DEPTH', '5'))

        # 'SHORT' / 'MEDIUM' / 'LONG' / 'GLOBAL'  →  dict key
        _tf_raw = settings.get('POC_TIMEFRAME', 'SHORT')
        self._timeframe_key = _tf_raw.lower()   # 'short', 'medium', 'long', 'global'

        # Minimum order size threshold (same pattern as other strategies)
        self.min_size_treshold = self.min_size * float(
            settings.get('MIN_SIZE_TRESHOLD', '2'))

        self._debug = settings.get('STRATEGY_DEBUG', '0') == '1'

        # --- Internal state ---------------------------------------------
        self._poc: float = 0.0
        self._vah: float = 0.0
        self._val: float = 0.0
        self._last_profile_ts = None
        self._trading_paused: bool = False
        self._prev_poc: float = 0.0  # unused (kept for compat)

    # ------------------------------------------------------------------
    # Prediction-based profile update
    # ------------------------------------------------------------------

    def _update_from_prediction(self, prediction) -> bool:
        """Read POC/VAH/VAL from PredictionResult for the configured timeframe.
        Returns True if valid values were found."""
        tf = self._timeframe_key  # 'short', 'medium', 'long', 'global'
        poc = getattr(prediction, f'poc_{tf}', None)
        vah = getattr(prediction, f'vah_{tf}', None)
        val = getattr(prediction, f'val_{tf}', None)

        if poc is None or vah is None or val is None:
            if self._debug:
                self.print(f"[POC] prediction missing poc/vah/val for tf='{tf}': "
                           f"poc={poc} vah={vah} val={val}")
            return False
        if poc == 0.0 or vah == 0.0 or val == 0.0:
            if self._debug:
                self.print(f"[POC] poc/vah/val are zero for tf='{tf}': "
                           f"poc={poc} vah={vah} val={val}")
            return False
        if vah <= val:
            if self._debug:
                self.print(f"[POC] invalid range: vah={vah} <= val={val}")
            return False

        old_poc = self._poc
        self._poc = float(poc)
        self._vah = float(vah)
        self._val = float(val)
        self._last_profile_ts = getattr(prediction, 'timestamp', None)

        # Resume trading if POC shifted significantly while paused
        if (old_poc > 0 and self._trading_paused
                and abs(self._poc - old_poc) / old_poc > 0.005):
            self._trading_paused = False
            if self._debug:
                self.print(f"[POC] trading resumed: poc shifted from {old_poc:.2f} to {self._poc:.2f}")

        if self._debug:
            self.print(f"[POC] updated from prediction: poc={self._poc:.2f} vah={self._vah:.2f} val={self._val:.2f}")
        return True

    # ------------------------------------------------------------------
    # Main strategy method
    # ------------------------------------------------------------------

    def create_order_web(self,
                         candle_index,
                         current_price: float,
                         current_time,
                         last_executed_order,
                         position: float,
                         balance: float,
                         prediction,
                         bid_orders: list,
                         ask_orders: list,
                         trend_regime) -> tuple:
        """
        Return (new_bid_orders, new_ask_orders, changed) for this candle.
        """

        # --- 1. Update POC/VAH/VAL from prediction -----------------------
        profile_ok = self._update_from_prediction(prediction)
        if not profile_ok:
            return [], [], False

        # --- 2. Paused after breakout ----------------------------------
        if self._trading_paused:
            return [], [], False

        # --- 3. Balance guard ------------------------------------------
        if balance == 0:
            return [], [], False

        # --- 4. Breakout detection (only when carrying a position) -----
        if position > 0:
            # Long position: close if price breaks above VAH
            if current_price > self._vah * (1.0 + self._break_threshold):
                close_price = self.client.fit_price(
                    current_price * (1.0 - self.slippage))
                close_size = self.client.fit_size(abs(position))
                close_order = Order(
                    client_id=self.get_client_id(),
                    order_side=OrderType.ASK,
                    price=close_price,
                    size=close_size,
                    timestamp=current_time,
                    order_subtype="limit",
                    is_algo_order=False,
                    index=0,
                )
                self._trading_paused = True
                if self._debug:
                    self.print(f"[POC] *** BREAKOUT ABOVE VAH *** price={current_price:.2f} vah_thresh={self._vah * (1.0 + self._break_threshold):.2f}")
                return [], [close_order], False

        elif position < 0:
            # Short position: close if price breaks below VAL
            if current_price < self._val * (1.0 - self._break_threshold):
                close_price = self.client.fit_price(
                    current_price * (1.0 + self.slippage))
                close_size = self.client.fit_size(abs(position))
                close_order = Order(
                    client_id=self.get_client_id(),
                    order_side=OrderType.BID,
                    price=close_price,
                    size=close_size,
                    timestamp=current_time,
                    order_subtype="limit",
                    is_algo_order=False,
                    index=0,
                )
                self._trading_paused = True
                if self._debug:
                    self.print(f"[POC] *** BREAKOUT BELOW VAL *** price={current_price:.2f} val_thresh={self._val * (1.0 - self._break_threshold):.2f}")
                return [close_order], [], False

        # --- 5. Order sizing -------------------------------------------
        base = self.base_balance if self.base_balance > 0 else balance
        max_position_value = base * self.max_leverage
        max_position_coin = max_position_value / current_price if current_price > 0 else 0.0
        order_size = max_position_coin / self._web_depth if self._web_depth > 0 else 0.0

        # --- 6. BID orders (buy side) --------------------------------------
        # Layout of the VAL..POC zone:
        #   Closing bids: start at POC and step DOWN toward VAL
        #                 (most aggressive price first → fills quickly to close short)
        #   Entry bids  : start at VAL and step UP toward POC
        #                 (cheapest entry first → conservative long accumulation)
        # Entry bids are suppressed when position has reached the long limit or
        # when the computed price would be at/above current price (instant fill).
        val_to_poc = max(self._poc - self._val, 1e-8)
        bid_step = val_to_poc / max(self._web_depth, 1)

        # How many slots are reserved for closing an existing short position?
        closing_bid_count = 0
        if position < 0 and order_size > 0:
            closing_bid_count = min(
                self._web_depth,
                math.ceil(abs(position) / order_size)
            )

        new_bid_orders: list[Order] = []
        for i in range(self._web_depth):
            if i < closing_bid_count:
                # Closing bid: from POC downward toward VAL
                bid_price = self._poc - i * bid_step
            else:
                # Entry bid: from VAL upward toward POC.
                # Guard: skip if already at or beyond long limit.
                if position >= max_position_coin:
                    continue
                # Guard: skip if price is at/above current price (would fill
                # immediately as a taker, defeating limit-order intent).
                bid_price = self._val + (i - closing_bid_count) * bid_step
                if bid_price >= current_price:
                    continue

            bid_price = self.client.fit_price(bid_price)
            bid_size = self.client.fit_size(order_size)

            if bid_size < self.min_size_treshold:
                continue

            new_bid_orders.append(Order(
                client_id=self.get_client_id(),
                order_side=OrderType.BID,
                price=bid_price,
                size=bid_size,
                timestamp=current_time,
                order_subtype="limit",
                is_algo_order=False,
                index=i,
            ))

        # --- 7. ASK orders (sell side) -------------------------------------
        # Layout of the POC..VAH zone:
        #   Closing asks: start at POC and step UP toward VAH
        #                 (most aggressive price first → fills quickly to close long)
        #   Entry asks  : start at VAH and step DOWN toward POC
        #                 (highest entry first → conservative short accumulation)
        # Entry asks are suppressed when position has reached the short limit or
        # when the computed price would be at/below current price (instant fill).
        poc_to_vah = max(self._vah - self._poc, 1e-8)
        ask_step = poc_to_vah / max(self._web_depth, 1)

        # How many slots are reserved for closing an existing long position?
        closing_ask_count = 0
        if position > 0 and order_size > 0:
            closing_ask_count = min(
                self._web_depth,
                math.ceil(abs(position) / order_size)
            )

        new_ask_orders: list[Order] = []
        for i in range(self._web_depth):
            if i < closing_ask_count:
                # Closing ask: from POC upward toward VAH
                ask_price = self._poc + i * ask_step
            else:
                # Entry ask: from VAH downward toward POC.
                # Guard: skip if already at or beyond short limit.
                if position <= -max_position_coin:
                    continue
                # Guard: skip if price is at/below current price (would fill
                # immediately as a taker, defeating limit-order intent).
                ask_price = self._vah - (i - closing_ask_count) * ask_step
                if ask_price <= current_price:
                    continue

            ask_price = self.client.fit_price(ask_price)
            ask_size = self.client.fit_size(order_size)

            if ask_size < self.min_size_treshold:
                continue

            new_ask_orders.append(Order(
                client_id=self.get_client_id(),
                order_side=OrderType.ASK,
                price=ask_price,
                size=ask_size,
                timestamp=current_time,
                order_subtype="limit",
                is_algo_order=False,
                index=i,
            ))

        # --- 8. Logging helpers ----------------------------------------
        self.first_bid_price = new_bid_orders[0].price if new_bid_orders else 0.0
        self.first_ask_price = new_ask_orders[0].price if new_ask_orders else 0.0

        self.trade_params = {
            'bid_spread': bid_step / current_price if current_price > 0 else 0.0,
            'ask_spread': ask_step / current_price if current_price > 0 else 0.0,
            'profit_spread': (
                (self._vah - self._val) / current_price
                if current_price > 0 else 0.0
            ),
            'base_size': order_size,
            'trend_strength': (
                (current_price - self._poc) / self._poc
                if self._poc > 0 else 0.0
            ),
            'max_position': max_position_coin,
            'params_changed': True,
        }

        # --- 9. Debug logging ---------------------------------------------
        if self._debug:
            price_vs_poc_pct = (current_price - self._poc) / self._poc * 100 if self._poc > 0 else 0
            va_width_pct = (self._vah - self._val) / self._poc * 100 if self._poc > 0 else 0
            self.print(f"[POC] price={current_price:.2f} poc={self._poc:.2f} "
                       f"vah={self._vah:.2f} val={self._val:.2f} "
                       f"price_vs_poc={price_vs_poc_pct:.4f}% va_width={va_width_pct:.4f}%")
            self.print(f"[POC] position={position:.6f} paused={self._trading_paused}")
            if new_bid_orders:
                prices_str = ', '.join(f"{o.price:.2f}" for o in new_bid_orders)
                self.print(f"[POC] BID orders ({len(new_bid_orders)}): [{prices_str}]")
            if new_ask_orders:
                prices_str = ', '.join(f"{o.price:.2f}" for o in new_ask_orders)
                self.print(f"[POC] ASK orders ({len(new_ask_orders)}): [{prices_str}]")
            if not new_bid_orders and not new_ask_orders:
                self.print(f"[POC] NO ORDERS generated this candle")

        # --- 10. Return -----------------------------------------------
        return new_bid_orders, new_ask_orders, False
