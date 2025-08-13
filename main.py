from dataclasses import dataclass
from clients.okx import OKXClient
from prediction_module import PredictionModule
from core.enums import OrderSide, Candle
import configparser
import sys
import asyncio
import inspect
import datetime
import time
import signal
import atexit
from core.wrappers import try_exc_async, try_exc_regular
from core.telegram import Telegram, TG_Groups
from database import Database
from market_extremes_calculator import MarketExtremesCalculator
from math import isfinite

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']


@dataclass
class Order:
    price: float
    size: float
    side: OrderSide

class MMBot:
    def __init__(self):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.telegram = Telegram()
        self.client = OKXClient(config['OKX'], settings['COIN'], self)
        # Initialize prediction module with extremes calculator
        extremes_calc = MarketExtremesCalculator(self.client)
        self.prediction_module = PredictionModule(
            candles=self.client.get_candles(3, 1),
            tests=False,
            extremes_calculator=extremes_calc
        )
        self.target_profit = float(settings['TARGET_PROFIT'])
        self.max_leverage = float(settings['LEVERAGE'])
        self.max_order_size_btc = float(settings['MAX_ORDER_SIZE_BTC'])
        self.min_order_size_btc = self.client.get_min_size()
        self.fee = self.client.get_fee()
        self.trading_range = float(settings['TRADING_RANGE_PERCENT'])
        self.max_orders_per_side = int(settings['MAX_ORDERS_PER_SIDE'])
        self.order_size = 0
        self.order_step = 0
        self.running = True

        # Indicator-driven market making (simulator strategy)
        self.use_indicator_strategy = True
        # Risk and spread knobs (with safe fallbacks if not in config)
        self.max_exposure_pct = float(settings.get('MAX_EXPOSURE_PCT', 0.5))
        self.inventory_skew_strength = float(settings.get('INVENTORY_SKEW_STRENGTH', 0.7))
        self.trend_spread_influence = float(settings.get('TREND_SPREAD_INFLUENCE', 0.5))
        self.bb_spread_influence = float(settings.get('BB_SPREAD_INFLUENCE', 0.3))
        # Indicator cache
        self.current_atr = 0.0
        self.bb_upper = 0.0
        self.bb_lower = 0.0
        self.bb_middle = 0.0
        self.bb_position = 0.0

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2025-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    def get_order_size_and_step(self, max_position):
        volume_per_percent_move = max_position / self.trading_range
        orders_per_percent_move = volume_per_percent_move / self.max_order_size_btc
        self.print(f"orders_per_percent_move: {orders_per_percent_move}")
        if orders_per_percent_move < 1:
            orders_per_percent_move = volume_per_percent_move / self.min_order_size_btc
            self.print(f"orders_per_percent_move: {orders_per_percent_move}")
        order_step = (1 / orders_per_percent_move) / 100
        self.print(f"order_step: {order_step}")
        order_size = volume_per_percent_move * order_step * 100
        self.print(f"order_size: {order_size}")
        if order_size < self.min_order_size_btc:
            order_size = self.min_order_size_btc
        if order_size > self.max_order_size_btc:
            order_size = self.max_order_size_btc
        return order_size, order_step

    def get_prediction(self, candle: Candle = None):
        return self.prediction_module.predict(candle)

    # ============ Indicator-driven strategy (from simulator) ============
    def _update_market_indicators(self):
        df = self.prediction_module.candles_df
        if df is None or df.empty:
            return
        idx = len(df) - 1
        # ATR and Bollinger (long timeframe columns are present in df)
        self.current_atr = float(df['atr_long'].iloc[idx]) if 'atr_long' in df.columns else 0.0
        self.bb_upper = float(df['bb_upper_long'].iloc[idx]) if 'bb_upper_long' in df.columns else 0.0
        self.bb_lower = float(df['bb_lower_long'].iloc[idx]) if 'bb_lower_long' in df.columns else 0.0
        self.bb_middle = (self.bb_upper + self.bb_lower) / 2 if (self.bb_upper and self.bb_lower) else 0.0
        current_price = float(df['close'].iloc[idx])
        if self.bb_upper > self.bb_lower and isfinite(current_price):
            self.bb_position = (current_price - self.bb_lower) / (self.bb_upper - self.bb_lower)
            self.bb_position = max(0.0, min(1.0, self.bb_position))
        else:
            self.bb_position = 0.5

    def _calculate_dynamic_web_depth(self, volatility_score: float, trend_strength: float) -> int:
        base_depth = max(3, min(self.max_orders_per_side, self.max_orders_per_side))
        vol_mult = 1.0 + max(0.0, volatility_score) * 0.5
        trend_mult = 1.0 + abs(trend_strength) * 0.3
        depth = int(base_depth * vol_mult * trend_mult)
        return max(3, min(self.max_orders_per_side, depth))

    def _calculate_indicator_trading_params(self, current_price: float, prediction):
        # Prediction carries volatility_score and trend_strength
        volatility_score = prediction.volatility_score
        trend_strength = prediction.trend_strength

        atr_multiplier = self.current_atr / current_price if self.current_atr > 0 else 0.001
        # Wider floors like simulator to overcome fees/noise
        base_spread = max(self.fee * 6, atr_multiplier * 0.6)
        bid_spread = base_spread
        ask_spread = base_spread

        # Volatility widens both sides
        vol_widen = 1.0 + max(0.0, volatility_score - 0.5) * 0.8
        bid_spread *= vol_widen
        ask_spread *= vol_widen

        # Trend influence
        if trend_strength >= 0:
            bid_spread *= 1.0 - min(0.4, trend_strength * self.trend_spread_influence)
            ask_spread *= 1.0 + min(0.8, trend_strength * self.trend_spread_influence)
        else:
            d = abs(trend_strength)
            ask_spread *= 1.0 - min(0.4, d * self.trend_spread_influence)
            bid_spread *= 1.0 + min(0.8, d * self.trend_spread_influence)

        # Bollinger influence
        bb_bias = (self.bb_position - 0.5) * 2.0  # [-1,1]
        if bb_bias >= 0:
            ask_spread *= 1.0 + min(0.6, bb_bias * self.bb_spread_influence)
        else:
            bid_spread *= 1.0 + min(0.6, abs(bb_bias) * self.bb_spread_influence)

        # Profit spread cushion similar to simulator (without vol param available here)
        profit_spread = max(base_spread * 1.6, self.fee * 8)

        # Risk management sizing
        balance_btc = float(self.client.get_balance_btc())
        current_pos_btc = float(self.client.get_position())
        account_value = balance_btc * current_price
        max_position_value = account_value * self.max_leverage * self.max_exposure_pct
        current_exposure_value = abs(current_pos_btc) * current_price
        remaining_exposure_value = max(0.0, max_position_value - current_exposure_value)
        base_order_size_btc = remaining_exposure_value / current_price / max(1, self.max_orders_per_side)

        # Inventory skew
        exposure_ratio = (current_pos_btc * current_price / max_position_value) if max_position_value > 0 else 0.0
        long_bias = max(0.0, exposure_ratio)
        short_bias = max(0.0, -exposure_ratio)
        size_bias = self.inventory_skew_strength
        bid_size_mult = max(0.1, 1.0 - long_bias * size_bias + short_bias * size_bias)
        ask_size_mult = max(0.1, 1.0 - short_bias * size_bias + long_bias * size_bias)
        disable_bids = long_bias >= 0.98
        disable_asks = short_bias >= 0.98

        web_depth = self._calculate_dynamic_web_depth(volatility_score, trend_strength)
        params = {
            'bid_spread': bid_spread,
            'ask_spread': ask_spread,
            'profit_spread': profit_spread,
            'bid_size': 0.0 if disable_bids else base_order_size_btc * bid_size_mult,
            'ask_size': 0.0 if disable_asks else base_order_size_btc * ask_size_mult,
            'web_depth': web_depth,
        }
        return params

    def _build_indicator_order_web(self, current_price: float, params):
        buy_orders, sell_orders = [], []
        # Initial around mid using profit spread
        first_bid = current_price * (1 - params['profit_spread'] / 2)
        first_ask = current_price * (1 + params['profit_spread'] / 2)
        # Geometric progression using side spreads
        last_bid = first_bid
        last_ask = first_ask
        for i in range(params['web_depth']):
            if i == 0:
                bid_price = first_bid
                ask_price = first_ask
            else:
                bid_price = last_bid * (1 - params['bid_spread'])
                ask_price = last_ask * (1 + params['ask_spread'])
                last_bid = bid_price
                last_ask = ask_price
            if params['bid_size'] > 0:
                buy_orders.append(Order(self.client.fit_price(bid_price), params['bid_size'], OrderSide.BUY))
            if params['ask_size'] > 0:
                sell_orders.append(Order(self.client.fit_price(ask_price), params['ask_size'], OrderSide.SELL))
        return buy_orders, sell_orders

    @try_exc_regular
    def get_zero_point_orders(self, order_size):
        buy_orders = []
        sell_orders = []
        ob = self.client.get_orderbook()
        diff = self.fee + self.target_profit / 2
        buy_order_price = self.client.fit_price(ob['bids'][0][0] * (1 - diff))
        sell_order_price = self.client.fit_price(ob['asks'][0][0] * (1 + diff))
        buy_orders.append(Order(buy_order_price, order_size, OrderSide.BUY))
        sell_orders.append(Order(sell_order_price, order_size, OrderSide.SELL))
        return buy_orders, sell_orders

    @try_exc_regular
    def count_order_web(self):
        if self.use_indicator_strategy:
            # Indicator-driven web (simulator strategy)
            self._update_market_indicators()
            # Use current orderbook mid
            ob = self.client.get_orderbook()
            mid = (ob['bids'][0][0] + ob['asks'][0][0]) / 2
            prediction = self.get_prediction()  # uses internal df
            params = self._calculate_indicator_trading_params(mid, prediction)
            return self._build_indicator_order_web(mid, params)
        
        # Legacy fixed-step approach
        balance = self.client.get_balance_btc()
        max_position = balance * self.max_leverage
        current_position = self.client.get_position()
        # DEFINING ORDER SIZE AND ORDER STEP
        self.order_size, self.order_step = self.get_order_size_and_step(max_position)
        if current_position == 0:
            # DEFINING FIRST ORDERS PRICES
            buy_orders, sell_orders = self.get_zero_point_orders(self.order_size)
            # DEFINING ORDER WEB PRICES
            buy_orders, sell_orders = self.get_order_web(buy_orders, 
                                                         sell_orders, 
                                                         self.order_step, 
                                                         self.order_size, 
                                                         max_position)
            return buy_orders, sell_orders
        else:
            buy_orders, sell_orders, self.order_size = self.get_first_order(self.order_step, self.order_size)
            max_pos_buy = max_position - current_position
            max_pos_sell = abs(max_position + current_position)
            buy_orders, sell_orders = self.get_order_web(buy_orders, 
                                                         sell_orders, 
                                                         self.order_step, 
                                                         self.order_size, 
                                                         max_position, 
                                                         max_pos_buy, 
                                                         max_pos_sell)
            return buy_orders, sell_orders

    @try_exc_regular
    def get_order_web(
            self, 
            buy_orders, 
            sell_orders, 
            order_step, 
            order_size, 
            max_pos, 
            max_pos_buy=None, 
            max_pos_sell=None):
        
        total_position_buy = buy_orders[0].size
        total_position_sell = sell_orders[0].size
        max_pos_buy = max_pos_buy if max_pos_buy else max_pos
        max_pos_sell = max_pos_sell if max_pos_sell else max_pos
        for i in range(self.max_orders_per_side - 1):
            if total_position_buy < max_pos_buy:
                last_buy_price = buy_orders[-1].price
                next_buy_price = self.client.fit_price(last_buy_price * (1 - order_step))
                buy_orders.append(Order(next_buy_price, order_size, OrderSide.BUY))
                total_position_buy += order_size
            if total_position_sell < max_pos_sell:
                last_sell_price = sell_orders[-1].price
                next_sell_price = self.client.fit_price(last_sell_price * (1 + order_step))
                sell_orders.append(Order(next_sell_price, order_size, OrderSide.SELL))
                total_position_sell += order_size
        return buy_orders, sell_orders

    @try_exc_regular
    def get_first_order(self, order_step, order_size):
        db = Database()
        last_deal = db.get_last_deal()
        db.close()
        buy_orders = []
        sell_orders = []
        if last_deal:
            side = last_deal[3]
            order_size = last_deal[2]
            current_price = self.client.get_current_price()
            if side == OrderSide.BUY:
                price = self.client.fit_price(last_deal[1] * (1 + 2 * self.fee + self.target_profit))
                if price < current_price:
                    tick_size = self.client.get_tick_size()
                    price = current_price + 10 * tick_size
                buy_order_price = self.client.fit_price(price * (1 - order_step))
                buy_orders.append(Order(buy_order_price, order_size, OrderSide.BUY))
                sell_orders.append(Order(price, order_size, OrderSide.SELL))
            else:
                price = self.client.fit_price(last_deal[1] * (1 - 2 * self.fee - self.target_profit))
                if price > current_price:
                    tick_size = self.client.get_tick_size()
                    price = current_price - 10 * tick_size
                sell_order_price = self.client.fit_price(price * (1 + order_step))
                sell_orders.append(Order(sell_order_price, order_size, OrderSide.SELL))
                buy_orders.append(Order(price, order_size, OrderSide.BUY))
        else:
            buy_orders, sell_orders = self.get_zero_point_orders(self.max_order_size_btc)
        return buy_orders, sell_orders, order_size

    @try_exc_regular
    def update_order_web(self, deal):

        if deal['side'] == OrderSide.BUY:
            order_price = deal['factual_price'] * (1 + 2 * self.fee + self.target_profit)
        else:
            order_price = deal['factual_price'] * (1 - 2 * self.fee - self.target_profit)
        other_side = OrderSide.BUY if deal['side'] == OrderSide.SELL else OrderSide.SELL
        self.queue.put_nowait(('create_order', {'price': self.client.fit_price(order_price), 
                                                'size': self.order_size, 
                                                'side': other_side}))
        last_web_price, position_expand = self.client.get_last_web_order(other_side)
        if self.can_expand_order(other_side, position_expand):
            step = (1 - self.order_step) if deal['side'] == OrderSide.BUY else (1 + self.order_step)
            expand_order_price= self.client.fit_price(last_web_price * step)
            self.queue.put_nowait(('create_order', {'price': expand_order_price, 
                                                    'size': self.order_size, 
                                                    'side': deal['side']}))

    @try_exc_regular
    def can_expand_order(self, side, position_expand):
        balance = self.client.get_balance_btc()
        max_position = balance * self.max_leverage
        current_position = self.client.get_position()
        max_pos_buy = max_position - current_position
        max_pos_sell = abs(max_position + current_position)
        if side == OrderSide.BUY:
            if current_position + position_expand + self.order_size >= max_pos_buy:
                return False
        else:
            if current_position - position_expand - self.order_size <= -max_pos_sell:
                return False
        return True

    def cleanup(self, exit_reason="Unknown"):
        """Cleanup function that runs on exit"""
        try:
            self.print(f"Starting cleanup - Exit reason: {exit_reason}")
            
            # Set running flag to False to stop the main loop
            self.running = False
            
            # Send shutdown notification
            shutdown_message = f"MMBot shutting down\n"
            shutdown_message += f"Datetime: {str(datetime.datetime.now()).split('.')[0]}\n"
            shutdown_message += f"Exit reason: {exit_reason}\n"
            shutdown_message += f"ENV: {self.telegram.env}"
            
            # Try to send via async first, fallback to sync
            try:
                asyncio.create_task(self.telegram.async_send_message(shutdown_message, TG_Groups.MainGroup))
            except:
                self.telegram.send_message(shutdown_message, TG_Groups.MainGroup)
            
            # Close database connection
            if hasattr(self, 'db'):
                self.db.close()
                self.print("Database connection closed")
            
            # Cancel all orders if client is available
            if hasattr(self, 'client'):
                try:
                    self.client.cancel_all_orders()
                    self.print("All orders cancelled")
                except Exception as e:
                    self.print(f"Error cancelling orders: {e}")
                
                # Close client connections
                try:
                    self.client.close()
                    self.print("Client connections closed")
                except Exception as e:
                    self.print(f"Error closing client: {e}")
            
            self.print("Cleanup completed successfully")
            
        except Exception as e:
            self.print(f"Error during cleanup: {e}")
            import traceback
            traceback.print_exc()

    @try_exc_regular
    def run(self):
        self.queue = asyncio.Queue()
        self.client.run(self.queue)
        self.telegram.send_start_message(settings)
        buy_orders, sell_orders = self.count_order_web()
        for order in buy_orders:
            # self.print(order.price, order.size, order.side)
            self.queue.put_nowait(('create_order', {'price': order.price, 
                                                    'size': order.size, 
                                                    'side': order.side}))
        for order in sell_orders:
            # self.print(order.price, order.size, order.side)
            self.queue.put_nowait(('create_order', {'price': order.price, 
                                                    'size': order.size, 
                                                    'side': order.side}))

