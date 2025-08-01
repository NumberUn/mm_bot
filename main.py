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
        self.prediction_module = PredictionModule(self.client.get_candles(3, 1))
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
            buy_orders, sell_orders, self.order_size = self.get_first_order(self.order_step, 
                                                                            self.order_size)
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

    