from prediction_module import PredictionModule, MarketRegime, PredictionResult
import inspect
import datetime
from typing import Dict
import pandas as pd
from dataclasses import dataclass
from typing import Optional
from core.enums import OrderType, Order

class OrderWebCounter:
    
    def __init__(self, 
                 prediction_module: PredictionModule, 
                 settings: dict, 
                 maker_fee: float,
                 taker_fee: float,
                 min_size: float,
                 last_id: int,
                 client):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.prediction_module = prediction_module
            # Base parameters
        self.base_maker_fee = 0.0002
        self.base_taker_fee = 0.0005
        self.client = client
        self.exchange_fee_maker = maker_fee
        self.exchange_fee_taker = taker_fee
        self.max_leverage = float(settings['LEVERAGE'])
        self.open_web_depth = int(settings['OPEN_ORDER_WEB'])
        self.max_web_depth = int(settings['MAX_ORDER_WEB'])
        self.mm_web_depth = int(settings['MM_WEB_DEPTH'])
        self.mode = 'mm_mode'
            # Market state tracking
        self.current_atr = 0.0
        self.bb_upper = 0.0
        self.bb_lower = 0.0
        self.bb_middle = 0.0
        self.bb_position = 0.0
        self.trade_params = {}
            # Indicator-driven mode configuration
        self.max_exposure_pct = float(settings['MAX_EXPOSURE_PCT'])
        self.inventory_skew_strength = float(settings['INVENTORY_SKEW_STRENGTH'])
        self.trend_spread_influence = float(settings['TREND_SPREAD_INFLUENCE'])
        self.bb_spread_influence = float(settings['BB_SPREAD_INFLUENCE'])
        self.atr_multiplier = float(settings['ATR_MULTIPLIER'])
        self.profit_multiplier = float(settings['PROFIT_MULTIPLIER'])
        self.base_multiplier = float(settings['BASE_MULTIPLIER'])
        self.trend_treshold = float(settings['TREND_TRESHOLD'])
        self.stop_loss_treshold = float(settings['STOPLOSS_TRESHOLD'])
        self.stop_loss_start = float(settings['STOPLOSS_START'])
        self.volatility_boost = float(settings['VOLATILITY_BOOST'])
        self.volatility_threshold = float(settings['VOLATILITY_THRESHOLD'])
        self.volatility_prevention_threshold = float(settings['VOLATILITY_PREVENTION_THRESHOLD'])
        self.trend_prevention_threshold = float(settings['TREND_PREVENTION_THRESHOLD'])
        self.web_close_mode = True if settings['WEB_CLOSE_MODE'] == '1' else False
        self.volatile_gradient_factor = float(settings['VOLATILE_GRADIENT_FACTOR'])
        self.mm_gradient_factor = float(settings['MM_GRADIENT_FACTOR'])
        self.base_balance = float(settings['BASE_BALANCE'])
            # Order management
        self.next_order_id = last_id + 1
        self.min_size = min_size
        self.params_treshold = float(settings['PARAMS_TRESHOLD'])
        self.take_profit = float(settings['TAKE_PROFIT'])
        self.stop_loss = float(settings['STOP_LOSS'])
        self.slippage = float(settings['SLIPPAGE'])
        self.close_start_treshold = float(settings['CLOSE_START_TRESHOLD'])

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2025-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    def _get_current_params(self) -> Dict[str, float]:
        """Get current trading parameters"""
        return self.trade_params

    def calculate_trading_parameters(self, 
            current_price: float, 
            # regime: MarketRegime, 
            volatility_score: float, 
            trend_strength: float,
            position: float,
            balance: float) -> Dict[str, float]:
        """Calculate dynamic trading parameters.
        If self.use_regime is True, use regime-based multipliers.
        Otherwise, derive spreads and sizes directly from indicators with risk management.
        """

        atr_relative = self.current_atr / current_price if self.current_atr > 0 else 0.001

        # Indicator-driven mode (no regimes)
        base_spread = max(self.base_maker_fee * self.base_multiplier, atr_relative * self.atr_multiplier)
        vol_boost = self.volatility_boost * min(4, volatility_score)
        base_spread *= vol_boost
        bid_spread = base_spread
        ask_spread = base_spread

        # Trend influence: widen side against the trend, tighten with trend
        # trend_strength in [-1, 1]
        if trend_strength >= 0:
            # Uptrend: bids tighter, asks wider
            bid_spread *= 1.0 - min(0.4, trend_strength * self.trend_spread_influence)
            ask_spread *= 1.0 + min(0.8, trend_strength * self.trend_spread_influence)
        else:
            # Downtrend: asks tighter, bids wider
            down = abs(trend_strength)
            ask_spread *= 1.0 - min(0.4, down * self.trend_spread_influence)
            bid_spread *= 1.0 + min(0.8, down * self.trend_spread_influence)

        # Bollinger position influence: near upper band widen asks, near lower widen bids
        bb_bias = (self.bb_position - 0.5) * 2.0  # [-1,1]
        if bb_bias >= 0:
            ask_spread *= 1.0 + min(0.6, bb_bias * self.bb_spread_influence)
        else:
            bid_spread *= 1.0 + min(0.6, abs(bb_bias) * self.bb_spread_influence)

        # Ensure take-profit covers round trip fees; scale with volatility for better RR
        profit_spread = max(base_spread, self.base_maker_fee * self.profit_multiplier)

        # Risk management: cap exposure
        if self.base_balance > 0:
            max_position_value = self.base_balance * self.max_leverage * self.max_exposure_pct  # TODO: Test this
        else:
            max_position_value = balance * self.max_leverage * self.max_exposure_pct 
        max_position_value = balance * self.max_leverage * self.max_exposure_pct 
        # max_position_value = self.base_balance * self.max_leverage * self.max_exposure_pct  # TODO: Test this
        max_position_coin = max_position_value / current_price
        current_exposure_value = position * current_price
        remaining_exposure_value = max(0, max_position_value - abs(current_exposure_value))
        rem_exposure_coin = remaining_exposure_value / current_price
        base_order_size = 2 * max_position_coin / self.max_web_depth
        if current_exposure_value > 0:
            base_bid_size = rem_exposure_coin / self.mm_web_depth
            base_ask_size = (position + max_position_coin) / self.mm_web_depth
            limit_bid_size = min(base_order_size, rem_exposure_coin)
            limit_ask_size = base_order_size
        else:
            base_bid_size = (abs(position) + max_position_coin) / self.mm_web_depth
            base_ask_size = remaining_exposure_value / current_price / self.mm_web_depth
            limit_ask_size = min(base_order_size, rem_exposure_coin)
            limit_bid_size = base_order_size
        # Apply drawdown-based adaptation
        # bid_spread *= risk_widen
        # ask_spread *= risk_widen
        # profit_spread *= risk_widen
        # base_bid_size /= risk_widen
        # base_ask_size /= risk_widen

        # Inventory skew (reduce size on the side that increases exposure)
        exposure_ratio = current_exposure_value / max_position_value  # [-1..1]
        long_bias = max(0.0, exposure_ratio)
        short_bias = max(0.0, -exposure_ratio)
        size_bias = self.inventory_skew_strength
        bid_size_mult = max(0.1, 1.0 - long_bias * size_bias + short_bias * size_bias)
        ask_size_mult = max(0.1, 1.0 - short_bias * size_bias + long_bias * size_bias)

        # If already at exposure limit on a side, stop adding orders that increase exposure
        # disable_bids = long_bias >= 0.98
        # disable_asks = short_bias >= 0.98

        web_depth = self.calculate_dynamic_web_depth(volatility_score, trend_strength)
        bid_size = max(self.min_size, base_bid_size * bid_size_mult)
        ask_size = max(self.min_size, base_ask_size * ask_size_mult)
        
        # # Debug exposure limits
        # if disable_bids:
        #     self.print(f"BIDS DISABLED: long_bias={long_bias:.3f}, position={position:.3f}, exposure_ratio={exposure_ratio:.3f}")
        # if disable_asks:
        #     self.print(f"ASKS DISABLED: short_bias={short_bias:.3f}, position={position:.3f}, exposure_ratio={exposure_ratio:.3f}")
        self.trade_params = {
            'bid_spread': bid_spread,
            'ask_spread': ask_spread,
            'profit_spread': profit_spread,
            'bid_size': bid_size,
            'ask_size': ask_size,
            'limit_bid_size': limit_bid_size,
            'limit_ask_size': limit_ask_size,
            'base_size': base_order_size,
            'web_depth': web_depth,
            'trend_strength': trend_strength,
            'max_position': max_position_coin
        }
    
    def update_market_indicators(self, df: pd.DataFrame, candle_index: int):
        """Update market indicators for dynamic parameter calculation"""
        lookback_size = self.prediction_module.lookback_size if self.prediction_module else 120
        if candle_index < lookback_size:  # Need enough data for indicators
            return
        # If DB-backed indicators are provided and flagged, skip recomputation
        if getattr(self, 'prefer_db_indicators', False):
            # Ensure derived fields are set when using cached indicators
            if self.bb_upper and self.bb_lower:
                self.bb_middle = (self.bb_upper + self.bb_lower) / 2
        else:
            # Get ATR
            self.current_atr = df['atr_long'].iloc[candle_index]
            # Get Bollinger Bands
            self.bb_upper = df['bb_upper_long'].iloc[candle_index]
            self.bb_lower = df['bb_lower_long'].iloc[candle_index]
            self.bb_middle = (self.bb_upper + self.bb_lower) / 2
        
        # Get current price
        current_price = df['close'].iloc[candle_index]
        
        # Calculate BB position (0 = at lower band, 1 = at upper band)
        if (self.bb_upper - self.bb_lower) > 0:
            self.bb_position = (current_price - self.bb_lower) / (self.bb_upper - self.bb_lower)
        else:
            self.print(f"WTF: BB upper: {self.bb_upper}, BB lower: {self.bb_lower}")
        # self.print(f"BB position: {self.bb_position}")

    def calculate_dynamic_web_depth(self, volatility_score: float, trend_strength: float) -> int:
        """Calculate dynamic web depth based on market conditions"""
        
        # Base depth
        base_depth = self.mm_web_depth
        
        # Increase depth for high volatility (more orders to capture moves)
        volatility_multiplier = 1.0 + min(1.0, volatility_score) * 0.5  # 1.0 to 1.5x
        
        # Increase depth for strong trends (longer moves expected)
        trend_multiplier = 1.0 + min(1.0, abs(trend_strength)) * 0.3  # 1.0 to 1.3x
        
        # Calculate final depth
        dynamic_depth = int(base_depth * volatility_multiplier * trend_multiplier)
        
        # Clamp to min/max
        return max(self.mm_web_depth, dynamic_depth)
    
    def compare_params(self, last_params: Dict[str, float], new_params: Dict[str, float]) -> bool:
        """Compare trading parameters"""
        if last_params is None:
            return True
        params_change = self._calculate_param_change(last_params, new_params)
        if params_change > self.params_treshold:
            return True
        return False
    
    def _calculate_param_change(self, last_params: Dict[str, float], new_params: Dict[str, float]) -> float:
        """Calculate total parameter change"""
        if last_params is None or new_params is None:
            return 1.0
        return sum([abs(last_params[k] - new_params[k]) / abs(last_params[k]) for k in last_params if last_params[k] != 0])

    def calculate_orderbook_depth_multiplier(self, current_price: float, orderbook_data: dict) -> float:
        """Calculate spread multiplier based on orderbook depth"""
        if not orderbook_data:
            return 1.0  # Default multiplier if no orderbook data
        
        try:
            # Calculate depth within 0.1% of mid price
            price_range = current_price * 0.001
            bid_depth = sum(size for price, size in orderbook_data.get('bids', []) 
                           if price >= current_price - price_range)
            ask_depth = sum(size for price, size in orderbook_data.get('asks', []) 
                           if price <= current_price + price_range)
            
            total_depth = bid_depth + ask_depth
            
            # Normalize depth (assuming typical depth of ~1.0 BTC)
            normalized_depth = min(2.0, max(0.1, total_depth))
            
            # Inverse relationship: deeper book = tighter spreads
            depth_multiplier = 2.0 / normalized_depth
            
            return max(0.5, min(3.0, depth_multiplier))  # Clamp between 0.5x and 3.0x
            
        except (KeyError, TypeError, ZeroDivisionError):
            return 1.0  # Default on any error

    def calculate_gradient_order_size(self, base_size, gradient_step, i, web_depth, gradient_factor) -> float:
        if gradient_factor == 2:
            order_size = 2 * base_size - ((web_depth - i-1) * gradient_step)
        elif gradient_factor == 0:
            order_size = gradient_step + ((web_depth - i-1) * gradient_step)
        else:
            order_size = base_size
        return order_size

    def create_take_profit_ord(self, type, order_size, i, total_size, take_profit_price, spread_abs, current_time):
        if order_size >= self.min_size:
            size = self.client.fit_size(order_size)
            if size >= total_size or i+1 == self.max_web_depth:
                size = total_size
            if type == OrderType.ASK:
                order_price = take_profit_price - (self.max_web_depth - i) * spread_abs
            else:
                order_price = take_profit_price + (self.max_web_depth - i) * spread_abs
            order = Order(
                client_id=self.next_order_id,
                order_type=type,
                price=order_price,
                size=size,
                timestamp=current_time,
                # OKX algo order fields
                order_subtype="take_profit",  # OKX algo trigger order
                is_algo_order=False
            )
            self.next_order_id += 1
            return order, total_size - size
        return None, total_size

    def create_open_order(self, type, order_size, i, total_size, open_price, spread_abs, current_time):
        if order_size >= self.min_size:
            size = self.client.fit_size(order_size)
            if size >= total_size or i+1 == self.open_web_depth:
                size = total_size
            if type == OrderType.ASK:
                order_price = open_price + (self.open_web_depth - i) * spread_abs
                trigger_price = order_price * (1 - self.slippage)
            else:
                order_price = open_price - (self.open_web_depth - i) * spread_abs
                trigger_price = order_price * (1 + self.slippage)
            order = Order(
                client_id=self.next_order_id,
                order_type=type,
                price=order_price,
                trigger_price=trigger_price,
                size=size,
                timestamp=current_time,
                # OKX algo order fields
                order_subtype="trigger_open",
                is_algo_order=True
            )
            self.next_order_id += 1
            return order, total_size - size
        return None, total_size

    def create_trend_prevention_web(self, current_price: float, current_time: pd.Timestamp, 
                                 prediction: PredictionResult, position: float = 0.0):
        params = self.trade_params
        asks = []
        bids = []
        close_base_size = params['max_position'] / self.max_web_depth
        close_gradient_step = 2 * close_base_size / self.max_web_depth
        open_base_size = params['max_position'] / self.open_web_depth
        open_gradient_step = 2 * open_base_size / self.open_web_depth
        if prediction.trend_strength >= self.trend_treshold:  # Strong uptrend
            if position > 10 * self.min_size:
                return [], []
            # Create bid orders above resistance to ride the trend
            resistance_price = prediction.resistance
            # Close any existing short position first
            distance = resistance_price - current_price
            start_price = current_price + distance * self.stop_loss_start
            finish_price = current_price + distance * self.stop_loss_treshold
            if position <= 10 * self.min_size:
                if position < 0:
                    close_order = Order(
                        client_id=self.next_order_id,
                        order_type=OrderType.BID,
                        price=current_price,  # Market buy to close short
                        size=abs(position) + self.min_size,
                        timestamp=current_time,
                        trigger_price=current_price,
                        order_subtype="trigger",
                        is_algo_order=True
                    )
                    bids.append(close_order)
                    self.next_order_id += 1
                spread_open = (finish_price - start_price) / self.open_web_depth
                total_size = params['max_position']
                for i in range(self.open_web_depth):
                    order_size = self.calculate_gradient_order_size(open_base_size, open_gradient_step, i, self.open_web_depth, self.volatile_gradient_factor)
                    # self.print(f"Open order size/total size: {order_size}/{total_size}")
                    order, total_size = self.create_open_order(OrderType.BID, 
                                                               order_size, 
                                                               i, 
                                                               total_size, 
                                                               start_price, 
                                                               spread_open, 
                                                               current_time)
                    if order:
                        # self.print(f"Bid open order: {order.price}, {order.size}")
                        bids.append(order)
                web_top_px = start_price * (1 + self.take_profit)
                spread_abs = (web_top_px - start_price) / self.max_web_depth * self.close_start_treshold
                # self.print(f"Spread absolute: {spread_abs}")
                # self.print(f"Take profit price: {web_top_px}")
                # self.print(f"Slipped price: {slipped_price}")
                # self.print(f"Web depth: {web_depth}")
                # self.print(f"Diff: {web_top_px - slipped_price}")
                # self.print(f"Gradient size: {gradient_step}")
                total_size = params['max_position']
                for i in range(self.max_web_depth):
                    order_size = self.calculate_gradient_order_size(close_base_size, close_gradient_step, i, self.max_web_depth, self.volatile_gradient_factor)
                    # self.print(f"Take profit order size/total size: {order_size}/{total_size}")
                    order, total_size = self.create_take_profit_ord(OrderType.ASK, 
                                                                    order_size, 
                                                                    i, 
                                                                    total_size, 
                                                                    web_top_px, 
                                                                    spread_abs, 
                                                                    current_time)
                    if order:
                        # self.print(f"Ask take profit order: {order.price}, {order.size}")

                        asks.append(order)
                return bids, asks
        elif prediction.trend_strength <= -self.trend_treshold:  # Strong downtrend
            if position < -10 * self.min_size:
                return [], []
            # Create ask orders below support to ride the trend down
            # self.print(f"Strong downtrend detected. Creating ask web below support: {finish_price}")
            
            # Close any existing long position first
            distance = current_price - prediction.support
            start_price = current_price - distance * self.stop_loss_start
            finish_price = current_price - distance * self.stop_loss_treshold
            if position >= 10 * self.min_size:
                if position > 0:
                    close_order = Order(
                        client_id=self.next_order_id,
                        order_type=OrderType.ASK,
                        price=current_price,  # Market sell to close long
                        size=abs(position) + self.min_size,
                        timestamp=current_time,
                        trigger_price=current_price,
                        order_subtype="trigger",
                        is_algo_order=True
                    )
                    asks.append(close_order)
                    self.next_order_id += 1
                spread_open = (start_price - finish_price) / self.open_web_depth
                total_size = params['max_position']
                for i in range(self.open_web_depth):
                    order_size = self.calculate_gradient_order_size(open_base_size, open_gradient_step, i, self.open_web_depth, self.volatile_gradient_factor)
                    # self.print(f"Open order size/total size: {order_size}/{total_size}")
                    order, total_size = self.create_open_order(OrderType.ASK, 
                                                               order_size, 
                                                               i, 
                                                               total_size, 
                                                               start_price, 
                                                               spread_open, 
                                                               current_time)
                    if order:
                        # self.print(f"Ask open order: {order.price}, {order.size}")
                        asks.append(order)
                total_size = params['max_position']
                web_top_px = start_price * (1 - self.take_profit)
                spread_abs = (start_price - web_top_px) / self.max_web_depth * self.close_start_treshold
                # self.print(f"Spread absolute: {spread_abs}")
                # self.print(f"Take profit price: {web_top_px}")
                # self.print(f"Slipped price: {slipped_price}")
                # self.print(f"Web depth: {web_depth}")
                # self.print(f"Diff: {slipped_price - web_top_px}")
                # self.print(f"Gradient size: {gradient_step}")
                total_size = params['max_position']
                for i in range(self.max_web_depth):
                    order_size = self.calculate_gradient_order_size(close_base_size, close_gradient_step, i, self.max_web_depth, self.volatile_gradient_factor)
                    # self.print(f"Take profit order size/total size: {order_size}/{total_size}")
                    order, total_size = self.create_take_profit_ord(OrderType.BID, 
                                                                    order_size, 
                                                                    i, 
                                                                    total_size, 
                                                                    web_top_px, 
                                                                    spread_abs, 
                                                                    current_time)
                    if order:
                        # self.print(f"Bid take profit order: {order.price}, {order.size}")
                        bids.append(order)
                return bids, asks
        return [], []

    # def create_trend_following_web(self, current_price: float, current_time: pd.Timestamp, 
    #                              prediction: PredictionResult, position: float = 0.0):
    #     """Create one-sided order web for strong trends"""
    #     params = self.trade_params
    #     asks = []
    #     bids = []
    #     resistance = prediction.resistance
    #     support = prediction.support
    #     if prediction.trend_strength >= self.trend_treshold:
    #         # Create bid orders above resistance to ride the trend
    #         resistance_price = resistance if resistance else current_price * 1.001
    #         # self.print(f"Strong uptrend detected. Creating bid web above resistance: {base_price}")
            
    #         # Close any existing short position first
    #         distance = resistance_price - current_price
    #         base_price = current_price + distance * self.stop_loss_treshold
    #         if position < 0:
    #             close_order = Order(
    #                 client_id=self.next_order_id,
    #                 order_type=OrderType.BID,
    #                 price=base_price * (1 + self.slippage),  # Market buy to close short
    #                 size=abs(position),
    #                 timestamp=current_time,
    #                 trigger_price=base_price,
    #                 order_subtype="trigger",
    #                 is_algo_order=True
    #             )
    #             bids.append(close_order)
    #             self.next_order_id += 1
    #         # elif position > 0:
    #         #     take_profit_price = current_price * (1 - params['bid_spread'])
    #         #     take_profit_order = Order(
    #         #         client_id=self.next_order_id,
    #         #         order_type=OrderType.ASK,
    #         #         price=take_profit_price * 0.9995,
    #         #         size=position,
    #         #         timestamp=current_time,
    #         #         trigger_price=take_profit_price,
    #         #         order_subtype="take_profit",
    #         #         is_algo_order=True
    #         #     )
    #         #     asks.append(take_profit_order)
    #         #     self.next_order_id += 1
            
    #         # Create trend-following conditional bid orders (buy stops above resistance)
    #         for i in range(params['web_depth']):
    #             trigger_price = base_price * (1 + i * params['bid_spread'])
    #             order_price = trigger_price * (1 + self.slippage)  # Small premium to ensure execution
                
    #             bid_order = Order(
    #                 client_id=self.next_order_id,
    #                 order_type=OrderType.BID,
    #                 price=order_price,
    #                 size=params['bid_size'],
    #                 timestamp=current_time,
    #                 # OKX algo order fields
    #                 trigger_price=trigger_price,
    #                 order_subtype="trigger",  # OKX algo trigger order
    #                 is_algo_order=True
    #             )
    #             bids.append(bid_order)
    #             self.next_order_id += 1
            
    #         return bids, asks  # Only bids, no asks
            
    #     elif prediction.trend_strength < -self.trend_treshold:  # Strong downtrend
    #     # Create ask orders below support to ride the trend down
    #         support_price = support if support else current_price * 0.999
    #         # self.print(f"Strong downtrend detected. Creating ask web below support: {base_price}")
            
    #         # Close any existing long position first
    #         distance = current_price - support_price
    #         base_price = current_price - distance * self.stop_loss_treshold
    #         if position > 0:
    #             close_order = Order(
    #                 client_id=self.next_order_id,
    #                 order_type=OrderType.ASK,
    #                 price=base_price * (1 - self.slippage),  # Market sell to close long
    #                 size=position,
    #                 timestamp=current_time,
    #                 trigger_price=base_price,
    #                 order_subtype="trigger",
    #                 is_algo_order=True
    #             )
    #             asks.append(close_order)
    #             self.next_order_id += 1
    #         # elif position < 0:
    #         #     take_profit_price = current_price * (1 + params['ask_spread'])
    #         #     take_profit_order = Order(
    #         #         client_id=self.next_order_id,
    #         #         order_type=OrderType.BID,
    #         #         price=take_profit_price * 1.0005,
    #         #         size=abs(position),
    #         #         timestamp=current_time,
    #         #         trigger_price=take_profit_price,
    #         #         order_subtype="take_profit",
    #         #         is_algo_order=True
    #         #     )
    #         #     bids.append(take_profit_order)
    #         #     self.next_order_id += 1
    #         # Create trend-following conditional ask orders (sell stops below support)
    #         for i in range(params['web_depth']):
    #             trigger_price = base_price * (1 - i * params['ask_spread'])
    #             order_price = trigger_price * (1 - self.slippage)  # Small discount to ensure execution
                
    #             ask_order = Order(
    #                 client_id=self.next_order_id,
    #                 order_type=OrderType.ASK,
    #                 price=order_price,
    #                 size=params['ask_size'],
    #                 timestamp=current_time,
    #                 # OKX algo order fields
    #                 trigger_price=trigger_price,
    #                 order_subtype="trigger",  # OKX algo trigger order
    #                 is_algo_order=True
    #             )
    #             asks.append(ask_order)
    #             self.next_order_id += 1
            
    #         return bids, asks  # Only asks, no bids
            
    #         # Should not reach here, but fallback to empty
    #     return [], []

    def create_order_web(self, 
                         current_price: float, 
                         current_time: pd.Timestamp, 
                         last_executed_order: Order,
                         position: float,
                         balance: float,
                         prediction: PredictionResult,
                         bid_orders: list[Order],
                         ask_orders: list[Order]):
        """Create a new order web around the current price"""
        last_params = self.trade_params.copy() if self.trade_params else None
        self.calculate_trading_parameters(current_price,
                                        # prediction.regime,
                                        prediction.volatility_score,
                                        prediction.trend_strength,
                                        position,
                                        balance)
        
        # TEMPORARILY DISABLED: Check if parameters have changed significantly
        # Since we're recreating orders every candle, let's not block creation
        params_changed = self.compare_params(last_params, self.trade_params)
        if not params_changed and last_params is not None:
            # self.print(f"Parameters unchanged, skipping order creation. Change: {self._calculate_param_change(last_params, self.trade_params):.4f}")
            return [], []
        
        # Strong trend following strategy
        if abs(prediction.trend_strength) >= self.trend_treshold:
            if prediction.volatility_score >= self.volatility_threshold:
            # if last_params and abs(last_params['trend_strength']) >= self.trend_treshold:
            #     return [], []
                # if self.web_close_mode:
                return self.create_trend_prevention_web(current_price, current_time, prediction, position)
                # else:
                    # return self.create_trend_following_web(current_price, current_time, prediction, position)
        # return [], [] # TEMPORARILY DISABLED
        # Apply orderbook depth-based spread adjustment
        # if self.mode != 'volatile_prevention_mode':
        if abs(prediction.trend_strength) <= self.trend_prevention_threshold:
            if prediction.volatility_score <= self.volatility_prevention_threshold:
                if abs(position) > 0:
                    for o in bid_orders + ask_orders:
                        if o.order_subtype == 'limit':
                            return [], []
                            # for o in ask_orders:
                            #     if o.order_subtype == 'limit':
                            #         return [], []
                # depth_multiplier = self.calculate_orderbook_depth_multiplier(current_price, orderbook_data)
                # self.trade_params['bid_spread'] *= depth_multiplier
                # self.trade_params['ask_spread'] *= depth_multiplier
                
                # if depth_multiplier != 1.0:
                #     self.print(f"Orderbook depth multiplier: {depth_multiplier:.2f}")
                
                # self.print(f"Trade params: {self.trade_params}")
                # Clear existing orders
                bid_orders = []
                ask_orders = []
                
                params = self.trade_params
                web_depth = self.trade_params['web_depth']
                
                # Safety check: if both sides are disabled, return empty orders
                if params['bid_size'] == 0 and params['ask_size'] == 0:
                    self.print(f"Both bid and ask sizes are 0 - no orders created")
                    return [], []
                
                # Check if we have a position (indicating previous executions)
                gradient_step = 2 * params['base_size'] / params['web_depth']
                first_bid_price = current_price * (1 - params['profit_spread'] / 2)
                first_ask_price = current_price * (1 + params['profit_spread'] / 2)
                # if last_executed_order and abs(position) > self.min_size * 3:
                #     # We have a position - place orders based on last execution
                #     if last_executed_order.order_type == OrderType.BID and position > 0:
                #         # Last execution was a bid (we're long) - place profit-taking ask and market-making bid
                #         first_ask_price = last_executed_order.price * (1 + params['profit_spread'])
                #         if first_ask_price < current_price:
                #             first_ask_price = current_price * (1 + params['ask_spread'])
                #         first_bid_price = current_price * (1 - params['bid_spread'])
                #         # Cap profit-taking size to a fraction of current position to avoid flips
                #         # self.print(f"Last order bid:Profit ask at {first_ask_price:.2f}, Market bid at {first_bid_price:.2f}")
                #     elif last_executed_order.order_type == OrderType.ASK and position < 0:
                #         # Last execution was an ask (we're short) - place profit-taking bid and market-making ask
                #         first_bid_price = last_executed_order.price * (1 - params['profit_spread'])
                #         if first_bid_price > current_price:
                #             first_bid_price = current_price * (1 - params['bid_spread'])
                #         first_ask_price = current_price * (1 + params['ask_spread'])
                        # self.print(f"Last order ask: Profit bid at {first_bid_price:.2f}, Market ask at {first_ask_price:.2f}")
                    # No position - initial web placement
                    
                    # self.print(f"FLAT position: Initial bid at {first_bid_price:.2f}, ask at {first_ask_price:.2f}")
                    # Calculate base spacing using ATR for additional orders
                    # base_spacing = self.current_atr * 0.1 if self.current_atr > 0 else current_price * 0.001
                    # Create bid orders (below first_bid_price)
                # BIDS
                # for i in range(web_depth):
                #     if i == 0:
                #         # First bid at calculated price
                #         bid_price = first_bid_price
                #         last_bid_price = first_bid_price
                #     else:
                #         # Progressive spacing for additional bids
                #         bid_price = last_bid_price * (1 - params['bid_spread'])
                #         last_bid_price = bid_price

                #     # Create bid order
                #     bid_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i, params['web_depth'], self.mm_gradient_factor)
                #     bid_order = Order(
                #         client_id=self.next_order_id,
                #         order_type=OrderType.BID,
                #         price=bid_price,
                #         size=min(bid_size, 2 * params['base_size']),
                #         timestamp=current_time
                #     )
                #     bid_orders.append(bid_order)
                #     self.next_order_id += 1
                tot_size = abs(position)
                cut_web_depth = 0
                if position < 0:
                    #CLOSE SHORT POSITION
                    for i in range(web_depth):
                        if i == 0:
                            # First bid at calculated price
                            bid_price = first_bid_price
                            last_bid_price = first_bid_price
                        else:
                            # Progressive spacing for additional bids
                            bid_price = last_bid_price * (1 - params['bid_spread'])
                            last_bid_price = bid_price
                        bid_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i, params['web_depth'], self.mm_gradient_factor)
                        size = min(bid_size, tot_size, 2 * params['base_size'])
                        bid_order = Order(
                            client_id=self.next_order_id,
                            order_type=OrderType.BID,
                            price=bid_price,
                            size=size,
                            timestamp=current_time
                        )
                        bid_orders.append(bid_order)
                        self.next_order_id += 1
                        tot_size -= size
                        cut_web_depth += 1
                        if tot_size == 0:
                            break
                    # OPEN REGULAR BID WEB FOR FULL SIZE
                    for i in range(web_depth):
                        bid_price = last_bid_price * (1 - params['bid_spread'])
                        last_bid_price = bid_price
                        # Create bid order
                        bid_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i, params['web_depth'], self.mm_gradient_factor)
                        bid_order = Order(
                            client_id=self.next_order_id,
                            order_type=OrderType.BID,
                            price=bid_price,
                            size=min(bid_size, 2 * params['base_size']),
                            timestamp=current_time
                        )
                        bid_orders.append(bid_order)
                        self.next_order_id += 1
                    # OPEN REGULAR ASK WEB FOR LAST PLACES
                    for i in range(web_depth - cut_web_depth):
                        if i == 0:
                            # First ask at calculated price
                            ask_price = first_ask_price
                            last_ask_price = first_ask_price
                        else:
                            # Progressive spacing for additional asks
                            ask_price = last_ask_price * (1 + params['ask_spread'])
                            last_ask_price = ask_price
                        ask_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i + cut_web_depth, web_depth, self.mm_gradient_factor)
                        ask_order = Order(
                            client_id=self.next_order_id,
                            order_type=OrderType.ASK,
                            price=ask_price,
                            size=min(ask_size, 2 * params['base_size']),
                            timestamp=current_time
                        )
                        ask_orders.append(ask_order)
                        self.next_order_id += 1
                    return bid_orders, ask_orders
                # Create ask orders (above first_ask_price)
                elif position > 0:
                    #CLOSE LONG POSITION
                    for i in range(web_depth):
                        if i == 0:
                            # First ask at calculated price
                            ask_price = first_ask_price
                            last_ask_price = first_ask_price
                        else:
                            # Progressive spacing for additional asks
                            ask_price = last_ask_price * (1 + params['ask_spread'])
                            last_ask_price = ask_price
                        ask_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i, web_depth, self.mm_gradient_factor)
                        size = min(ask_size, tot_size, 2 * params['base_size'])
                        ask_order = Order(
                            client_id=self.next_order_id,
                            order_type=OrderType.ASK,
                            price=ask_price,
                            size=size,
                            timestamp=current_time
                        )
                        ask_orders.append(ask_order)
                        self.next_order_id += 1
                        tot_size -= size
                        cut_web_depth += 1
                        if tot_size == 0:
                            break
                    # OPEN REGULAR ASK WEB FOR FULL SIZE
                    for i in range(web_depth):
                        ask_price = last_ask_price * (1 + params['ask_spread'])
                        last_ask_price = ask_price
                        ask_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i, web_depth, self.mm_gradient_factor)
                        size = min(ask_size, 2 * params['base_size'])
                        ask_order = Order(
                            client_id=self.next_order_id,
                            order_type=OrderType.ASK,
                            price=ask_price,
                            size=size,
                            timestamp=current_time
                        )
                        ask_orders.append(ask_order)
                        self.next_order_id += 1
                    # OPEN REGULAR BID WEB FOR LAST PLACES
                    for i in range(min(web_depth - cut_web_depth, 0)):
                        if i == 0:
                            # First bid at calculated price
                            bid_price = first_bid_price
                            last_bid_price = first_bid_price
                        else:
                            # Progressive spacing for additional bids
                            bid_price = last_bid_price * (1 - params['bid_spread'])
                            last_bid_price = bid_price
                        bid_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i + cut_web_depth, web_depth, self.mm_gradient_factor)
                        size = min(bid_size, 2 * params['base_size'])
                        bid_order = Order(
                            client_id=self.next_order_id,
                            order_type=OrderType.BID,
                            price=bid_price,
                            size=size,
                            timestamp=current_time
                        )
                        bid_orders.append(bid_order)
                        self.next_order_id += 1
                else:
                    #FLAT POSITION
                    for i in range(web_depth):
                        if i == 0:
                            bid_price = first_bid_price
                            last_bid_price = first_bid_price
                        else:
                            bid_price = last_bid_price * (1 - params['bid_spread'])
                            last_bid_price = bid_price
                        bid_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i, web_depth, self.mm_gradient_factor)
                        size = min(bid_size, 2 * params['base_size'])
                        bid_order = Order(
                            client_id=self.next_order_id,
                            order_type=OrderType.BID,
                            price=bid_price,
                            size=size,
                            timestamp=current_time
                        )
                        bid_orders.append(bid_order)
                        self.next_order_id += 1
                    for i in range(web_depth):
                        if i == 0:
                            ask_price = first_ask_price
                            last_ask_price = first_ask_price
                        else:
                            ask_price = last_ask_price * (1 + params['ask_spread'])
                            last_ask_price = ask_price
                        ask_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i, web_depth, self.mm_gradient_factor)
                        size = min(ask_size, 2 * params['base_size'])
                        ask_order = Order(
                            client_id=self.next_order_id,
                            order_type=OrderType.ASK,
                            price=ask_price,
                            size=size,
                            timestamp=current_time
                        )
                        ask_orders.append(ask_order)
                        self.next_order_id += 1
                return bid_orders, ask_orders
        return [], []
    
    def expand_web_side(self, 
                        side: OrderType,
                        order_size: float,
                        order_price: float, 
                        current_time: pd.Timestamp, 
                        position: float,
                        bid_orders: list[Order],
                        ask_orders: list[Order],
                        is_algo_order: bool):
        """Add new orders to expand the web on the specified side"""
        for o in ask_orders + bid_orders:
            if o.order_subtype in ["take_profit", "trigger", 'trigger_open']:
                return bid_orders, ask_orders
        # if self.web_close_mode:
        #     return bid_orders, ask_orders
        # Get current parameters
        params = self._get_current_params()
        web_depth = int((len(ask_orders) + len(bid_orders)) / 2)
        # Calculate base spacing using ATR
        # self.print(f"Expanding web side: {side}, order price: {order_price}")
        # Add safety buffer to prevent immediate execution
        if web_depth == 0:
            return bid_orders, ask_orders
        gradient_step = 2 * params['base_size'] / web_depth
        if side == OrderType.BID:
            # # Add new low bid order
            # new_bid_price = last_bid_web_price * (1 - params['bid_spread'])
            # # self.print(f"Adding new low bid order: {new_bid_price}")
            # new_bid_size = self.calculate_gradient_order_size(params['bid_size'], gradient_bid_step, web_depth - 1, web_depth, self.mm_gradient_factor)
            # bid_orders.append(Order(
            #     client_id=self.next_order_id,
            #     order_type=OrderType.BID,
            #     price=new_bid_price,
            #     size=new_bid_size,
            #     timestamp=current_time
            # ))
            # self.next_order_id += 1
    
        # Add new top ask order
            new_ask_price = order_price * (1 + params['profit_spread'])

            # self.print(f"Adding new top ask order: {new_ask_price}")
            # Remember previous farthest ask so we don't delete the newly added profit-taking ask
            ind = abs(int(web_depth - len(ask_orders)))
            size = self.calculate_gradient_order_size(params['base_size'], gradient_step, ind, web_depth, self.mm_gradient_factor)
            # self.print(f"Adding new top ask order: {web_depth=} {ind=} {size=}")
            size = max(size, gradient_step)
            ask_orders.insert(0, Order(
                client_id=self.next_order_id,
                order_type=OrderType.ASK,
                price=new_ask_price,
                size=min(size, 2 * params['base_size']),
                timestamp=current_time
            ))
            self.next_order_id += 1
        
            # Delete previous farthest ask (keep the new profit-taking ask)
            # prev_max_ask = max([x.price for x in ask_orders]) if ask_orders else None
            # if prev_max_ask is not None:
            #     for o in ask_orders:
            #         if o.price == prev_max_ask and o.price != new_ask_price:
            #             o.to_delete = True
            #             # self.print(f"Deleted previous farthest ask order: {o.price}")
            #             break
           # if len(bid_orders):
            #     last_bid_web_price = max([x.price for x in bid_orders])
            # else:
            #     last_bid_web_price = order_price
            # trigger_price = last_bid_web_price * (1 + params['bid_spread'] * 0.5)
            # bid_orders.append(Order(
            #     client_id=self.next_order_id,
            #     order_type=OrderType.BID,
            #     price=trigger_price * (1 + self.slippage),
            #     size=params['bid_size'],
            #     timestamp=current_time,
            #     trigger_price=trigger_price,
            #     order_subtype="trigger",
            #     is_algo_order=True
            # ))
            # self.next_order_id += 1
            # if is_algo_order and len(bid_orders) > 2:
                # for o in ask_orders:
                #     o.to_delete = True
                # take_profit_price = order_price * (1 - params['bid_spread'])
                # if position > 0:
                #     size = position
                #     # ADD TAKE PROFIT ORDER
                #     ask_orders.append(Order(
                #         client_id=self.next_order_id,
                #         order_type=OrderType.ASK,
                #         price=take_profit_price * 0.9995,
                #         size=size,
                #         timestamp=current_time,
                #         trigger_price=take_profit_price,
                #         order_subtype="take_profit",
                #         is_algo_order=True
                #     ))
                #     self.next_order_id += 1
                # EXPAND WAVE RIDING WEB

            # else:
        elif side == OrderType.ASK:

            # new_ask_price = last_ask_web_price * (1 + params['ask_spread'])
            # new_ask_size = self.calculate_gradient_order_size(params['ask_size'], gradient_ask_step, web_depth - 1, web_depth, self.mm_gradient_factor)
            # # self.print(f"Adding new low ask order: {new_ask_price}"
            # ask_orders.append(Order(
            #     client_id=self.next_order_id,
            #     order_type=OrderType.ASK,
            #     price=new_ask_price,
            #     size=new_ask_size,
            #     timestamp=current_time
            # ))
            # self.next_order_id += 1
            
            # Add new top bid order
            new_bid_price = order_price * (1 - params['profit_spread'])
            ind = abs(int(web_depth - len(bid_orders)))
            size = self.calculate_gradient_order_size(params['base_size'], gradient_step, ind, web_depth, self.mm_gradient_factor)
            # self.print(f"Adding new top bid order: {web_depth=} {ind=} {size=}")
            # self.print(f"Adding new top bid order: {new_bid_price}")
            size = max(size, gradient_step)
            bid_orders.insert(0, Order(
                client_id=self.next_order_id,
                order_type=OrderType.BID,
                price=new_bid_price,
                size=min(size, 2 * params['base_size']),
                timestamp=current_time
            ))
            self.next_order_id += 1
            
            # Delete previous farthest bid (keep the new profit-taking bid)
            # prev_min_bid = min([x.price for x in bid_orders]) if bid_orders else None
            # if prev_min_bid is not None:
            #     for o in bid_orders:
            #         if o.price == prev_min_bid and o.price != new_bid_price:
            #             o.to_delete = True
            #             # self.print(f"Deleted previous farthest bid order: {o.price}")
            #             break
                        # if len(ask_orders):
            #     last_ask_web_price = min([x.price for x in ask_orders])
            # else:
            #     last_ask_web_price = order_price
            # trigger_price = last_ask_web_price * (1 - params['ask_spread'] * 0.5)
            # ask_orders.append(Order(
            #     client_id=self.next_order_id,
            #     order_type=OrderType.ASK,
            #     price=trigger_price * (1 - self.slippage),
            #     size=params['ask_size'],
            #     timestamp=current_time,
            #     trigger_price=trigger_price,
            #     order_subtype="trigger",
            #     is_algo_order=True
            # ))
            # self.next_order_id += 1
            # if is_algo_order and len(ask_orders) > 2:
                # for o in bid_orders:
                #     o.to_delete = True
                # take_profit_price = order_price * (1 + params['ask_spread'])
                # if position < 0:
                #     top_bid_size = abs(position)
                #     bid_orders.append(Order(
                #         client_id=self.next_order_id,
                #         order_type=OrderType.BID,
                #         price=take_profit_price * 1.0005,
                #         size=top_bid_size,
                #         timestamp=current_time,
                #         trigger_price=take_profit_price,
                #         order_subtype="take_profit",
                #         is_algo_order=True
                #     ))
                #     self.next_order_id += 1
                #EXPAND WAVE RIDING WEB

            # else:
            #     # Add new low ask order
        return bid_orders, ask_orders
    