def signal_handler(signum, frame):
    """Handle system signals for graceful shutdown"""
    signal_name = signal.Signals(signum).name
    print(f"\nReceived signal {signal_name} ({signum})")
    if hasattr(signal_handler, 'bot'):
        signal_handler.bot.cleanup(f"Signal {signal_name}")
    sys.exit(0)

def atexit_handler():
    """Handle normal program exit"""
    if hasattr(atexit_handler, 'bot'):
        atexit_handler.bot.cleanup("Normal exit")

if __name__ == "__main__":
    bot = MMBot()
    
    # Register cleanup handlers
    signal_handler.bot = bot
    atexit_handler.bot = bot
    
    # Register signal handlers for graceful shutdown
    signal.signal(signal.SIGINT, signal_handler)   # Ctrl+C
    signal.signal(signal.SIGTERM, signal_handler)  # Termination signal
    signal.signal(signal.SIGQUIT, signal_handler)  # Quit signal
    
    # Register atexit handler for normal exit
    atexit.register(atexit_handler)
    
    try:
        bot.run()
        while bot.running:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nKeyboard interrupt received")
        bot.cleanup("Keyboard interrupt")
    except Exception as e:
        print(f"\nUnexpected error: {e}")
        bot.cleanup(f"Unexpected error: {e}")
        raise

    