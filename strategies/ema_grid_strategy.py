from core.enums import OrderType, Order
from strategies.base_strategy import BaseStrategy


class EmaGridStrategy(BaseStrategy):
    """EMA Grid + Trailing strategy.

    Bias direction (LONG/SHORT) is determined by an EMA fast/slow crossover.
    Grid limit orders enter on pullbacks toward the EMA center. A trailing stop
    lets profit run once price has crossed back past the EMA.
    """

    def __init__(self,
                 prediction_module,
                 settings: dict,
                 maker_fee: float,
                 taker_fee: float,
                 min_size: float,
                 last_id: int,
                 client):
        super().__init__(prediction_module, settings, maker_fee, taker_fee,
                         min_size, last_id, client)

        # Strategy-specific config (all with safe defaults)
        self._fast_period = int(settings.get('EMA_FAST_PERIOD', 7))
        self._slow_period = int(settings.get('EMA_SLOW_PERIOD', 15))
        self._grid_step = float(settings.get('EMA_GRID_STEP', 0.003))
        self._grid_max_depth = int(settings.get('EMA_GRID_MAX_DEPTH', 3))
        self._trail_steps = int(settings.get('EMA_TRAIL_STEPS', 1))
        self._ema_timeframe = str(settings.get('EMA_TIMEFRAME', 'SHORT')).upper()

        # Override min_size_threshold using the base class attribute name
        # (BaseStrategy already sets self.min_size_treshold in __init__, but
        # the spec asks us to allow a different multiplier key — reuse base value)
        self.min_size_threshold = self.min_size_treshold
        self._debug = settings.get('STRATEGY_DEBUG', '0') == '1'

        # Internal EMA state
        self._bias: str | None = None
        self._ema_fast: float = 0.0
        self._ema_slow: float = 0.0
        self._prev_ema_fast: float = 0.0
        self._prev_ema_slow: float = 0.0
        self._ema_call_count: int = 0

        # Trailing state
        self._trailing_armed: bool = False
        self._trailing_extreme: float = 0.0
        self._trailing_stop: float = 0.0

        # Grid state
        self._grid_levels_filled: list = []

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _update_emas(self, current_price: float) -> bool:
        """Update EMA values incrementally from current price. Returns False until warmed up."""
        alpha_fast = 2.0 / (self._fast_period + 1)
        alpha_slow = 2.0 / (self._slow_period + 1)

        if self._ema_call_count == 0:
            # Cold start: seed both EMAs with current price
            self._ema_fast = current_price
            self._ema_slow = current_price
        else:
            self._ema_fast = current_price * alpha_fast + self._ema_fast * (1.0 - alpha_fast)
            self._ema_slow = current_price * alpha_slow + self._ema_slow * (1.0 - alpha_slow)

        self._ema_call_count += 1
        # Require at least slow_period calls before trusting the EMA
        return self._ema_call_count >= self._slow_period

    def _reset_trailing(self):
        self._trailing_armed = False
        self._trailing_extreme = 0.0
        self._trailing_stop = 0.0

    def _reset_grid(self):
        self._grid_levels_filled = []

    # ------------------------------------------------------------------
    # Main interface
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
                         trend_regime) -> tuple[list[Order], list[Order], bool]:
        """Generate grid entry and trailing exit orders for the current candle."""

        bid_orders = []
        ask_orders = []

        # ------------------------------------------------------------------
        # Guard: bad balance
        # ------------------------------------------------------------------
        if balance <= 0 and self.base_balance <= 0:
            if self._debug:
                self.print(f"[EMA_GRID] EARLY EXIT: bad balance={balance} base_balance={self.base_balance}")
            return bid_orders, ask_orders, False

        # ------------------------------------------------------------------
        # Step 1: Compute EMA values
        # ------------------------------------------------------------------
        ema_ok = self._update_emas(current_price)
        if not ema_ok:
            if self._debug:
                self.print(f"[EMA_GRID] warming up: call {self._ema_call_count}/{self._slow_period}, "
                           f"price={current_price:.2f} ema_fast={self._ema_fast:.2f} ema_slow={self._ema_slow:.2f}")
            return bid_orders, ask_orders, False

        # ------------------------------------------------------------------
        # Step 2: Determine new bias
        # ------------------------------------------------------------------
        new_bias = "LONG" if self._ema_fast > self._ema_slow else "SHORT"

        # ------------------------------------------------------------------
        # Step 3: Detect bias flip
        # ------------------------------------------------------------------
        if self._bias is not None and new_bias != self._bias:
            close_orders: list[Order] = []

            if abs(position) > self.min_size_threshold:
                if position > 0:
                    # Long position — sell to close
                    close_price = self.client.fit_price(current_price * (1.0 - self.slippage))
                    close_order = Order(
                        client_id=self.get_client_id(),
                        order_side=OrderType.ASK,
                        price=close_price,
                        size=self.client.fit_size(abs(position)),
                        timestamp=current_time,
                        order_subtype="limit",
                        is_algo_order=False,
                        index=0,
                    )
                    close_orders.append(close_order)
                    ask_orders.append(close_order)
                else:
                    # Short position — buy to close
                    close_price = self.client.fit_price(current_price * (1.0 + self.slippage))
                    close_order = Order(
                        client_id=self.get_client_id(),
                        order_side=OrderType.BID,
                        price=close_price,
                        size=self.client.fit_size(abs(position)),
                        timestamp=current_time,
                        order_subtype="limit",
                        is_algo_order=False,
                        index=0,
                    )
                    close_orders.append(close_order)
                    bid_orders.append(close_order)

            # Reset state on flip
            self._reset_trailing()
            self._reset_grid()
            self._bias = new_bias

            if self._debug:
                self.print(f"[EMA_GRID] *** BIAS FLIP to {new_bias} *** position={position:.6f} "
                           f"ema_fast={self._ema_fast:.2f} ema_slow={self._ema_slow:.2f}")

            # Log params on flip
            self.trade_params = {
                'bid_spread': 0.0,
                'ask_spread': 0.0,
                'profit_spread': 0.0,
                'base_size': 0.0,
                'trend_strength': self._ema_fast - self._ema_slow,
                'max_position': 0.0,
                'params_changed': True,
            }
            return bid_orders, ask_orders, False

        # ------------------------------------------------------------------
        # Step 4: Set bias (first call or same bias)
        # ------------------------------------------------------------------
        self._bias = new_bias

        # ------------------------------------------------------------------
        # Step 5: Compute grid parameters
        # ------------------------------------------------------------------
        ema_center = self._ema_slow
        grid_step_price = ema_center * self._grid_step

        if grid_step_price <= 0:
            return bid_orders, ask_orders, False

        steps_from_ema = (current_price - ema_center) / grid_step_price

        effective_balance = self.base_balance if self.base_balance > 0 else balance
        max_position_value = effective_balance * self.max_leverage
        if max_position_value <= 0:
            return bid_orders, ask_orders, False

        max_position_coin = max_position_value / current_price
        order_size = max_position_coin / self._grid_max_depth

        # ------------------------------------------------------------------
        # Step 6: Generate grid entry orders
        # ------------------------------------------------------------------
        if self._bias == "LONG":
            # Place BID orders below EMA center (buy on pullbacks)
            for level in range(1, self._grid_max_depth + 1):
                grid_price = ema_center - level * grid_step_price
                # Only place if the position hasn't yet reached this level
                if position < level * order_size:
                    fitted_price = self.client.fit_price(grid_price)
                    fitted_size = self.client.fit_size(order_size)
                    if fitted_size >= self.min_size and fitted_price > 0:
                        order = Order(
                            client_id=self.get_client_id(),
                            order_side=OrderType.BID,
                            price=fitted_price,
                            size=fitted_size,
                            timestamp=current_time,
                            order_subtype="limit",
                            is_algo_order=False,
                            index=level,
                        )
                        bid_orders.append(order)

        else:  # SHORT bias
            # Place ASK orders above EMA center (sell on pullbacks)
            for level in range(1, self._grid_max_depth + 1):
                grid_price = ema_center + level * grid_step_price
                # Only place if the short position hasn't yet reached this level
                if position > -(level * order_size):
                    fitted_price = self.client.fit_price(grid_price)
                    fitted_size = self.client.fit_size(order_size)
                    if fitted_size >= self.min_size and fitted_price > 0:
                        order = Order(
                            client_id=self.get_client_id(),
                            order_side=OrderType.ASK,
                            price=fitted_price,
                            size=fitted_size,
                            timestamp=current_time,
                            order_subtype="limit",
                            is_algo_order=False,
                            index=level,
                        )
                        ask_orders.append(order)

        # ------------------------------------------------------------------
        # Step 7: Trailing exit logic
        # ------------------------------------------------------------------
        if abs(position) > self.min_size_threshold:
            if self._bias == "LONG" and position > 0:
                # Arm when price is at or above the EMA center
                if steps_from_ema >= 0:
                    self._trailing_armed = True

                if self._trailing_armed:
                    self._trailing_extreme = max(self._trailing_extreme, steps_from_ema)
                    trail_stop_level = self._trailing_extreme - self._trail_steps
                    self._trailing_stop = ema_center + trail_stop_level * grid_step_price

                    if current_price <= self._trailing_stop:
                        # Close the entire long position
                        close_price = self.client.fit_price(
                            current_price * (1.0 - self.slippage)
                        )
                        close_order = Order(
                            client_id=self.get_client_id(),
                            order_side=OrderType.ASK,
                            price=close_price,
                            size=self.client.fit_size(abs(position)),
                            timestamp=current_time,
                            order_subtype="limit",
                            is_algo_order=False,
                            index=0,
                        )
                        # Replace any pending ask grid orders with the close order
                        ask_orders = [close_order]
                        self._reset_trailing()
                        self._reset_grid()

            elif self._bias == "SHORT" and position < 0:
                # For short: arm when price is at or below the EMA center
                if steps_from_ema <= 0:
                    self._trailing_armed = True

                if self._trailing_armed:
                    # Extreme tracks the most negative steps (furthest below EMA)
                    self._trailing_extreme = min(self._trailing_extreme, steps_from_ema) \
                        if self._trailing_extreme != 0.0 \
                        else steps_from_ema
                    trail_stop_level = self._trailing_extreme + self._trail_steps
                    self._trailing_stop = ema_center + trail_stop_level * grid_step_price

                    if current_price >= self._trailing_stop:
                        # Close the entire short position
                        close_price = self.client.fit_price(
                            current_price * (1.0 + self.slippage)
                        )
                        close_order = Order(
                            client_id=self.get_client_id(),
                            order_side=OrderType.BID,
                            price=close_price,
                            size=self.client.fit_size(abs(position)),
                            timestamp=current_time,
                            order_subtype="limit",
                            is_algo_order=False,
                            index=0,
                        )
                        bid_orders = [close_order]
                        self._reset_trailing()
                        self._reset_grid()

        # ------------------------------------------------------------------
        # Debug logging
        # ------------------------------------------------------------------
        if self._debug:
            ema_gap_pct = (self._ema_fast - self._ema_slow) / self._ema_slow * 100 if self._ema_slow > 0 else 0
            price_vs_ema_pct = (current_price - ema_center) / ema_center * 100 if ema_center > 0 else 0
            self.print(f"[EMA_GRID] bias={self._bias} price={current_price:.2f} "
                       f"ema_fast={self._ema_fast:.2f} ema_slow={self._ema_slow:.2f} "
                       f"gap={ema_gap_pct:.4f}% price_vs_ema={price_vs_ema_pct:.4f}%")
            self.print(f"[EMA_GRID] grid_step={grid_step_price:.2f} position={position:.6f} "
                       f"order_size={order_size:.6f} max_pos={max_position_coin:.6f}")
            if bid_orders:
                prices_str = ', '.join(f"{o.price:.2f}" for o in bid_orders)
                self.print(f"[EMA_GRID] BID orders ({len(bid_orders)}): [{prices_str}]")
            if ask_orders:
                prices_str = ', '.join(f"{o.price:.2f}" for o in ask_orders)
                self.print(f"[EMA_GRID] ASK orders ({len(ask_orders)}): [{prices_str}]")
            if not bid_orders and not ask_orders:
                self.print(f"[EMA_GRID] NO ORDERS generated this candle")
            if self._trailing_armed:
                self.print(f"[EMA_GRID] trailing_armed extreme={self._trailing_extreme:.4f} stop={self._trailing_stop:.2f}")

        # ------------------------------------------------------------------
        # Step 8: Populate trade_params for logging
        # ------------------------------------------------------------------
        self.trade_params = {
            'bid_spread': grid_step_price / current_price,
            'ask_spread': grid_step_price / current_price,
            'profit_spread': 0.0,
            'base_size': order_size,
            'trend_strength': self._ema_fast - self._ema_slow,
            'max_position': max_position_coin,
            'params_changed': True,
        }

        # ------------------------------------------------------------------
        # Step 9: Set first bid/ask prices for logging
        # ------------------------------------------------------------------
        if bid_orders:
            self.first_bid_price = bid_orders[0].price
        if ask_orders:
            self.first_ask_price = ask_orders[0].price

        # ------------------------------------------------------------------
        # Step 10: Return
        # ------------------------------------------------------------------
        return bid_orders, ask_orders, False
