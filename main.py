from dataclasses import dataclass
import pandas as pd
from clients.okx import OKXClient
from prediction_module import PredictionModule
from core.enums import OrderType, Candle, Order, OrderStatus
from order_web_counter import OrderWebCounter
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



class MMBot:
    def __init__(self):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.telegram = Telegram()
        self.bid_orders = []
        self.ask_orders = []
        self.client = OKXClient(config['OKX'], settings, self)
        # Initialize prediction module with extremes calculator
        extremes_calc = MarketExtremesCalculator(self.client)
        self.prediction_module = PredictionModule(
            candles=self.client.get_candles(3, 1),
            extremes_calculator=extremes_calc
        )
        self.running = True
        self.take_profit = float(settings['TAKE_PROFIT'])
        self.pnl_cream = float(settings['PNL_CREAM'])
        self.slippage_treshold = float(settings['SLIPPAGE_TRESHOLD'])
        self.pnl_step = float(settings['PNL_STEP'])
        self.stop_loss = float(settings['STOP_LOSS'])
        self.base_fee = 0.0005
            # Order web counter (shared logic with simulator
        self.risk_widen = 1.0
            # Last executed order for web anchoring
        self.last_executed_order = self.get_last_order()
        if self.last_executed_order:
            self.print(f"""Last executed order: 
                            {self.last_executed_order.order_type} 
                            {self.last_executed_order.price} 
                            {self.last_executed_order.size} 
                            {self.last_executed_order.client_id}
                            {self.last_executed_order.order_id}""")
        last_id = int(self.last_executed_order.client_id) if self.last_executed_order else 0
        self.order_web_counter = OrderWebCounter(
            prediction_module=self.prediction_module, 
            settings=settings, 
            maker_fee=self.client.fee_maker,
            taker_fee=self.client.fee_taker,
            min_size=self.client.get_min_size(),
            last_id=int(last_id))
        self.stop_loss_order = {'client_id': None, 'price': None, 'size': None, 'side': None}
        self.sent_orders_exp_px = {}

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2025-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    @try_exc_regular
    def get_prediction(self, candle: Candle = None):
        return self.prediction_module.predict(candle)

    @try_exc_async
    async def count_order_web(self, new_candle: bool = False):
        # Indicator-driven web (simulator strategy)
        # Update indicators via shared module
        df = self.prediction_module.candles_df
        if df is None or df.empty:
            return [], []
        candle_index = len(df) - 1
        self.order_web_counter.update_market_indicators(df, candle_index)
        # prediction = self.client.last_prediction
        # CLOSE POSITION ON WEAK TRENDS
        # if prediction.trend_strength < self.order_web_counter.trend_treshold:
        #     await self.close_position(reason='Weak trend')
        #     self.bid_orders = []
        #     self.ask_orders = []
        # elif prediction.trend_strength < -self.order_web_counter.trend_treshold:
        #     await self.close_position(reason='Weak trend')
        #     self.bid_orders = []
        #     self.ask_orders = []
        # Use current orderbook mid
        # ob = self.client.get_orderbook() # TODO: get orderbook from prediction module
        # if not new_candle:
        #     return
        ob = self.client.orderbook
        mid = (ob['bids'][0][0] + ob['asks'][0][0]) / 2
        pos = float(self.client.get_position())
        if pos > 0:
            await self.check_for_takeprofit(ob['bids'][0][0], self.client.position['entry_price'], pos)
        elif pos < 0:
            await self.check_for_takeprofit(ob['asks'][0][0], self.client.position['entry_price'], pos)
        balance_usd = self.client.get_balance()

        bid_orders, ask_orders = self.order_web_counter.create_order_web(
            current_price=mid,
            current_time=pd.Timestamp.now(),
            last_executed_order=self.last_executed_order,
            position=pos,
            balance=balance_usd,
            prediction=self.client.last_prediction,
            risk_widen=self.risk_widen,
            orderbook_data=None
        )
        # self.print(f"New order web:")
        # for o in bid_orders:
        #     self.print(f"{o.order_type} px:{round(o.price, 2)} sz:{round(o.size, 5)} tg.px:{round(o.trigger_price, 2)}")
        # for o in ask_orders:
        #     self.print(f"{o.order_type} px:{round(o.price, 2)} sz:{round(o.size, 5)} tg.px:{round(o.trigger_price, 2)}")
        # print('\n\n')
        if bid_orders or ask_orders:
            self.bid_orders = bid_orders
            self.ask_orders = ask_orders
        else:
            self.bid_orders = []
            self.ask_orders = []
            # self.client.cancel_all_orders()

    @try_exc_async
    async def close_position(self, reason: str = 'Unknown'):
        exp_price = self.client.get_current_price()
        if self.client.get_position() > 0:
            client_id = self.order_web_counter.next_order_id
            self.queue.put_nowait(('create_order', {'price': 0, 
                                                    'size': self.client.get_position(), 
                                                    'side': 'sell', 
                                                    'client_id': client_id,
                                                    'reduceOnly': True}))
            self.order_web_counter.next_order_id += 1
            self.client.position['top_pnl'] = 0
            # ord_id = await self.client.create_order(0, self.client.get_position(), 'sell', 'market')
            self.sent_orders_exp_px[client_id] = {'price': exp_price,
                                        'reason': reason}
            message = f"Closing short position {self.client.get_position()} {client_id=} {reason=}"
            self.telegram.send_message(message, TG_Groups.MainGroup)
            self.print(message)
        elif self.client.get_position() < 0:
            client_id = self.order_web_counter.next_order_id
            self.queue.put_nowait(('create_order', {'price': 0, 
                                                    'size': abs(self.client.get_position()), 
                                                    'side': 'buy', 
                                                    'client_id': client_id,
                                                    'reduceOnly': True}))
            self.order_web_counter.next_order_id += 1
            self.client.position['top_pnl'] = 0
            # ord_id = await self.client.create_order(0, abs(self.client.get_position()), 'buy', 'market')
            self.sent_orders_exp_px[client_id] = {'price': exp_price,
                                            'reason': reason}
            message = f"Closed long position {self.client.get_position()} {client_id=} {reason=}"
            self.telegram.send_message(message, TG_Groups.MainGroup)
            self.print(message)
        if self.stop_loss_order['client_id'].get('client_id'):
            self.queue.put_nowait(('cancel_order', {'client_id': self.stop_loss_order['client_id'].get('client_id')}))
            self.stop_loss_order = {'client_id': None, 'price': None, 'size': None, 'side': None}

    @try_exc_async
    async def check_stop_loss(self, orderbook, position):
        entry_price = position['entry_price']
        size = position['amount']
        top_pnl = position['top_pnl']
        if size > 0:
            price = orderbook['bids'][0][0]
            limit_pnl = abs(size) * price * self.base_fee * self.pnl_step
            pnl = max(0.0, (price - entry_price) * size)
            # Update top pnl if we made a new high
            updated_top = top_pnl
            if pnl > limit_pnl:
                if pnl > top_pnl * 1.05:
                    self.client.position['top_pnl'] = pnl
                # Target PnL for the whole position
                    target_pnl = self.pnl_cream * pnl
                    stop_loss_price = entry_price + target_pnl / max(size, 1e-12)
                    await self.replace_stop_loss(stop_loss_price, size, 'sell')
                    self.telegram.send_message(f"Replaced sell stop loss {pnl=} {stop_loss_price=} {entry_price=} {price=} {size=}", TG_Groups.Alerts)
                    return
                elif self.stop_loss_order.get('size') and abs(size) > self.stop_loss_order['size']:
                    sz = self.stop_loss_order['size']
                    px = self.stop_loss_order['price']
                    stop_loss_price = entry_price + updated_top / max(size, 1e-12)
                    await self.replace_stop_loss(self.stop_loss_order['price'], size, 'sell')
                    self.telegram.send_message(f"Updated sell stop loss {sz} => {size} | {px} => {stop_loss_price}", TG_Groups.Alerts)
                    return
            else:
                stop_loss_price = (1 - self.stop_loss) * entry_price
                last_size = self.stop_loss_order.get('size', 0)
                last_size = 0 if last_size is None else last_size
                if abs(size) != abs(last_size):
                    sz = self.stop_loss_order['size']
                    px = self.stop_loss_order['price']
                    await self.replace_stop_loss(stop_loss_price, abs(size), 'sell')
                    self.telegram.send_message(f"Updated sell stop loss {sz} => {size} | {px} => {stop_loss_price}", TG_Groups.Alerts)
                    return
        elif size < 0:
            price = orderbook['asks'][0][0]
            limit_pnl = abs(size) * price * self.base_fee * self.pnl_step
            pnl = max(0.0, (entry_price - price) * abs(size))
            # Update top pnl if we made a new high
            updated_top = top_pnl
            if pnl > limit_pnl:
                if pnl > top_pnl * 1.05:
                    self.client.position['top_pnl'] = pnl
                    # Target PnL for the whole position
                    target_pnl = self.pnl_cream * pnl
                    if target_pnl > 0:
                        stop_loss_price = entry_price - target_pnl / max(abs(size), 1e-12)
                        await self.replace_stop_loss(stop_loss_price, abs(size), 'buy')
                        self.telegram.send_message(f"Replaced buy stop loss {pnl=} {stop_loss_price=} {entry_price=} {price=} {size=}", TG_Groups.Alerts)
                        return
                elif self.stop_loss_order['size'] and abs(size) > self.stop_loss_order['size']:
                    sz = self.stop_loss_order['size']
                    px = self.stop_loss_order['price']
                    stop_loss_price = entry_price - updated_top / max(abs(size), 1e-12)
                    await self.replace_stop_loss(stop_loss_price, abs(size), 'buy')
                    self.telegram.send_message(f"Updated buy stop loss {sz} => {abs(size)} | {px} => {stop_loss_price}", TG_Groups.Alerts)
                    return
            else:
                stop_loss_price = (1 + self.stop_loss) * entry_price
                last_size = self.stop_loss_order.get('size', 0)
                last_size = 0 if last_size is None else last_size
                if abs(size) != abs(last_size):
                    sz = self.stop_loss_order['size']
                    px = self.stop_loss_order['price']
                    await self.replace_stop_loss(stop_loss_price, abs(size), 'buy')
                    self.telegram.send_message(f"Updated buy stop loss {sz} => {abs(size)} | {px} => {stop_loss_price}", TG_Groups.Alerts)
                    return

    @try_exc_async
    async def replace_stop_loss(self, price, size, side):
        if side == 'sell':
            client_id = self.order_web_counter.next_order_id
            self.queue.put_nowait(('create_order', 
                                        {'price': price, 
                                        'size': size, 
                                        'side': side, 
                                        'client_id': client_id,
                                        'reduceOnly': True}))
            self.order_web_counter.next_order_id += 1
            # resp = await self.client.create_order(price, size, 'sell', 'limit')
            self.print(f"Replaced stop loss order {client_id}")
            if self.stop_loss_order['client_id']:
                self.queue.put_nowait(('cancel_order', {'client_id': self.stop_loss_order['client_id']}))
            self.stop_loss_order = {'client_id': client_id, 'price': price, 'size': size, 'side': side}
            return client_id
        elif side == 'buy':
            client_id = self.order_web_counter.next_order_id
            self.queue.put_nowait(('create_order', 
                                        {'price': price, 
                                        'size': size, 
                                        'side': side, 
                                        'client_id': client_id,
                                        'reduceOnly': True}))
            self.order_web_counter.next_order_id += 1
            # resp = await self.client.create_order(price, size, 'buy', 'limit')
            self.print(f"Replaced stop loss order {client_id}")
            if self.stop_loss_order['client_id']:
                self.queue.put_nowait(('cancel_order', {'client_id': self.stop_loss_order['client_id']}))
            self.stop_loss_order = {'client_id': client_id, 'price': price, 'size': size, 'side': side}
            return client_id
        return None

    @try_exc_async
    async def check_for_takeprofit(self, price, entry_price, size):
        if size > 0:
            take_profit_price = entry_price * (1 + self.take_profit)
            if price >= take_profit_price:
                await self.close_position(reason='Take profit')
                message = f"Take profit reached for {size} {entry_price} {price}"
                self.telegram.send_message(message, TG_Groups.MainGroup)
                self.print(message)
        elif size < 0:
            take_profit_price = entry_price * (1 - self.take_profit)
            if price <= take_profit_price:
                await self.close_position(reason='Take profit')
                message = f"Take profit reached for {size} {entry_price} {price}"
                self.telegram.send_message(message, TG_Groups.MainGroup)
                self.print(message)

    @try_exc_async
    async def check_for_triggers(self, orderbook, position):
        pos = position.get('amount', 0)
        if not self.bid_orders and not self.ask_orders and pos == 0:
            return
        for o in self.bid_orders:
            price = orderbook['asks'][0][0]
            if o.trigger_price <= price:
                if price * (1 - self.slippage_treshold) < o.trigger_price and not o.placed:
                    self.queue.put_nowait(('create_order', 
                                        {'price': 0, 
                                        'size': o.size, 
                                        'side': 'buy', 
                                        'client_id': o.client_id,
                                        'reduceOnly': False}))
                    # ord_id = await self.client.create_order(o.trigger_price, o.size, 'buy', 'market')
                    self.print(f"Trigger price {o.trigger_price} reached for order {o.client_id}")
                    self.sent_orders_exp_px[o.client_id] = {'price': o.trigger_price,
                                        'reason': 'Trigger price reached'}
                    o.placed = True
                else:
                    message = f"Trigger price missed for {o.order_type} {o.trigger_price}"
                    self.telegram.send_message(message, TG_Groups.Alerts)
                    self.print(message)
                self.bid_orders.remove(o)
        for o in self.ask_orders:
            price = orderbook['bids'][0][0]
            if o.trigger_price >= price:
                if price * (1 + self.slippage_treshold) > o.trigger_price and not o.placed:
                    self.queue.put_nowait(('create_order', 
                                           {'price': 0, 
                                            'size': o.size, 
                                            'side': 'sell', 
                                            'client_id': o.client_id,
                                            'reduceOnly': False}))
                    # ord_id = await self.client.create_order(o.trigger_price, o.size, 'sell', 'market')
                    self.print(f"Trigger price {o.trigger_price} reached for order {o.client_id}")
                    self.sent_orders_exp_px[o.client_id] = {'price': o.trigger_price,
                                        'reason': 'Trigger price reached'}
                    o.placed = True
                else:
                    message = f"Trigger price missed for {o.order_type} {o.trigger_price}"
                    self.telegram.send_message(message, TG_Groups.Alerts)
                    self.print(message)
                self.ask_orders.remove(o)
        await self.check_stop_loss(orderbook, position)

    @try_exc_regular
    def get_last_order(self):
        db = Database()
        last_deal = db.get_last_deal()
        db.close()
        if last_deal is None:
            return None
        self.last_executed_order = Order(
            order_id=last_deal[5],
            client_id=int(last_deal[7]),
            order_type=OrderType.BID if last_deal[3] == 'buy' else OrderType.ASK,
            price=last_deal[1],
            size=last_deal[2],
            timestamp=last_deal[0],
            execution_price=last_deal[1],
            execution_timestamp=last_deal[0],
            executed=True,
            placed=True,
            to_delete=False)
        return self.last_executed_order

    @try_exc_async
    async def update_order_web(self, deal):
        # Anchor last executed order for shared web logic
        side = OrderType.BID if deal['side'] == 'buy' else OrderType.ASK
        self.last_executed_order = Order(
            client_id=int(deal['client_id']),
            order_id=deal['order_id'],
            order_type=side,
            price=deal['expect_price'],
            size=deal['expect_amount_coin'],
            timestamp=deal['datetime_exchange'],
            execution_price=deal['factual_price'],
            execution_timestamp=pd.Timestamp.now(),
            executed=True
        )
        if side == OrderType.BID:
            for o in self.bid_orders:
                if o.client_id == self.last_executed_order.client_id:
                    self.queue.put_nowait(('cancel_order', {'order_id': o.order_id}))
                    self.bid_orders.remove(o)
                    break
        elif side == OrderType.ASK:
            for o in self.ask_orders:
                if o.client_id == self.last_executed_order.client_id:
                    self.queue.put_nowait(('cancel_order', {'order_id': o.order_id}))
                    self.ask_orders.remove(o)
                    break

        # Rebuild/expand web from shared logic using latest state
        df = self.prediction_module.candles_df
        if df is not None and not df.empty:
            self.order_web_counter.update_market_indicators(df, len(df) - 1)
        position_btc = float(self.client.get_position())

        self.bid_orders, self.ask_orders = self.order_web_counter.expand_web_side(
                        side, 
                        deal['factual_price'], 
                        deal['timestamp'], 
                        position_btc,
                        self.bid_orders,
                        self.ask_orders,
                        is_algo_order=True)
        # self.print(f"Updated order web:")
        # for o in self.bid_orders:
        #     self.print(f"{o.order_type} px:{round(o.price, 2)} sz:{round(o.size, 5)} tg.px:{round(o.trigger_price, 2)}")
        # for o in self.ask_orders:
        #     self.print(f"{o.order_type} px:{round(o.price, 2)} sz:{round(o.size, 5)} tg.px:{round(o.trigger_price, 2)}")
        # print('\n\n')
    # @try_exc_async
    # async def place_orders_mm(self):
    #     # 1) Separate regular orders from algo orders
    #     regular_orders: list[Order] = []
    #     algo_orders: list[Order] = []
        
    #     for o in self.bid_orders + self.ask_orders:
    #         if not o.placed:
    #             o.price = self.client.fit_price(o.price)
    #             if o.is_algo_order:
    #                 algo_orders.append(o)
    #             else:
    #                 regular_orders.append(o)

    #     response = []
        
    #     # Place regular orders in batches
    #     while regular_orders:
    #         chunk = regular_orders[:20]
    #         regular_orders = regular_orders[20:]
    #         data = await self.client.place_batch_orders(chunk)
    #         response.extend(data)
            
    #     # Place algo orders individually (OKX algo endpoint)
    #     for algo_order in algo_orders:
    #         try:
    #             data = await self.client.place_algo_order(algo_order)
    #             response.append(data)
    #         except Exception as e:
    #             self.print(f"Failed to place algo order: {e}")
    #             response.append({'sCode': '1', 'error': str(e), 'clOrdId': str(algo_order.client_id)})

    #     self.update_new_orders(response)

    #     # 2) Then cancel any marked-for-deletion orders to avoid race with placement
    #     for o in list(self.bid_orders):
    #         if o.placed and o.to_delete:
    #             self.queue.put_nowait(('cancel_order', {'order_id': o.order_id}))
    #             self.bid_orders.remove(o)
    #     for o in list(self.ask_orders):
    #         if o.placed and o.to_delete:
    #             self.queue.put_nowait(('cancel_order', {'order_id': o.order_id}))
    #             self.ask_orders.remove(o)

    #     self.new_orders_check_up()

    # def update_new_orders(self, response):
    #     for order in response:
    #         if order['sCode'] == '0':
    #             for o in self.bid_orders:
    #                 if str(o.client_id) == order['clOrdId']:
    #                     o.placed = True
    #                     self.print(f"Order {o.order_type} {o.price} {o.size} placed")
    #                     o.order_id = order['ordId']
    #                     o.timestamp = pd.Timestamp(float(order['ts']) / 1000)
    #                     break
    #             for o in self.ask_orders:
    #                 if str(o.client_id) == order['clOrdId']:
    #                     o.placed = True
    #                     self.print(f"Order {o.order_type} {o.price} {o.size} placed")
    #                     o.order_id = order['ordId']
    #                     o.timestamp = pd.Timestamp(float(order['ts']) / 1000)
    #                     break
    #         else:
    #             self.print(f"Error placing order: {order}")
            # if order['side'] == 'buy' and order['status'] in [OrderStatus.NEW, OrderStatus.PROCESSING]:
            #     for o in self.bid_orders:
            #         if o.price == order['expect_price']:
            #             o.placed = True
            #             o.order_id = order['order_id']
            #             break
            # elif order['side'] == 'sell' and order['status'] in [OrderStatus.NEW, OrderStatus.PROCESSING]:
            #     for o in self.ask_orders:
            #         if o.price == order['expect_price']:
            #             o.placed = True
            #             o.order_id = order['order_id']
            #             break

    # def new_orders_check_up(self):
    #     for o in self.bid_orders:
    #         if not o.placed:
    #             self.print(f"Order {o.order_type} {o.price} {o.size} not placed")
    #     for o in self.ask_orders:
    #         if not o.placed:
    #             self.print(f"Order {o.order_type} {o.price} {o.size} not placed")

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
                asyncio.create_task(self.telegram.async_send_message(shutdown_message, TG_Groups.Alerts))
            except:
                self.telegram.send_message(shutdown_message, TG_Groups.Alerts)
            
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
        while True:
            # if self.client.new_candle:
            #     self.client.new_candle = False
            #     asyncio.run(self.count_order_web())
            time.sleep(1)
        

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

    