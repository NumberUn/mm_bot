from numpy import False_
import requests
import json
import datetime
import hmac
import base64
import time
import threading
import asyncio
import aiohttp
import uvloop
import socket
import inspect
import random
import string
from core.telegram import Telegram, TG_Groups
from database import Database
import traceback
from core.enums import OrderType, Candle, OrderStatus, Order, timeframes
from fetch_historical_data import DataFetcher
import pandas as pd
import numpy as np

from aiohttp.resolver import AsyncResolver
from core.wrappers import try_exc_async, try_exc_regular
asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())


class OKXClient:
    WS_PBL = "wss://ws.okx.com:8443/ws/v5/public"
    WS_PRV = "wss://ws.okx.com:8443/ws/v5/private"
    WS_CND = "wss://ws.okx.com:8443/ws/v5/business"
    # AWS fallback (OKX docs: use when primary has connectivity issues)
    # WS_PBL = "wss://wsaws.okx.com:8443/ws/v5/public"
    # WS_PRV = "wss://wsaws.okx.com:8443/ws/v5/private"
    # WS_CND = "wss://wsaws.okx.com:8443/ws/v5/business"
    BASE_URL = 'https://www.okx.com'
    EXCHANGE_NAME = 'OKX'

    def __init__(self, config, settings, bot = None, candles = None, lite_mode = False):
        self.bot = bot
        self.leverage = settings['LEVERAGE']
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.print(f"OKXClient initialization started")
        self.queue = None
        self.symbol = settings['COIN']
        self.api_key = config['api_key']
        self.api_secret = config['api_secret']
        self.api_passphrase = config['passphrase']
        self.headers = {'Content-Type': 'application/json',
                        'Accept': 'application/json',
                        'Connection': 'keep-alive'}
        self.last_ob_upd = None
        self.last_candle_upd = None
        self.telegram = Telegram()
        self.balance = self.get_http_balance()
        self.orderbook = {}
        self.instrument = self.get_instrument(self.symbol)
        self.position = self.get_http_position()
        self.print(f"Position: {self.position}")
        self.fee_maker = 0.0002
        self.fee_taker = 0.0005
        self.cancel_all_orders()
        self.orders = self._get_all_orders()
        self.restart_ws = False
        self.order_loop = uvloop.new_event_loop()
        self.timeframes = {
            'second': 0,
            'short': int(settings['SHORT_TIMEFRAME']),
            'medium': int(settings['MEDIUM_TIMEFRAME']),
            'long': int(settings['LONG_TIMEFRAME']),
            'global': int(settings['GLOBAL_TIMEFRAME'])
        }
        self.frame_map = {
            int(self.timeframes['short']): 'short',
            int(self.timeframes['medium']): 'medium',
            int(self.timeframes['long']): 'long',
            int(self.timeframes['global']): 'global',
        }
        self.request_ids = dict()
        self.local_candles = {'second': [0, 0, 0, 0, 0, 0, 0, 0, 0],
                              'short': [0, 0, 0, 0, 0, 0, 0, 0, 0],
                              'medium': [0, 0, 0, 0, 0, 0, 0, 0, 0],
                              'long': [0, 0, 0, 0, 0, 0, 0, 0, 0],
                              'global': [0, 0, 0, 0, 0, 0, 0, 0, 0]}
        self.last_candles_ts = {'second': int(time.time()),
                                'short': int(time.time()),
                                'medium': int(time.time()),
                                'long': int(time.time()),
                                'global': int(time.time())}
        self.last_candles = {'second': self.local_candles['second'].copy(),
                             'short': self.local_candles['short'].copy(),
                             'medium': self.local_candles['medium'].copy(),
                             'long': self.local_candles['long'].copy(),
                             'global': self.local_candles['global'].copy()}
        self.local_candle = self.local_candles['second']
        self.last_candle = self.last_candles['second']
        self.first_count_done = False
        self.last_candle_ts = time.time()
        self.pings = []
        self.candles = []
        self.last_candle_update = {'second': int(time.time() * 1000),
                                   'short': int(time.time() * 1000),
                                   'medium': int(time.time() * 1000),
                                   'long': int(time.time() * 1000),
                                   'global': int(time.time() * 1000)}
        self._last_ghost_check_mono = time.monotonic()
        self._last_closed_1s_candle_ts = 0  # ms; prevents closing same candle twice / mid-second
        # Same for trade-built 3m/15m/1H (close 4ms after period boundary)
        self._last_closed_candle_ts = {'short': 0, 'medium': 0, 'long': 0}
        # Period lengths in ms: 3m, 15m, 1H (built from trades; 1D from WS only)
        self._trade_period_ms = {
            'short': int(self.timeframes['short']) * 60 * 1000,
            'medium': int(self.timeframes['medium']) * 60 * 1000,
            'long': int(self.timeframes['long']) * 60 * 1000,
        }
        # Open price from candle stream for period init (period_ts_ms -> open). Trades build from period start.
        self._candle_open_cache = {'short': None, 'medium': None, 'long': None}  # (period_ts_ms, open_price)
        # Track if bucket was started with cached open (period from start). If not, skip passing to prediction.
        self._bucket_init_had_cache = {'short': False, 'medium': False, 'long': False}
        # First trade ts (ms) per bucket - to ensure we didn't join mid-period (incomplete volume).
        self._bucket_first_trade_ts = {'short': 0, 'medium': 0, 'long': 0}
        # Max ms from period start for "complete" candle (first trade arrived early enough).
        self._bucket_complete_threshold_ms = 5000  # 5 sec
        # --- Streaming aggregation state (SHORT -> MEDIUM/LONG/GLOBAL) ---
        # We receive closed SHORT_TIMEFRAME candles from WS and build higher timeframes from them.
        # Each state tracks one in-progress aggregated candle bucket.
        self.all_positions = {}
        self._agg_states = {'medium': None, 'long': None, 'global': None}
        self.data_fetcher = DataFetcher(self, self.symbol, 0)
        self.rate_limit = 0
        self.print(f"OKXClient initialization completed")

    @staticmethod
    def get_client_id() -> int:
        return random.randint(1, 999999999999999999999)

    def unpack_prediction(self, prediction):
        message = f"\nPrediction: {prediction.timestamp}\n"
        message += f"Current price: {prediction.current_price}\n"
        message += f"Volatility score long: {prediction.volatility_score_long}\n"
        message += f"Volatility score short: {prediction.volatility_score_short}\n"
        message += f"Volatility score medium: {prediction.volatility_score_medium}\n"
        message += f"Volatility score global: {prediction.volatility_score_global}\n"
        message += f"Trend strength long: {prediction.trend_strength_long}\n"
        message += f"Trend strength short: {prediction.trend_strength_short}\n"
        message += f"Trend strength medium: {prediction.trend_strength_medium}\n"
        message += f"Trend strength global: {prediction.trend_strength_global}\n"
        message += f"Resistance long: {prediction.resistance_long}\n"
        message += f"Resistance short: {prediction.resistance_short}\n"
        message += f"Resistance medium: {prediction.resistance_medium}\n"
        message += f"Resistance global: {prediction.resistance_global}\n"
        message += f"Support long: {prediction.support_long}\n"
        message += f"Support short: {prediction.support_short}\n"
        message += f"Support medium: {prediction.support_medium}\n"
        message += f"Support global: {prediction.support_global}\n"
        message += f"BB upper long: {prediction.bb_upper_long}\n"
        message += f"BB upper short: {prediction.bb_upper_short}\n"
        message += f"BB upper medium: {prediction.bb_upper_medium}\n"
        message += f"BB upper global: {prediction.bb_upper_global}\n"
        message += f"BB lower long: {prediction.bb_lower_long}\n"
        message += f"BB lower short: {prediction.bb_lower_short}\n"
        message += f"BB lower medium: {prediction.bb_lower_medium}\n"
        message += f"BB lower global: {prediction.bb_lower_global}\n"
        message += f"ATR long: {prediction.atr_long}\n"
        message += f"ATR short: {prediction.atr_short}\n"
        message += f"ATR medium: {prediction.atr_medium}\n"
        message += f"ATR global: {prediction.atr_global}\n\n"
        return message

    def get_and_update_candle_gaps(self):
        gaps = []
        for i in range(len(self.candles_df) - 1):
            if self.candles_df.index[i + 1] - self.candles_df.index[i] > pd.Timedelta(seconds=1):
                gaps.append(self.candles_df.index[i + 1])
        return gaps

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2026-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    @try_exc_async
    async def _login(self, ws):
        request_path = '/users/self/verify'
        timestamp = str(int(round(time.time())))
        signature = self.signature(timestamp, 'GET', request_path, None)
        msg = {"op": "login",
               "args": [{
                   "apiKey": self.api_key,
                   "passphrase": self.api_passphrase,
                   "timestamp": timestamp,
                   "sign": signature
               }]}
        await ws.send_json(msg)

    @try_exc_regular
    def signature(self, timestamp, method, request_path, body):
        if str(body) == '{}' or str(body) == 'None':
            body = ''
        message = str(timestamp) + str.upper(method) + request_path + str(body)
        mac = hmac.new(bytes(self.api_secret, encoding='utf8'), bytes(message, encoding='utf-8'), digestmod='sha256')
        signature = mac.digest()
        return base64.b64encode(signature).decode('UTF-8')

    @try_exc_regular
    def get_private_headers(self, method, way, body=None):
        timestamp = self.get_timestamp()
        signature = self.signature(timestamp, method, way, body)
        headers = {'OK-ACCESS-KEY': self.api_key,
                   'OK-ACCESS-SIGN': signature,
                   'OK-ACCESS-TIMESTAMP': timestamp,
                   'OK-ACCESS-PASSPHRASE': self.api_passphrase}
        headers.update(self.headers)
        return headers

    @try_exc_regular
    def get_last_web_order(self, side: OrderType):
        min_price = float('inf')
        max_price = float('-inf')
        position_expand = 0
        for order in self.orders.values():
            if order['side'] == side:
                position_expand += order['expect_amount_coin']
                if side == OrderType.BID:
                    if order['expect_price'] < min_price:
                        min_price = order['expect_price']
                else:
                    if order['expect_price'] > max_price:
                        max_price = order['expect_price']
        price = min_price if side == OrderType.BID else max_price
        return price, position_expand

    @staticmethod
    @try_exc_regular
    def get_timestamp():
        now = datetime.datetime.now(datetime.timezone.utc)
        return now.isoformat("T", "milliseconds").split('+')[0] + 'Z'

    @try_exc_regular
    def request_instruments(self):
        success = False
        way = f'/api/v5/public/instruments?instType=SWAP'
        while not success:
            try:
                resp = requests.get(url=self.BASE_URL + way, headers=self.headers).json()
                success = True
            except Exception as e:
                self.print(f"error getting instruments: {e}")
                time.sleep(0.1)
        return resp['data']
    
    @try_exc_regular
    def get_http_balance(self):
        way = '/api/v5/account/balance?ccy=USDT'
        headers = self.get_private_headers('GET', way)
        headers.update(self.headers)
        success = False
        while not success:
            try:
                resp = requests.get(url=self.BASE_URL + way, headers=headers).json()
                success = True
            except Exception as e:
                self.print(f"error getting balance: {e}")
                time.sleep(0.1)
        if resp.get('code') == '0':
            self.print(f"get_http_balance: {resp}")
            return  {'free': float(resp['data'][0]['details'][0]['availBal']),
                    'total': float(resp['data'][0]['details'][0]['eq']),
                    'timestamp': round(datetime.datetime.now(datetime.timezone.utc).timestamp())}

    @try_exc_regular
    def get_orderbook(self):
        return self.orderbook

    @try_exc_regular
    def get_orderbook_http(self):
        way = f'/api/v5/market/books?instId={self.instrument["instrument_id"]}&sz=10'
        success = False
        while not success:
            try:
                resp = requests.get(url=self.BASE_URL + way, headers=self.headers).json()
                success = True
            except Exception as e:
                self.print(e)
        orderbook = resp['data'][0]
        contract = self.instrument['contract_value']
        new_asks = [[float(ask[0]), float(ask[1]) * contract] for ask in orderbook['asks']]
        new_bids = [[float(bid[0]), float(bid[1]) * contract] for bid in orderbook['bids']]
        orderbook['asks'] = new_asks
        orderbook['bids'] = new_bids
        orderbook['timestamp'] = int(orderbook['ts'])
        return orderbook

    @try_exc_regular
    def get_instrument(self, symbol):
        resp = self.request_instruments()
        for instrument in resp:
            if instrument['ctValCcy'] == symbol and instrument['settleCcy'] == 'USDT':
                contract_value = float(instrument['ctVal'])
                if instrument['ctType'] == 'linear':
                    contract_value = 1 / contract_value
                step_size = float(instrument['lotSz']) / contract_value
                min_size = float(instrument['minSz']) / contract_value
                quantity_precision = len(str(step_size).split('.')[1]) if '.' in str(step_size) else 1
                price_precision = self.get_price_precision(float(instrument['tickSz']))
                self.print(f"Instrument: {instrument['instId']}")
                return {'instrument_id': instrument['instId'],
                        'coin': instrument['ctValCcy'],
                        'state': instrument['state'],
                        'settleCcy': instrument['settleCcy'],
                        'tick_size': float(instrument['tickSz']),
                        'step_size': step_size,
                        'contract_value': contract_value,
                        'quantity_precision': quantity_precision,
                        'min_size': min_size,
                        'price_precision': price_precision}

    @try_exc_regular
    def get_http_position(self):
        way = '/api/v5/account/positions'
        headers = self.get_private_headers('GET', way)
        resp = requests.get(url=self.BASE_URL + way, headers=headers).json()
        if resp['code'] == '0':
            # self.print(f"get_http_position: {resp}")
            for pos in resp['data']:
                if self.symbol in pos['instId']:
                    side = 'LONG' if float(pos['pos']) > 0 else 'SHORT'
                    amount_usd = float(pos['notionalUsd'])
                    amount = amount_usd / float(pos['markPx'])
                    entry_px = float(pos['avgPx'])
                    if side == 'SHORT':
                        amount_usd = -float(pos['notionalUsd'])
                        amount = -amount
                        pnl = amount * (entry_px - float(pos['markPx']))
                    if side == 'LONG':
                        pnl = amount * (float(pos['markPx']) - entry_px)
                    position = {'side': side,
                                'amount_usd': amount_usd,
                                'amount': self.fit_size(amount),
                                'entry_price': entry_px,
                                'pnl': pnl,
                                'timestamp': int(time.time() * 1000),
                                'last_entry_price': 0,
                                'last_timestamp': 0,
                                'top_pnl': 0,
                                'last_change_time': int(pos['uTime'])} #MILLISECONDS
                    return position
            return {'side': 'NONE',
                    'amount_usd': 0,
                    'amount': 0,
                    'entry_price': 0,
                    'pnl': 0,
                    'timestamp': 0,
                    'last_entry_price': 0,
                    'last_timestamp': 0,
                    'top_pnl': 0,
                    'last_change_time': 0} #MILLISECONDS
        else:
            self.print(f"get_http_position error: {resp}")
            return {}

    @try_exc_regular
    def get_position(self):
        return self.position['amount']

    @try_exc_regular
    def get_fee(self):
        return self.fee
    
    @try_exc_regular
    def get_tick_size(self):
        return self.instrument['tick_size']
    
    @try_exc_regular
    def get_min_size(self):
        return self.instrument['min_size']
    
    @try_exc_regular
    def get_balance(self):
        return self.balance['total']

    @try_exc_regular
    def get_balance_btc(self):
        btc_price = self.get_current_price()
        return self.balance['total'] / btc_price
    
    @try_exc_regular
    def get_current_price(self):
        ob = self.get_orderbook()
        return (ob['bids'][0][0] + ob['asks'][0][0]) / 2

    @try_exc_regular
    def fit_price(self, price):
        tick_size = self.instrument['tick_size']
        price_precision = self.instrument['price_precision']
        rounded_price = round(price / tick_size) * tick_size
        price = round(rounded_price, price_precision)
        return price

    @try_exc_regular
    def fit_size(self, size):
        quantity_precision = self.instrument['quantity_precision']
        step_size = self.instrument['step_size']
        precised_amount = int(size / step_size) * step_size
        amount = round(precised_amount, quantity_precision)
        return amount

    @staticmethod
    @try_exc_regular
    def get_price_precision(tick_size):
        if '.' in str(tick_size):
            price_precision = len(str(tick_size).split('.')[1])
        elif '-' in str(tick_size):
            price_precision = int(str(tick_size).split('-')[1])
        else:
            price_precision = 0
        return price_precision

    @try_exc_async
    async def _run_ws_loop(self, connection_type, loop, endpoint):
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(endpoint) as ws:
                if connection_type == 'candles':
                    await loop.create_task(self._subscribe_candles(ws))
                    # self.candles = self._candles_request([], '1s', int((time.time() - 200) * 1000))
                elif connection_type == 'orderbook':
                    await loop.create_task(self._subscribe_orderbook(ws))
                elif connection_type == 'trades':
                    await loop.create_task(self._subscribe_public_trades(ws))
                else:
                    await loop.create_task(self._login(ws))
                    await asyncio.sleep(0.3)
                    self.database = Database(self.symbol)
                    self._ws_private = ws
                    await loop.create_task(self._subscribe_account(ws))
                    await loop.create_task(self._subscribe_positions(ws))
                    await loop.create_task(self._subscribe_orders(ws))
                    await asyncio.sleep(0.3)
                loop.create_task(self._ping(ws, loop, None))
                async for msg in ws:
                    await self.process_ws_msg(msg, loop)
                await ws.close()
        if connection_type == 'private':
            self.database.close()

    @try_exc_async
    async def process_ws_msg(self, msg: aiohttp.WSMessage, loop):
        obj = json.loads(msg.data)
        if obj.get('event'):
            if obj['event'] == 'error':
                self.print(f"Subscription error: {obj}")
                return
        elif obj.get('arg'):
            channel = obj['arg']['channel']
            if channel.startswith('candle'):
                await self._update_candles(obj, loop)
            elif channel == 'orders':
                await self._update_orders(obj, loop)
            elif channel == 'account':
                await self._update_account(obj)
            elif channel == 'bbo-tbt':
                await self._update_orderbook(obj)
            elif channel == 'positions':
                await self._update_positions(obj)
            elif channel == 'trades':
                await self._update_public_trades(obj)
    
    @try_exc_async
    async def _update_new_candle(self, loop):
        while True:
            await asyncio.sleep(0.001)
            await self._check_for_new_candle_end(loop)

    # @try_exc_async
    # async def _check_for_new_candle_end(self, loop):
    #     time_now_ms = time.time()
    #     time_now = int(time_now_ms)
    #     if time_now_ms > self.last_candle_ts + 1.003:
    #         # self.print(f"\nLOCAL candle ts: {time_now}")
    #         # self.print(f"Last candle ts: {self.last_candle_ts}")
    #         self.last_candle_ts = time_now
    #         # self.print(f"\nLOCAL candle {self.local_candle[0]}:")
    #         # self.print(f"open: {self.local_candle[1]}")
    #         # self.print(f"close: {self.local_candle[4]}")
    #         # self.print(f"high: {self.local_candle[2]}")
    #         # self.print(f"low: {self.local_candle[3]}")
    #         # self.print(f"volume: {self.local_candle[5]}")
    #         # self.print(f"volume_coin: {self.local_candle[6]}")
    #         # self.print(f"volume_usd: {self.local_candle[7]}\n")
    #         # self.print(f"new candle last update: {time_now_ms}")
    #         # for key, value in self.local_candle.items():
    #         #     self.print(f"{key}: {value}")
    #         # self.print(f"\n")
    #         # candle_to_count = Candle(new_candle)
    #         self.last_candle = self.local_candle.copy()
    #         candle_to_count = Candle(self.local_candle)
    #         self.candles.append(candle_to_count)
    #         self.local_candle = [time_now * 1000,
    #                             self.local_candle[4],
    #                             self.local_candle[4],
    #                             self.local_candle[4],
    #                             self.local_candle[4],
    #                             0,
    #                             0,
    #                             0
    #                             ]
    #         if self.bot and self.local_candle[1] != 0:
    #             await loop.create_task(self.bot.count_order_web(candle_to_count))
    #             await asyncio.sleep(0)


            # self.candles.insert(0, Candle(self.local_candle))
    # @try_exc_async
    # async def _update_public_trades_np(self, obj):
    #     trades = obj.get('data')
    #     if not trades:
    #         return

    #     trade_count = len(trades)
    #     contract_value = self.instrument['contract_value'] or self.get_contract_value()

    #     px_array = np.fromiter((float(trade['px']) for trade in trades),
    #                            dtype=np.float64,
    #                            count=trade_count)
    #     if px_array.size == 0:
    #         return
    #     sz_array = np.fromiter((float(trade['sz']) for trade in trades),
    #                            dtype=np.float64,
    #                            count=trade_count)

    #     last_trade = trades[-1]
    #     self.last_trade_ping_np = time.time() - float(last_trade['ts']) / 1000

    #     if self.local_candle_np[5] == 0:
    #         first_price = float(trades[0]['px'])
    #         self.local_candle_np[1] = first_price
    #         self.local_candle_np[2] = first_price
    #         self.local_candle_np[3] = first_price

    #     sz_coin_array = sz_array / contract_value
    #     sz_usd_array = sz_coin_array * px_array

    #     self.local_candle_np[5] += float(sz_array.sum())
    #     self.local_candle_np[6] += float(sz_coin_array.sum())
    #     self.local_candle_np[7] += float(sz_usd_array.sum())
    #     self.local_candle_np[4] = float(px_array[-1])
    #     self.local_candle_np[8] += trade_count

    #     px_max = float(px_array.max())
    #     if px_max > self.local_candle_np[2]:
    #         self.local_candle_np[2] = px_max
    #     px_min = float(px_array.min())
    #     if px_min < self.local_candle_np[3]:
    #         self.local_candle_np[3] = px_min
    # @try_exc_async
    # async def _update_public_trades(self, obj, contract_value, local_candle):
    #     # self.pings.append(time.time() - float(obj['data'][0]['ts']) / 1000)
    #     sz = float(obj['data'][0]['sz'])
    #     px = float(obj['data'][0]['px'])
    #     sz_coin = sz / contract_value
    #     if local_candle[5] == 0:
    #         local_candle[1] = px
    #         local_candle[2] = px
    #         local_candle[3] = px
    #     else:
    #         local_candle[2] = max(px, local_candle[2])
    #         local_candle[3] = min(px, local_candle[3])
    #     local_candle[4] = px
    #     local_candle[5] += sz
    #     local_candle[6] += sz_coin
    #     local_candle[7] += sz_coin * px
    #     local_candle[8] += 1
    #     # self.print(f"Avg. ping: {sum(self.pings) / len(self.pings)}")
    #     if len(obj['data']) > 1: # TODO: remove this
    #         self.telegram.async_send_message(f"Trades count more than 1: {len(obj['data'])}", TG_Groups.Alerts)
    #     return local_candle

    async def _maybe_close_1s_candle_by_time(self):
        """Close 1s candle when current time is 4ms+ into a new second (handles no-trade seconds)."""
        if self.local_candle[0] == 0:
            return
        candle_ts = int(self.local_candle[0])
        if candle_ts == self._last_closed_1s_candle_ts:
            return
        now_ms = int(time.time() * 1000)
        now_sec = now_ms // 1000
        now_ms_in_sec = now_ms % 1000
        candle_sec = candle_ts // 1000
        if now_sec <= candle_sec or now_ms_in_sec < 4:
            return
        # self.print(f"LOCAL candle closed via OB: {datetime.datetime.fromtimestamp(int(self.local_candle[0]) / 1000).isoformat()}")
        last_close = self.local_candle[4]
        if self.local_candle[5] > 0:
            candle_obj = Candle([
                self.local_candle[0],
                self.local_candle[1],
                self.local_candle[2],
                self.local_candle[3],
                self.local_candle[4],
                self.local_candle[5],
                self.local_candle[6],
            ])
            if self.bot and self.bot.ready:
                if not self.first_count_done:
                    await self.bot.count_order_web()
                    self.first_count_done = True
                await self.bot.manage_stop_loss(candle_obj.close)
                if self.bot.prediction:
                    self.bot.simulator.simulate_single_candle(candle_obj, prediction=self.bot.prediction)
            self.last_candle_update['second'] = now_ms
        self._last_closed_1s_candle_ts = candle_ts
        self.local_candle[0] = now_sec * 1000
        self.local_candle[1] = last_close
        self.local_candle[2] = last_close
        self.local_candle[3] = last_close
        self.local_candle[4] = last_close
        self.local_candle[5] = 0
        self.local_candle[6] = 0

    @try_exc_async
    async def _maybe_close_trade_built_candles_by_time(self):
        """Close 3m/15m/1H candles from trades when current time is 4ms+ into new period (no-trade period)."""
        now_ms = int(time.time() * 1000)
        for frame_name in ('short', 'medium', 'long'):
            lc = self.local_candles[frame_name]
            if lc[0] == 0:
                continue
            if lc[0] == self._last_closed_candle_ts[frame_name]:
                continue
            period_ms = self._trade_period_ms[frame_name]
            candle_sec = lc[0] // 1000
            now_sec = now_ms // 1000
            now_ms_in_period = (now_ms % period_ms)
            candle_period_idx = lc[0] // period_ms
            now_period_idx = now_ms // period_ms
            if now_period_idx <= candle_period_idx or now_ms_in_period < 4:
                continue
            first_ts = self._bucket_first_trade_ts.get(frame_name, 0)
            joined_early = (first_ts - lc[0]) < self._bucket_complete_threshold_ms if first_ts else False
            if lc[5] > 0 and self._bucket_init_had_cache[frame_name] and joined_early:
                candle_obj = Candle([lc[0], lc[1], lc[2], lc[3], lc[4], lc[5], lc[6]])
                await self._process_closed_trade_candle(frame_name, candle_obj)
            elif lc[5] > 0 and (not self._bucket_init_had_cache[frame_name] or not joined_early):
                self.print(f"[SKIP] LOCAL {frame_name} candle incomplete (by time): had_cache={self._bucket_init_had_cache[frame_name]}, joined_early={joined_early}")
            self._last_closed_candle_ts[frame_name] = lc[0]
            period_start_ms = (now_period_idx * period_ms)
            self._bucket_first_trade_ts[frame_name] = 0  # Will be set when first trade arrives
            cached = self._candle_open_cache.get(frame_name)
            self._bucket_init_had_cache[frame_name] = bool(cached and cached[0] == period_start_ms)
            last_close = lc[4]
            open_px = self._get_period_open(frame_name, period_start_ms, last_close)
            lc[0] = period_start_ms
            lc[1] = open_px
            lc[2] = open_px
            lc[3] = open_px
            lc[4] = open_px
            lc[5] = 0
            lc[6] = 0

    @try_exc_async
    async def _process_closed_trade_candle(self, frame_name: str, candle_obj: Candle):
        """Feed closed 3m/15m/1H candle to prediction_module and trigger count_order_web for short."""
        if not self.bot or not getattr(self.bot, 'prediction_module', None):
            return
        self.bot.prediction_module.extend_dataframe_with_candle(candle_obj, frame=frame_name)
        self.last_candle_update[frame_name] = int(candle_obj.timestamp)
        if self.bot.ready:
            self.print(f"Counting order web for {frame_name} using LOCAL closed candle")
            await self.bot.count_order_web()
        if frame_name == 'short':
            self.bot.append_candle_to_csv(candle_obj)
            self.candles.append(candle_obj)
        if frame_name == 'short' and self.symbol == 'BTC':
            balance = self.get_balance()
            asyncio.create_task(
                self.telegram.balances_and_positions_message(self.all_positions, balance)
            )

    def _get_period_open(self, frame_name: str, period_start_ms: int, fallback: float) -> float:
        """Open for period: from candle stream if available, else fallback (prev close or first trade)."""
        cached = self._candle_open_cache.get(frame_name)
        if cached and cached[0] == period_start_ms:
            return cached[1]
        return fallback

    def _update_and_maybe_close_trade_built_candle(self, frame_name: str, px: float, sz_coin: float, sz_usd: float, ts_ms: float) -> Candle | None:
        """Update 3m/15m/1H bucket with trade; close when 4ms+ into new period. Returns closed Candle or None.
        Bucket is initialized with open from candle stream (period start) when available."""
        lc = self.local_candles[frame_name]
        period_ms = self._trade_period_ms[frame_name]
        trade_period_idx = int(ts_ms) // period_ms
        trade_ms_in_period = int(ts_ms) % period_ms
        period_start_ms = trade_period_idx * period_ms

        if lc[0] == 0:
            lc[0] = period_start_ms
            self._bucket_first_trade_ts[frame_name] = ts_ms
            cached = self._candle_open_cache.get(frame_name)
            had_cache = bool(cached and cached[0] == period_start_ms)
            self._bucket_init_had_cache[frame_name] = had_cache
            open_px = self._get_period_open(frame_name, period_start_ms, px)
            lc[1] = open_px
            lc[2] = max(open_px, px)
            lc[3] = min(open_px, px)
            lc[4] = px
            lc[5] = sz_coin
            lc[6] = sz_usd
            return None
        candle_period_idx = lc[0] // period_ms

        # Close when trade is 4ms+ into a new period (same logic as 1s)
        if candle_period_idx > 0 and trade_period_idx > candle_period_idx and trade_ms_in_period >= 4:
            # self.print(f"LOCAL candle closed: {datetime.datetime.fromtimestamp(int(lc[0]) / 1000).isoformat()}")
            # self.print(f"Open: {lc[1]}")
            # self.print(f"High: {lc[2]}")
            # self.print(f"Low: {lc[3]}")
            # self.print(f"Close: {lc[4]}")  
            # self.print(f"Volume coin: {lc[5]}")
            # self.print(f"Volume usd: {lc[6]}\n\n")
            closed = None
            first_ts = self._bucket_first_trade_ts.get(frame_name, 0)
            joined_early = (first_ts - lc[0]) < self._bucket_complete_threshold_ms if first_ts else False
            if lc[5] > 0 and self._bucket_init_had_cache[frame_name] and joined_early:
                closed = Candle([lc[0], lc[1], lc[2], lc[3], lc[4], lc[5], lc[6]])
            elif lc[5] > 0 and (not self._bucket_init_had_cache[frame_name] or not joined_early):
                self.print(f"[SKIP] LOCAL {frame_name} candle incomplete: had_cache={self._bucket_init_had_cache[frame_name]}, joined_early={joined_early}")
            self._last_closed_candle_ts[frame_name] = lc[0]
            last_close = lc[4]
            lc[0] = period_start_ms
            self._bucket_first_trade_ts[frame_name] = ts_ms
            cached = self._candle_open_cache.get(frame_name)
            self._bucket_init_had_cache[frame_name] = bool(cached and cached[0] == period_start_ms)
            open_px = self._get_period_open(frame_name, period_start_ms, last_close)
            lc[1] = open_px
            lc[2] = max(open_px, px)
            lc[3] = min(open_px, px)
            lc[4] = px
            lc[5] = sz_coin
            lc[6] = sz_usd
            return closed

        # Normal OHLCV update
        if lc[5] == 0:
            self._bucket_first_trade_ts[frame_name] = ts_ms  # First trade for this bucket
            open_px = self._get_period_open(frame_name, lc[0], px)
            lc[1] = open_px
            lc[2] = max(open_px, px)
            lc[3] = min(open_px, px)
        else:
            if px > lc[2]:
                lc[2] = px
            if px < lc[3]:
                lc[3] = px
        lc[5] += sz_coin
        lc[6] += sz_usd
        lc[4] = px
        return None

    @try_exc_async
    async def _update_public_trades(self, obj):
        contract_value = self.get_contract_value()
        for trade in obj['data']:
            px = float(trade['px'])
            sz_coin = float(trade['sz']) / contract_value
            sz_usd = sz_coin * px
            ts_ms = float(trade.get('ts', time.time() * 1000))
            trade_sec = int(ts_ms / 1000)
            trade_ms_in_sec = int(ts_ms) % 1000

            # --- 3m/15m/1H: build from trades, close 4ms after period boundary ---
            for frame_name in ('short', 'medium', 'long'):
                closed = self._update_and_maybe_close_trade_built_candle(frame_name, px, sz_coin, sz_usd, ts_ms)
                if closed and self.bot and getattr(self.bot, 'prediction_module', None):
                    await self._process_closed_trade_candle(frame_name, closed)

            # --- 1s: same logic ---
            if self.local_candle[0] == 0:
                self.local_candle[0] = trade_sec * 1000
            candle_start_sec = int(self.local_candle[0] / 1000)

            # Close 1s candle when trade is 4ms+ into a new second
            if candle_start_sec > 0 and trade_sec > candle_start_sec and trade_ms_in_sec >= 4:
                if self.local_candle[5] > 0:
                    candle_obj = Candle([
                        self.local_candle[0],
                        self.local_candle[1],
                        self.local_candle[2],
                        self.local_candle[3],
                        self.local_candle[4],
                        self.local_candle[5],
                        self.local_candle[6],
                    ])
                    if self.bot and self.bot.ready:
                        if not self.first_count_done:
                            await self.bot.count_order_web()
                            self.first_count_done = True
                        await self.bot.manage_stop_loss(candle_obj.close)
                        if self.bot.prediction:
                            self.bot.simulator.simulate_single_candle(candle_obj, prediction=self.bot.prediction)
                    self.last_candle_update['second'] = int(ts_ms)

                self._last_closed_1s_candle_ts = int(self.local_candle[0])
                # Reset for new second
                self.local_candle[0] = trade_sec * 1000
                self.local_candle[1] = px
                self.local_candle[2] = px
                self.local_candle[3] = px
                self.local_candle[4] = px
                self.local_candle[5] = sz_coin
                self.local_candle[6] = sz_usd
                continue

            # Normal OHLCV update
            if self.local_candle[5] == 0:
                self.local_candle[1] = px
                self.local_candle[2] = px
                self.local_candle[3] = px
            else:
                if px > self.local_candle[2]:
                    self.local_candle[2] = px
                if px < self.local_candle[3]:
                    self.local_candle[3] = px
            self.local_candle[5] += sz_coin
            self.local_candle[6] += sz_usd
            self.local_candle[4] = px

    @try_exc_async
    async def _update_orderbook(self, obj):
        await self._maybe_close_1s_candle_by_time()
        await self._maybe_close_trade_built_candles_by_time()
        orderbook = obj['data'][0]
        # ts_ms = time.time()
        # if self.orderbook and ts_ms - self.orderbook['ts_ms'] > 0.5:
        #     loop.create_task(self.telegram.async_send_message(f"OB update pause: {ts_ms - self.orderbook['ts_ms']} sec", TG_Groups.Alerts))
        #     await asyncio.sleep(0)
        # ts_ob = float(orderbook['ts']) / 1000
        # self.print(f"orderbook ping: {ts_ms - ts_ob}")
        # last_ask = self.orderbook.get('asks', [[None]])[0][0]
        # last_bid = self.orderbook.get('bids', [[None]])[0][0]
        # self.print(f"update orderbook ping, sec: {ts_ms - ts_ob}")
        orderbook = {'asks': [[float(orderbook['asks'][0][0]), orderbook['asks'][0][1]]],
                    'bids': [[float(orderbook['bids'][0][0]), orderbook['bids'][0][1]]]}
        # new_candle = self._update_new_candle(orderbook, new_candle)
        # self.print(f"ask: {self.orderbook['asks'][0][0]}")
        # self.print(f"bid: {self.orderbook['bids'][0][0]}")
        # self.print(f"ping: {ts_ms - ts_ob}\n")
        if self.bot and self.bot.trend_regime:
            # if last_ask != self.orderbook['asks'][0][0] or last_bid != self.orderbook['bids'][0][0]:
            await self.bot.check_for_triggers(orderbook)
        self.orderbook = orderbook
        

    # Normalize timestamps to milliseconds to avoid type issues (e.g., pd.Timestamp)
    @staticmethod
    def _to_ms(ts):
        if isinstance(ts, pd.Timestamp):
            return int(ts.timestamp() * 1000)
        try:
            return int(float(ts))
        except Exception:
            return int(pd.to_datetime(ts).timestamp() * 1000)

    @staticmethod
    def create_alert_message(candle, local_candle):
        alert_message = f"\nCandles do not match\nwebsocket | local:"
        alert_message += f"\n{candle[0]} | {local_candle[0]}"
        alert_message += f"\n{candle[1]} | {local_candle[1]}"
        alert_message += f"\n{candle[2]} | {local_candle[2]}"
        alert_message += f"\n{candle[3]} | {local_candle[3]}"
        alert_message += f"\n{candle[4]} | {local_candle[4]}"
        alert_message += f"\n{round(float(candle[5]), 2)} | {round(local_candle[5], 2)}"
        alert_message += f"\n{round(float(candle[6]), 2)} | {round(local_candle[6], 2)}"
        alert_message += f"\nUpdates, num: {local_candle[8]}"
        # alert_message += f"\nAvg ping: {self.avg_ping}"
        return alert_message

    @staticmethod
    def get_timeframe_from_channel(channel):
        channel.split('candle')[1]

    @try_exc_async
    async def _update_candles(self, obj, loop):
        # last_ts = self.candles[0].timestamp
        # time_start = time.time()
        if not obj['data']:
            # self.print(f"No data in update_candles {obj=}")
            return
        def _tf_to_minutes(tf: str) -> int | None:
            try:
                if tf.endswith('m'):
                    return int(tf[:-1])
                if tf.endswith('H'):
                    return int(tf[:-1]) * 60
                if tf.endswith('D'):
                    return int(tf[:-1]) * 1440
            except Exception:
                return None
            return None

        def _get_timeframe_name(tf_minutes: int = None) -> str:
            if tf_minutes == self.timeframes['global']:
                return 'global'
            if tf_minutes == self.timeframes['short']:
                return 'short'
            elif tf_minutes == self.timeframes['medium']:
                return 'medium'
            elif tf_minutes == self.timeframes['long']:
                return 'long'
            return 'second'

        arg = obj.get('arg') or {}
        channel = arg.get('channel', '')
        for candle in obj.get('data', []):
            timeframe_str = channel.split('candle')[1]  # e.g. '1s', '3m'
            tf_min = _tf_to_minutes(timeframe_str)
            tfn = _get_timeframe_name(tf_min)
            # Store open from candle stream for trade-built init (period start = correct open)
            if tfn in self._candle_open_cache:
                self._candle_open_cache[tfn] = (int(candle[0]), float(candle[1]))
            is_closed = str(candle[-1]) == '1'
            if not is_closed:
                continue
            # short/medium/long: we build from trades (4ms close). Skip WS closed - avoid duplicate.
            if tfn in self._candle_open_cache:
                continue
            # OKX: vol[5]=contracts for SWAP; volCcy[6]/volCcyQuote[7] can be inconsistent.
            # Use vol (contracts) and convert like trades: volume_coin = vol/contract_value, volume_usd = volume_coin*close
            cv = self.get_contract_value()
            vol_contracts = float(candle[5])
            vol_coin = vol_contracts / cv
            vol_usd = vol_coin * float(candle[4])
            # if timeframe_str != '1s':
            #     self.print(f"CANDLE closed: {datetime.datetime.fromtimestamp(int(candle[0]) / 1000).isoformat()}")
            #     self.print(f"Open: {candle[1]}")
            #     self.print(f"High: {candle[2]}")
            #     self.print(f"Low: {candle[3]}")
            #     self.print(f"Close: {candle[4]}")  
            #     self.print(f"Volume coin: {vol_coin}")
            #     self.print(f"Volume usd: {vol_usd}\n\n")

            candle_obj = Candle([int(candle[0]), 
                                float(candle[1]), 
                                float(candle[2]), 
                                float(candle[3]), 
                                float(candle[4]), 
                                vol_coin, 
                                vol_usd])
            # message = f"Timesframe: {timeframe_str} Timestamp: {candle_obj.timestamp} Open: {candle_obj.open} High: {candle_obj.high} Low: {candle_obj.low} Close: {candle_obj.close} Volume: {candle_obj.volume_coin}"
            # self.print(message)
            # OKX candle arrays include a "confirm" flag at the end (1 => candle closed).
            # Since we may receive many updates for the *same* candle, only act on close.
            ts_ms = self._to_ms(candle_obj.timestamp)
            tf_minutes = _tf_to_minutes(timeframe_str)
            short_minutes = int(self.timeframes['short'])
            timeframe_name = _get_timeframe_name(tf_minutes)
            # Keep 1s candles out of the SHORT-timeframe queue (we don't accumulate them).
            # Only append closed SHORT candles to this queue (main.py uses it for gap handling).
                # self.print(f"Candle closed (appended): {candle_obj.timestamp} tf={timeframe_str}")
                # self.print(f"Open: {candle_obj.open}")
                # self.print(f"High: {candle_obj.high}")
                # self.print(f"Low: {candle_obj.low}")
                # self.print(f"Close: {candle_obj.close}")
                # self.print(f"Volume coin: {candle_obj.volume_coin}")
                # self.print(f"Volume usd: {candle_obj.volume_usd}")
            # Basic liveness alert
            expected_ms = 1000 if timeframe_str == '1s' else (int(tf_minutes) * 60_000 if tf_minutes else 60_000)
            if is_closed:
                if ts_ms - self.last_candle_update[timeframe_name] > int(expected_ms):
                    loop.create_task(
                        self.telegram.async_send_message(
                            f"Candles pause ({timeframe_str}): {(ts_ms - self.last_candle_update[timeframe_name]) / 1000:.1f} sec",
                            TG_Groups.Alerts
                        )
                    )
            # if timeframe_str == '1s':
            #     # self.print(f"CANDLE closed: {datetime.datetime.fromtimestamp(int(candle[0]) / 1000).isoformat()}")
            #     # self.print(f"Open: {candle_obj.open}")
            #     # self.print(f"High: {candle_obj.high}")
            #     # self.print(f"Low: {candle_obj.low}")
            #     # self.print(f"Close: {candle_obj.close}")
            #     # self.print(f"Volume coin: {candle_obj.volume_coin}")
            #     # self.print(f"Volume usd: {candle_obj.volume_usd}\n\n")
            #     continue
            if self.bot and getattr(self.bot, 'prediction_module', None):
                frame_name = self.frame_map[int(tf_minutes)]
                # self.print(f"Time taken before extend dataframe: {time.time() - time_start}")
                self.bot.prediction_module.extend_dataframe_with_candle(candle_obj, frame=frame_name)
                # self.print(f"Time taken after extend dataframe: {time.time() - time_start}")
                if self.bot.ready:
                    self.print(f"Counting order web for {frame_name} using WS closed candle")
                    await self.bot.count_order_web()
                # self.print(f"Time taken after count order web: {time.time() - time_start}")
                if frame_name == 'short':
                    self.bot.append_candle_to_csv(candle_obj)
            self.last_candle_update[timeframe_name] = ts_ms
            if self.bot and timeframe_str == '3m' and self.symbol == 'BTC':
                balance = self.get_balance()
                loop.create_task(
                    self.telegram.balances_and_positions_message(self.all_positions, balance)
                )
            if is_closed and tf_minutes == short_minutes:
                self.candles.append(candle_obj)
  
    @try_exc_async
    async def _update_positions(self, obj):
        if not obj['data']:
            return
        last_position = self.position.copy()
        for position in obj['data']:
            if position.get('notionalUsd'):
                mark_px = float(position['markPx']) if position.get('markPx') else self.get_current_price()
                if float(position['pos']) > 0:
                    amount_usd = float(position['notionalUsd'])  
                else: 
                    amount_usd = -float(position['notionalUsd'])
                amount = amount_usd / mark_px
                self.all_positions[position['instId']] = {
                    'side': 'LONG' if float(position['pos']) > 0 else 'SHORT',
                    'amount_usd': amount_usd,
                    'amount': self.fit_size(amount),
                    'entry_price': float(position['avgPx']),
                    'mark_px': mark_px,
                }
            if self.symbol in position['instId']:
                if not position.get('notionalUsd'):
                    mark_px = self.get_current_price()
                    # self.print(f"No notionalUsd for {position}")
                    # self.telegram.send_message(f"No notionalUsd for {position}", TG_Groups.MainGroup)
                    self.position = {
                        'side': 'NONE',
                        'amount_usd': 0,
                        'amount': 0,
                        'entry_price': 0,
                        'top_pnl': 0,
                        'mark_px': mark_px,
                        'timestamp': int(time.time() * 1000),
                        'last_entry_price': 0,
                        'last_timestamp': 0,
                        'pnl': 0,
                        'last_change_time': 0} #MILLISECONDS
                    continue
                # Check if orderbook has required keys before accessing
                if float(position['pos']) > 0:
                    real_pnl = (mark_px - float(position['avgPx'])) * amount
                else:
                    real_pnl = (float(position['avgPx']) - mark_px) * abs(amount)
                # self.print(f"{mark_px=} {position['avgPx']=} {real_pnl=} {amount=}")
                self.position = {'side': 'LONG' if float(position['pos']) > 0 else 'SHORT',
                                'amount_usd': amount_usd,
                                'amount': self.fit_size(amount),
                                'entry_price': float(position['avgPx']),
                                'top_pnl': real_pnl if last_position.get('top_pnl', 0) < real_pnl else last_position.get('top_pnl', 0),
                                'mark_px': mark_px,
                                'pnl': real_pnl,
                                'timestamp': int(time.time() * 1000),
                                'last_entry_price': last_position.get('entry_price', 0),
                                'last_timestamp': last_position.get('timestamp', 0),
                                'last_change_time': int(position['uTime'])} #MILLISECONDS

    @try_exc_async
    async def _update_account(self, obj):
        resp = obj['data']
        if len(resp):
            acc_data = resp[0]['details'][0]
            self.balance = {'free': float(acc_data['availBal']),
                            'total': float(acc_data['availBal']) + float(acc_data['frozenBal']),
                            'timestamp': round(datetime.datetime.now(datetime.timezone.utc).timestamp())}
        else:
            self.balance = {'free': 0,
                            'total': 0,
                            'timestamp': round(datetime.datetime.now(datetime.timezone.utc).timestamp())}

    @try_exc_async
    async def _subscribe_account(self, ws):
        msg = {"op": "subscribe",
               "args": [{"channel": "account"}]}
        await ws.send_json(msg)

    @try_exc_async
    async def _subscribe_positions(self, ws):
        if self.symbol == 'BTC':
            msg = {"op": "subscribe",
                "args": [{"channel": "positions",
                            "instType": "ANY",
                        }]
                }
        else:
            market = self.instrument['instrument_id']
            msg = {"op": "subscribe",
                    "args": [{"channel": "positions",
                                "instType": "SWAP",
                                "instFamily": market.split('-SWAP')[0],
                                "instId": market}]}
        await ws.send_json(msg)

    @try_exc_async
    async def _subscribe_orders(self, ws):
        market = self.instrument['instrument_id']
        msg = {"op": "subscribe",
                "args": [{"channel": "orders",
                        "instType": "SWAP",
                        "instFamily": market.split('-SWAP')[0],
                        "instId": market}]}
        await ws.send_json(msg)

    @try_exc_async
    async def _subscribe_candles(self, ws):
        # Subscribe to 3m, 15m, 1H, 1D. Used for: (1) open price at period start (trade-built init),
        # (2) closed candles for prediction. Trades build 3m/15m/1H with 4ms-close for speed.
        inst_id = self.instrument['instrument_id']
        wanted_minutes = {
            # int(self.timeframes['second']),
            int(self.timeframes['short']),
            int(self.timeframes['medium']),
            int(self.timeframes['long']),
            int(self.timeframes['global']),
        }

        channels: list[str] = []
        for minutes in sorted(wanted_minutes):
            tf_suffix = timeframes.get(int(minutes))
            if not tf_suffix:
                self.print(f"Unknown timeframe minutes={minutes}; not subscribing")
                continue
            channels.append(f"candle{tf_suffix}")

        # De-dup channels (e.g. if short == medium by config mistake)
        for ch in dict.fromkeys(channels).keys():
            msg = {"id": self.id_generator(), "op": "subscribe", "args": [{"channel": ch, "instId": inst_id}]}
            await ws.send_json(msg)

    @try_exc_async
    async def _subscribe_public_trades(self, ws):
        msg = {"id": self.id_generator(),
                "op": "subscribe",
                "args": [
                    {
                    "channel": "trades",
                    "instId": self.instrument['instrument_id']
                    }
                ]
                }
        await ws.send_json(msg)

    @try_exc_async
    async def _subscribe_orderbook(self, ws):
        msg = {"op": "subscribe",
                "args": [{"channel": "bbo-tbt",
                        "instId": self.instrument['instrument_id']}]}
        await ws.send_json(msg)

    @try_exc_regular
    def _run_order_loop(self, loop, queue, queue_response):
        # Ensure the provided loop is set in this thread
        while True:
            try:
                loop.run_until_complete(self.orders_processing_loop(loop, queue, queue_response))
            except Exception as e:
                self.print(f"order loop unexpected error: {e}")
                time.sleep(1)

    async def orders_processing_loop(self, loop, queue, queue_response):
        resolver = AsyncResolver()
        connector = aiohttp.TCPConnector(resolver=resolver, 
                                         family=socket.AF_INET,
                                         limit=100,
                                         keepalive_timeout=30,
                                         force_close=False,
                                         enable_cleanup_closed=True,
                                         ssl=False,
                                         ttl_dns_cache=900,  # Cache DNS results for 15 minutes
                                         )
        timeout = aiohttp.ClientTimeout(total=20, connect=10, sock_connect=10, sock_read=15)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as self.async_session:
            async with self.async_session.ws_connect(self.WS_PRV) as ws:
                await loop.create_task(self._login(ws))
                self.orders_ws = ws
                response = await ws.receive()
                response = json.loads(response.data)
                if response.get('event') == 'error':
                    self.print(f"login response orders_loop: {response}")
                ping_task = loop.create_task(self._ping(ws, loop, queue))
                self.print(f"orders_processing_loop started")
                # Ultra-optimized processing loop with ring buffer
                while True:
                    try:
                        task = queue.get_nowait()
                        task_data = task[1]
                        task_type = task[0]
                        if task_type == 'create_order':
                            # Create task immediately for faster processing
                            await self.create_order(
                                task_data['price'], 
                                task_data['size'], 
                                task_data['side'],
                                task_data['client_id'],
                                task_data['reduceOnly'],
                                queue_response, 
                                loop)
                        elif task_type == 'cancel_order':
                            if task_data.get('client_id'):
                                await self.cancel_order(None, task_data['client_id'], ws, queue_response)
                            elif task_data.get('order_id'):
                                await self.cancel_order(task_data['order_id'], None, ws, queue_response)
                            else:
                                self.print(f"cancel_order: no order_id or client_id {task_data=}")
                        elif task_type == 'batch_orders':
                            await self.ws_batch_orders(task_data[1], task_data[0], queue_response, ws)
                        elif task_type == 'batch_orders_modify':
                            # self.print(f"Got {task_data[0]} batch_orders_modify task at: {time.time()}")
                            await self.ws_batch_orders_modify(task_data[1], task_data[0], queue_response, ws)
                        elif task_type == 'batch_orders_cancel':
                            await self.ws_batch_orders_cancel(task_data, ws, queue_response)
                        await asyncio.sleep(self.rate_limit)
                    except:
                        # If restart requested or WebSocket is closed, reconnect
                        if self.restart_ws or ws.closed:
                            self.print(f"restarting order loop ws")
                            # Cancel ping task if running
                            try:
                                ping_task.cancel()
                            except Exception:
                                pass
                            await ws.close()
                            self.restart_ws = False
                            loop.create_task(self.telegram.async_send_message(f"OKX: restarting order loop ws", TG_Groups.Alerts))
                            return
                        await asyncio.sleep(0.0011)
                        continue
                    # try:
                    #     # Guard against using a closed websocket
                    #     if ws.closed:
                    #         raise RuntimeError("Orders WebSocket is closed")
                        
                    # except Exception as e:
                    #     # If sending fails (e.g., closing transport), requeue task and reconnect
                    #     self.print(f"orders_processing_loop send failed, scheduling reconnect: {e}")
                    #     try:
                    #         queue.put_nowait(task)
                    #     except Exception:
                    #         pass
                    #     self.restart_ws = True
                    #     # Cancel ping task before closing
                    #     try:
                    #         ping_task.cancel()
                    #     except Exception:
                    #         pass
                    #     try:
                    #         await ws.close()
                    #     except Exception:
                    #         pass
                    #     return

    @try_exc_async
    async def cancel_order(self, order_id, client_id, ws, queue_response):
        if order_id:
            data = {"id": self.id_generator(),
                    "op": "cancel-order",
                    "args": [
                        {"instId": self.instrument['instrument_id'],
                        "ordId": order_id}]}
        elif client_id:
            data = {"id": self.id_generator(),
                    "op": "cancel-order",
                    "args": [
                        {"instId": self.instrument['instrument_id'],
                        "clOrdId": client_id}]}
        try:
            await ws.send_json(data)
            response = await ws.receive()
            response = json.loads(response.data)
        except Exception as e:
            self.print(f"error cancel order: {e}")
            self.restart_ws = True
            return
        if response.get('id'):
            # self.print(f"order cancelled: {response['data']}")
            queue_response.put_nowait({response['id']: response['data']})
        else:
            self.restart_ws = True
            return

    @staticmethod
    @try_exc_regular
    def id_generator(size=2, chars=string.ascii_letters):
        return "".join(random.choice(chars) for _ in range(size))

    @try_exc_async
    async def create_order(self, price, size, side, client_id=None, reduceOnly=False, queue_response=None, loop=None):
        contract_value = self.get_contract_value()
        sz_body = round(size * contract_value, 2)
        side = 'buy' if side == OrderType.BID else 'sell'
        # Pre-build message to avoid repeated dict operations
        local_id = self.id_generator()
        if price == 0:
            msg = {"id": local_id,
                "op": "order",
                "args": [{"side": side,
                        "instId": self.instrument['instrument_id'],
                        "tdMode": "cross",
                        "sz": sz_body,
                        "ordType": "market",
                        'reduceOnly': 'true' if reduceOnly == True else 'false'}]}
        else:   
            msg = {"id": local_id,
                "op": "order",
                "args": [{"side": side,
                            "instId": self.instrument['instrument_id'],
                            "tdMode": "cross",
                            "sz": sz_body,
                            "ordType": "limit",
                            "px": self.convert_order_price_to_string(price),
                            'reduceOnly': 'true' if reduceOnly == True else 'false'}]}
        if client_id:
            msg['args'][0]['clOrdId'] = str(client_id)
        # self.print(f"Sending order {msg}\n")
        try:
            await self.orders_ws.send_json(msg)
            response = await self.orders_ws.receive()
            response = json.loads(response.data)
        except Exception as e:
            self.print(f"error send order: {e}")
            self.restart_ws = True
            return
        if response.get('id'):
            # self.print(f"order sent: {response['data']}")
            if queue_response:
                queue_response.put_nowait({response['id']: response['data']})
            else:
                self.queue_response.put_nowait({response['id']: response['data']})
        else:
            self.restart_ws = True
            return
        if response.get('code') != '0':
            loop.create_task(self.telegram.async_send_message(f"OKX: {response['data']}", TG_Groups.Alerts))
            self.print(f"create order error: {response}")
        # order_id = response['data'][0]['ordId'] if response['code'] == '0' else 'default'
        return response['data'][0]['ordId'] if response['code'] == '0' else None
        # success = {"id": "LOpfkn", "op": "order", "code": "0", "msg": "", "data": [
        #     {"tag": "", "ordId": "673649813187354653", "clOrdId": "makerxxxOKXxxxWPZhyuETH", "sCode": "0",
        #      "sMsg": "Order successfully placed."}], "inTime": "1706882631273262", "outTime": "1706882631274259"}
    
    @try_exc_async
    async def check_ghost_orders(self, queue, loop):
        now_mono = time.monotonic()
            # Keep this slightly under 15s (ping interval) to avoid drift corner cases
        if now_mono - self._last_ghost_check_mono < 14.0:
            return
        self._last_ghost_check_mono = now_mono
        valid_orders = [str(o.client_id) for o in self.bot.bid_orders + self.bot.ask_orders]
        if self.bot.take_profit_order['client_id']:
            valid_orders.append(str(self.bot.take_profit_order['client_id']))
        all_orders = await self._get_all_orders_async()
        ghost_orders = []
        for order_id, order in all_orders.items():
            if order['market'].startswith(self.symbol):
                if order.get('client_id') not in valid_orders:
                    ghost_orders.append(Order(order_id=order_id))
                    # if len(ghost_orders) == 20:
                    #     message = f"cancelled {len(ghost_orders)} ghost orders"
                    #     queue.put_nowait(('batch_orders_cancel', ghost_orders))
                    #     self.print(message)
                    #     loop.create_task(self.telegram.async_send_message(message, TG_Groups.Alerts))
                    #     ghost_orders = []
        if not self.bot.trend_regime:
            for o in self.bot.bid_orders[10:]:
                if o.placed and not o.order_subtype.startswith('trigger'):
                    o.placed = False
                    ghost_orders.append(Order(client_id=o.client_id))
                    o.client_id = self.get_client_id()
            for o in self.bot.ask_orders[10:]:
                if o.placed and not o.order_subtype.startswith('trigger'):
                    o.placed = False
                    ghost_orders.append(Order(client_id=o.client_id))
                    o.client_id = self.get_client_id()
        if len(ghost_orders) > 0:
            queue.put_nowait(('batch_orders_cancel', ghost_orders))
            message = f"cancelled {len(ghost_orders)} ghost orders"
            self.print(message)
            # loop.create_task(self.telegram.async_send_message(message, TG_Groups.Alerts))

    @try_exc_async
    async def _ping(self, ws, loop, queue):
        while True:
            try:
                await ws.ping()
                if self.bot and queue != None:
                    await self.check_ghost_orders(queue, loop)
            except:
                if ws == self.orders_ws:
                    self.restart_ws = True
                return
            await asyncio.sleep(15)

    @try_exc_regular
    def _run_ws(self, connection_type, loop, endpoint):
        while True:
            try:
                loop.run_until_complete(self._run_ws_loop(connection_type, loop, endpoint))
            except Exception as e:
                self.print(f"error running ws loop: {connection_type} {endpoint} {e}")
                time.sleep(0.1)
                continue

    @try_exc_regular
    def _get_all_orders(self):
        way = f'/api/v5/trade/orders-pending?{self.instrument["instrument_id"]}'
        headers = self.get_private_headers('GET', way)
        while True:
            try:
                data = requests.get(url=self.BASE_URL + way, headers=headers).json()
                return self.unpack_all_orders(data)
            except Exception as e:
                self.print(f"error get all orders: {e}")
                time.sleep(0.1)
                continue

    @try_exc_async
    async def _get_all_orders_async(self):
        way = f'/api/v5/trade/orders-pending?{self.instrument["instrument_id"]}'
        headers = self.get_private_headers('GET', way)
        async with aiohttp.ClientSession() as session:
            data = None
            while not data:
                try:
                    async with session.get(url=self.BASE_URL + way, headers=headers) as response:
                        data = await response.json()
                        return self.unpack_all_orders(data)
                except Exception as e:
                    self.print(f"error get all orders: {e}")
                    time.sleep(0.1)
                    continue

    @try_exc_regular
    def get_order_status(self, order):
        if order['state'] == 'live':
            return OrderStatus.NEW
        elif order['state'] == 'filled':
            return OrderStatus.FULLY_EXECUTED
        elif order['state'] == 'canceled' and order['fillSz'] != '0' and order['fillSz'] != order['sz']:
            return OrderStatus.PARTIALLY_EXECUTED
        elif order['state'] == 'partially_filled':
            return OrderStatus.PARTIALLY_EXECUTED
        elif order['state'] == 'canceled' and order['fillSz'] == '0':
            return OrderStatus.NOT_EXECUTED

    @try_exc_regular
    def get_contract_value(self):
        return self.instrument['contract_value']

    @try_exc_regular
    def reformat_order(self, order):
        market = order['instId']
        status = self.get_order_status(order)
        real_fee = 0
        usd_size = 0
        contract_value = self.get_contract_value()
        if order['avgPx']:
            usd_size = float(order['fillSz']) / contract_value * float(order['avgPx'])
            real_fee = abs(float(order['fee'])) / usd_size if usd_size else 0
        fact_price = float(order['avgPx']) if order['avgPx'] else 0
        expect_price = float(order['px']) if order['px'] else 0
        return {
            'datetime_exchange': datetime.datetime.fromtimestamp(int(order['uTime']) / 1000, datetime.timezone.utc),
            'timestamp': pd.Timestamp(int(order['uTime'])),
            'timestamp_ms': float(order['uTime']) / 1000,
            'local_timestamp': pd.Timestamp.now(),
            'order_id': order['ordId'],
            'status': status,
            'side': order['side'].lower(),
            'market': market,
            'expect_price': expect_price,
            'expect_amount_coin': float(order['sz']) / contract_value,
            'expect_amount_usd': expect_price * float(order['sz']) / contract_value,
            'factual_price': fact_price,
            'factual_amount_coin': float(order['fillSz']) / contract_value if order['fillSz'] else 0,
            'factual_amount_usd': usd_size,
            'factual_fee': real_fee,
            'client_id': order['clOrdId'],
            'order_type': order['ordType']
        }

    @try_exc_regular
    def unpack_all_orders(self, response):
        if response['code'] == '0':
            orders = response['data']
        else:
            self.print(f"error get all orders: {response['msg']}")
            return dict()
        reformated_orders = dict()
        for order in orders:
            reformated_orders.update({order['ordId']: self.reformat_order(order)})
        return reformated_orders

    @try_exc_regular
    def get_order_subtype(self, sent_data, client_id_int):
        reason = sent_data['reason']
        if self.bot:
            if tp_cl_id := self.bot.take_profit_order.get('client_id'):
                if client_id_int == tp_cl_id:
                    reason = 'take_profit'
            self.print(f"reason: {reason}")
            self.print(f"tp_cl_id: {tp_cl_id}")
            self.print(f"client_id_int: {client_id_int}")
        return reason

    @try_exc_async
    async def _update_orders(self, obj, loop):
        if obj.get('data') and obj.get('arg'):
            for order in obj.get('data'):
                result = self.reformat_order(order)
                if result['factual_amount_coin']:
                    self.print(f"{order=}")
                    to_print = '\n'.join([f'    {str(x)}: {str(y)}' for x, y in result.items()])
                    self.print(f"update executed order:\n{to_print}\n")
                    # Handle empty client_id (e.g., exchange-triggered stop loss/take profit)
                    try:
                        client_id_int = int(result['client_id']) if result['client_id'] else None
                        if client_id_int:
                            sent_data = self.bot.sent_orders_exp_px.get(client_id_int, {'price': 0, 'reason': 'Unknown', 'timestamp': 0})  
                        else:
                            sent_data = {'price': 0, 'reason': 'Exchange triggered', 'timestamp': 0}
                    except Exception as e:
                        client_id_int = None
                        self.print(f"Invalid client_id {result['client_id']} {e}")
                        sent_data = {'price': 0, 'reason': 'Invalid client_id', 'timestamp': 0}
                    expect_price = sent_data['price']
                    reason = self.get_order_subtype(sent_data, client_id_int)
                    ping = result['timestamp_ms'] - sent_data['timestamp']
                    if result['side'] == 'buy':
                        self.position['amount'] = self.position['amount'] + result['factual_amount_coin']
                        self.position['amount_usd'] = self.position['amount_usd'] + result['factual_amount_usd']
                    else:
                        self.position['amount'] = self.position['amount'] - result['factual_amount_coin']
                        self.position['amount_usd'] = self.position['amount_usd'] - result['factual_amount_usd']
                    if expect_price == 0 or expect_price is None:
                        self.print(f"expect price is 0 for order {result['client_id']}")
                        # self.print(f"{self.bot.sent_orders_exp_px=}")
                        expect_price = result['expect_price']
                    deal_diagnostics = None
                    if self.bot and hasattr(self.bot, 'simulator') and self.bot.simulator:
                        deal_diagnostics = self.bot.simulator._get_deal_diagnostics()
                    loop.create_task(
                        self.database.insert_deal(result, self.position, self.get_balance(), expect_price, ping, reason, diagnostics=deal_diagnostics))
                    await asyncio.sleep(0)
                    if self.bot and result['status'] == OrderStatus.FULLY_EXECUTED:
                        self.bot.last_sent_order = result if result['order_type'] == 'limit' else None
                        loop.create_task(self.bot.update_order_web(result))
                        await asyncio.sleep(0)
                    if result['status'] == OrderStatus.FULLY_EXECUTED:
                        self.orders.pop(order['ordId'], None)
                        continue
                if result['status'] == OrderStatus.NOT_EXECUTED:
                    if result['client_id'] != '':
                        # self.print(f"order deleted: {result['client_id']} {result['expect_price']} {result['expect_amount_coin']} {result['side']}")
                        if self.bot:
                            # self.print(f"{self.bot.take_profit_order=}")
                            if result['client_id'] == str(self.bot.take_profit_order['client_id']):
                                self.bot.take_profit_order = {'client_id': None, 'price': None, 'size': None, 'side': None}
                    self.orders.pop(order['ordId'], None)
                    continue
                self.orders.update({order['ordId']: result})

    @try_exc_regular
    def get_candles(self, timeframe: int, days: float, symbol: str = None, start_date: str = None):
        self.print(f"getting candles for {timeframe} {days}")
        """timeframe - minutes timeframe for candlesticks(1, 3, 5, 15, 30), int
        days - period to be fetched in days, float"""
        if timeframe >= 60:
            candle_type = str(int(timeframe / 60)) + 'H'
            timeframe *= 60
        elif timeframe == 0:
            candle_type = '1s'
            timeframe = 1
        else:
            candle_type = str(timeframe) + 'm'
            timeframe *= 60
        days_to_seconds = int(days * 24 * 60 * 60 * 1000)
        if start_date:
            after = datetime.datetime.strptime(start_date, '%Y-%m-%d %H:%M:%S')
            after = int(after.timestamp() * 1000)
            now = after + days_to_seconds
        else:
            now = int(int(time.time()) * 1000 + 600000)
            after = int(now - days_to_seconds)
        pause = 2 / 20
        step_in_seconds = int(timeframe * 1000 * 300)
        candles = list()
        candles = self._candles_request(candles, candle_type, after, symbol)
        while after <= now:
            time.sleep(pause)
            after += step_in_seconds
            # after = min(after, now)
            candles = self._candles_request(candles, candle_type, after, symbol)
            self.print(f"Got candles: {after=}")
        
        # Deduplicate candles by timestamp (overlapping fetches can cause duplicates)
        seen_timestamps = {}
        unique_candles = []
        duplicates_removed = 0
        for candle in candles:
            ts = int(candle.timestamp)
            if ts not in seen_timestamps:
                seen_timestamps[ts] = True
                unique_candles.append(candle)
            else:
                duplicates_removed += 1
        
        if duplicates_removed > 0:
            self.print(f"Removed {duplicates_removed} duplicate candles")
        
        # Sort by timestamp ascending
        unique_candles.sort(key=lambda c: int(c.timestamp))
        
        self.print(f"candles first: {unique_candles[0].timestamp}")
        self.print(f"candles last: {unique_candles[-1].timestamp}")
        self.print(f"total unique candles: {len(unique_candles)}")
        return unique_candles

    @try_exc_regular
    def _candles_request(self, 
                        candles: list,
                        candle_type: str, 
                        after: int,
                        symbol: str = None):
        symbol = symbol + '-SWAP' if symbol != None else self.instrument['instrument_id']
        way = f'/api/v5/market/history-candles'
        params = {
            'instId': symbol,
            'bar': candle_type,
            'after': str(after),
            'limit': '300'
        }
        success = False
        while not success:
            try:
                data = requests.get(url=self.BASE_URL + way, headers=self.headers, params=params).json()
            except Exception as e:
                self.print(f"error getting candles: {e}")
                time.sleep(0.1)
                continue
            if data['code'] != '0':
                self.print(f"error getting candles: {data['msg']}")
                time.sleep(0.1)
                continue
            elif not data['data']:
                self.print(f"no data getting candles")
                time.sleep(0.1)
                return candles
            success = True
        cv = self.get_contract_value()
        for candle in reversed(data['data']):
            # OKX: vol[5]=contracts for SWAP. Convert like trades for consistency.
            vol_contracts = float(candle[5])
            vol_coin = vol_contracts / cv
            vol_usd = vol_coin * float(candle[4])
            candles.append(Candle([int(candle[0]), 
                                    float(candle[1]), 
                                    float(candle[2]), 
                                    float(candle[3]), 
                                    float(candle[4]), 
                                    vol_coin, 
                                    vol_usd]))
        return candles

    # @try_exc_regular
    # def single_candle_request(self, candle_type: str):
    #     way = f'/api/v5/market/history-candles'
    #     before = int((time.time() - 1) * 1000)
    #     params = {
    #         'instId': self.instrument['instrument_id'],
    #         'bar': candle_type,
    #         'before': before,
    #         'limit': 1
    #     }
    #     data = requests.get(url=self.BASE_URL + way, headers=self.headers, params=params).json()
    #     return data

    @try_exc_regular
    def cancel_all_orders(self):
        way = '/api/v5/trade/cancel-batch-orders'
        orders = self._get_all_orders()
        self.print(f"Cancelling {len(orders)} orders")
        if not orders:
            return
        time.sleep(0.1)
        take_profit_exceptions = []
        # if self.bot and self.bot.take_profit_order['client_id']:
        #     take_profit_exceptions = [o_id for o_id, o in orders.items() if o['client_id'] == self.bot.take_profit_order['client_id']]
        while len(orders) > 0:
            body = []
            limit = 0
            to_delete = []
            for order_id, order in orders.items():
                if not order['market'].startswith(self.symbol):
                    to_delete.append(order_id)
                    continue
                if order_id in take_profit_exceptions:
                    to_delete.append(order_id)
                    continue
                if limit == 20:
                    break
                body.append({'instId': order['market'], 'ordId': order_id})
                to_delete.append(order_id)
                limit += 1
            body_json = json.dumps(body)
            headers = self.get_private_headers('POST', way, body_json)
            success = False
            while not success:
                try:
                    resp = requests.post(url=self.BASE_URL + way, headers=headers, data=body_json).json()
                    success = True
                except Exception as e:
                    self.print(f"error cancel all orders: {e}")
                    time.sleep(0.1)
            for order in to_delete:
                orders.pop(order, None)
            for order in resp['data']:
                if order['sCode'] != '0':
                    self.print(f"ORDER {order['ordId']} ERROR: {order['sMsg']}")

    @try_exc_regular
    def run(self, queue, queue_response):
        self.queue = queue
        self.queue_response = queue_response
        wst_private = threading.Thread(target=self._run_ws, args=['private', 
                                                                  uvloop.new_event_loop(), 
                                                                  self.WS_PRV])
        wst_private.daemon = True
        wst_private.start()
        wst_trades = threading.Thread(target=self._run_ws, args=['trades', 
                                                            uvloop.new_event_loop(), 
                                                            self.WS_PBL])
        wst_trades.daemon = True
        wst_trades.start()
        wst_candles = threading.Thread(target=self._run_ws, args=['candles', 
                                                                  asyncio.new_event_loop(), 
                                                                  self.WS_CND])
        wst_candles.daemon = True
        wst_candles.start()
        # Disabled: public_trades WS loop was only running a legacy 1s local-candle builder.
        # We already subscribe to candle1s in the candles WS.
        wst_orderbook = threading.Thread(target=self._run_ws, args=['orderbook', 
                                                                  uvloop.new_event_loop(), 
                                                                  self.WS_PBL])
        wst_orderbook.daemon = True
        wst_orderbook.start()
        wst_orders = threading.Thread(target=self._run_order_loop, args=[self.order_loop, queue, queue_response])
        wst_orders.daemon = True
        wst_orders.start()
        self.set_leverage()
        time.sleep(10)
        # self.run_tests()

    # @try_exc_regular
    # def run_tests(self):
    #     self.test_orders()

    @try_exc_regular
    def set_leverage(self):
        way = '/api/v5/account/set-leverage'
        body = {"instId": self.instrument['instrument_id'],
                "lever": 10,
                "mgnMode": "cross"}
        body_json = json.dumps(body)
        headers = self.get_private_headers('POST', way, body_json)
        requests.post(url=self.BASE_URL + way, headers=headers, data=body_json).json()

    # @try_exc_async
    # async def place_algo_order(self, price, size, side, client_id=None, reduceOnly=False):
    #     way = '/api/v5/trade/order-algo'
    #     {
    #         "instId": self.instrument['instrument_id'],
    #         "side": "buy",
    #         "tdMode": "cross",
    #         "posSide": "net",
    #         "sz": "1",
    #         "ordType": "trigger",
    #         "triggerPx": "25920",
    #         "triggerPxType": "last",
    #         "orderPx": "-1",
    #         "attachAlgoOrds": [{
    #             "attachAlgoClOrdId": "",
    #             "slTriggerPx": "100",
    #             "slOrdPx": "600",
    #             "tpTriggerPx": "25921",
    #             "tpOrdPx": "2001"
    #         }]
    #     }
    #     body = {
    #         "instId": self.instrument['instrument_id'],
    #         "tdMode": "cross",
    #         "ordType": "limit",
    #     }
    #     return await self.place_batch_orders([order])

    def convert_order_price_to_string(self, price):
        if 'e-' in str(price):
            price_parts = str(price).split('e-')
            price = '0.' + '0' * (int(price_parts[1]) - 1) + ''.join(price_parts[0].split('.'))
        return str(price)

    @try_exc_async
    async def ws_batch_orders(self, orders: list[Order], request_id, queue_response, ws):
        # ob = self.orderbook
        msg = {
            "id": request_id,
            "op": "batch-orders",
            "args": [
            ]
            }
        contract_value = self.get_contract_value()
        for order in orders:
            side = 'sell' if order.order_side == OrderType.ASK else 'buy'
            # if side == 'sell' and ob['asks'][0][0] > order.price:
            #     continue
            # if side == 'buy' and ob['bids'][0][0] < order.price:
            #     continue
            msg['args'].append({
                "instId": self.instrument['instrument_id'],
                "tdMode": "cross",
                "ordType": "limit",
                "clOrdId": str(order.client_id),
                "side": side,
                "sz": round(order.size * contract_value, 2),
                "px": self.convert_order_price_to_string(order.price)
            })
            # self.print(order.price, self.convert_order_price_to_string(order.price), '\n')
        try:
            await ws.send_json(msg)
            response = await ws.receive()
            response = json.loads(response.data)
        except Exception as e:
            traceback.print_exc()
            queue_response.put_nowait({request_id: [{'sCode': '51000'}]})
            self.restart_ws = True
            return

        # except Exception as e:
        #     traceback.print_exc()
        #     queue_response.put_nowait({request_id: [{'sCode': '51000'}]})
        #     self.restart_ws = True
        #     return
        if response.get('code') != '0':
            self.print(f"error place batch orders: {response['msg']}")
        if response.get('id'):
            queue_response.put_nowait({response['id']: response['data']})
        else:
            queue_response.put_nowait({request_id: [{'sCode': '51000'}]})
            self.restart_ws = True
            return
        # self.bot.batch_orders_response[request_id] = response['data']
        # self.print(f"Place: {self.batch_orders_response=}")
    
    @try_exc_async
    async def ws_batch_orders_modify(self, orders: list[Order], request_id, queue_response, ws):
        # self.print(f"Started {request_id} batch_orders_modify task at: {time.time()}")
        msg = {
            "id": request_id,
            "op": "batch-amend-orders",
            "args": [
            ]
            }
        contract_value = self.get_contract_value()
        # ob = self.orderbook
        for order in orders:
            side = 'sell' if order.order_side == OrderType.ASK else 'buy'
            # if side == 'sell' and ob['asks'][0][0] > order.price:
            #     continue
            # if side == 'buy' and ob['bids'][0][0] < order.price:
            #     continue
            sz_body = round(order.size * contract_value, 2)
            msg['args'].append({
                "instId": self.instrument['instrument_id'],
                "clOrdId": str(order.client_id),
                "newPx": self.convert_order_price_to_string(order.price),
                "newSz": str(sz_body)
            })
        try:
            await ws.send_json(msg)
            response = await ws.receive()
            response = json.loads(response.data)
        except Exception as e:
            traceback.print_exc()
            queue_response.put_nowait({request_id: [{'sCode': '51000'}]})
            self.restart_ws = True
            return
        # except Exception as e:
        #     traceback.print_exc()
        #     queue_response.put_nowait({request_id: [{'sCode': '51000'}]})
        #     self.restart_ws = True
        #     return
        if response.get('code') != '0':
            self.print(f"error place batch orders: {response['msg']}")
        if response.get('id'):
            queue_response.put_nowait({response['id']: response['data']})
        else:
            queue_response.put_nowait({request_id: [{'sCode': '51000'}]})
            self.restart_ws = True
            return
        # self.bot.batch_orders_response[request_id] = response['data']
        # self.print(f"Modify: {self.batch_orders_response=}")

    @try_exc_async
    async def ws_batch_orders_cancel(self, orders: list[Order], ws, queue_response):
        while len(orders) > 0:
            msg = {
            "id": self.id_generator(),
            "op": "batch-cancel-orders",
            "args": [
            ]
            }
            limit = 0
            for order in orders:
                if limit == 20:
                    break
                if order.is_algo_order:
                    orders.remove(order)
                    continue
                if order.order_id != '':
                    msg['args'].append({'instId': self.instrument['instrument_id'], 
                                        'ordId': order.order_id})
                    limit += 1
                    orders.remove(order)
                elif order.client_id != 0:
                    msg['args'].append({'instId': self.instrument['instrument_id'], 
                                        'clOrdId': str(order.client_id)})
                    limit += 1
                    orders.remove(order)
            # try:
            #     if len(msg['args']) > 0:
            try:
                await ws.send_json(msg)
                response = await ws.receive()
                response = json.loads(response.data)
            except Exception as e:
                self.print(f"error cancel batch orders: {e}")
                self.restart_ws = True
                return
            if response.get('id'):
                self.print(f"batch orders cancelled: {response['data']}")
                queue_response.put_nowait({response['id']: response['data']})
            else:
                self.restart_ws = True
                return
                # else:
                #     return
            # except Exception as e:
            #     traceback.print_exc()
            #     self.restart_ws = True
            #     return
            if response.get('code') != '0':
                self.print(f"error cancel batch orders: {response}")
                self.print(f"{msg=}")
            # self.print(f"cancel batch orders response: {response}")
            # self.batch_orders_response = response['data']

    @try_exc_async
    async def place_batch_orders(self, orders: list[Order]):
        way = '/api/v5/trade/batch-orders'
        body = []
        contract_value = self.get_contract_value()
        for order in orders:
            body.append({
                "instId": self.instrument['instrument_id'],
                "tdMode": "cross",
                "ordType": "limit",
                "clOrdId": str(order.client_id),
                "side": 'sell' if order.order_side == OrderType.ASK else 'buy',
                "sz": round(order.size * contract_value, 2),
                "px": self.convert_order_price_to_string(order.price)
            })
        body_json = json.dumps(body)
        headers = self.get_private_headers('POST', way, body_json)
        success = False
        while not success:
            try:
                resp = requests.post(url=self.BASE_URL + way, headers=headers, data=body_json).json()
                success = True
            except Exception as e:
                self.print(f"error place batch orders: {e}")
                time.sleep(0.1)
        if resp['code'] != '0':
            self.print(f"error place batch orders: {resp['msg']}")
        return resp['data']
    
    @try_exc_async
    async def modify_batch_orders(self, orders: list[Order]):
        way = '/api/v5/trade/amend-batch-orders'
        body = []
        # if len(orders) != len(set([o.price for o in orders])):
        #     self.print(f"duplicates found in modify batch orders")
        #     for o in orders:
        #         self.print(f"{o.order_side} {o.client_id} {o.price}")
        contract_value = self.get_contract_value()
        for order in orders:
            sz_body = round(order.size * contract_value, 2)
            body.append({
                "instId": self.instrument['instrument_id'],
                "clOrdId": str(order.client_id),
                "newPx": str(order.price),
                "newSz": str(sz_body)
            })
        body_json = json.dumps(body)
        headers = self.get_private_headers('POST', way, body_json)
        success = False
        while not success:
            try:
                resp = requests.post(url=self.BASE_URL + way, headers=headers, data=body_json).json()
                success = True
            except Exception as e:
                self.print(f"error modify batch orders: {e}")
                time.sleep(0.1)
        if resp['code'] != '0':
            self.print(f"error modify batch orders: {resp['msg']}")
        return resp['data']
    # @try_exc_regular
    # def test_orders(self):
    #     if self.queue:
    #         actual_price = self.get_current_price()
    #         self.queue.put_nowait(('create_order', {'price': self.fit_price(actual_price * 0.95), 
    #                                                 'size': self.get_min_size(), 
    #                                                 'side': 'buy'}))
    #         counter = 0
    #         while not self.orders:
    #             time.sleep(0.1)
    #             for order_id in self.orders:
    #                 self.queue.put_nowait(('cancel_order', {'order_id': order_id}))
    #             counter += 1
    #             if counter > 30:
    #                 self.print(f"AUTOTEST FAILED: ORDER NOT PLACED")
    #                 self.telegram.send_message(f"AUTOTEST FAILED: ORDER NOT PLACED", TG_Groups.Alerts)
    #                 quit()
    #         self.print(f"AUTOTEST SUCCESS: ORDER PLACED AND CANCELED")

    # @try_exc_regular
    # def test_batch_orders(self):
    #     actual_price = self.get_current_price()
    #     min_size = self.get_min_size()
    #     orders = [
    #         {'order_id': 1, 'side': 'buy', 'size': 0.001, 'price': self.fit_price(actual_price * 0.95)},
    #         {'order_id': 2, 'side': 'buy', 'size': 0.001, 'price': self.fit_price(actual_price * 0.96)},
    #         {'order_id': 3, 'side': 'sell', 'size': 0.001, 'price': self.fit_price(actual_price * 1.05)},
    #         {'order_id': 4, 'side': 'sell', 'size': 0.001, 'price': self.fit_price(actual_price * 1.06)}
    #     ]
    #     resp = asyncio.run(self.place_batch_orders(orders))
    #     self.print(f"batch orders response: {resp}")

    def close(self):
        """Close all connections and cleanup resources"""
        try:
            self.print("Closing OKX client connections...")
            
            # Stop the order loop
            if hasattr(self, 'order_loop') and self.order_loop:
                try:
                    self.order_loop.stop()
                    self.print("Order loop stopped")
                except Exception as e:
                    self.print(f"Error stopping order loop: {e}")
            
            # Close WebSocket connections safely
            if hasattr(self, 'orders_ws') and self.orders_ws:
                try:
                    # Try graceful close first
                    if hasattr(self.orders_ws, 'close') and callable(self.orders_ws.close):
                        if asyncio.iscoroutinefunction(self.orders_ws.close):
                            # It's an async method - try to close gracefully but don't hang
                            try:
                                loop = asyncio.get_running_loop()
                                if not loop.is_closed():
                                    task = loop.create_task(self.orders_ws.close())
                                    # Don't wait for completion during shutdown
                            except (RuntimeError, AttributeError):
                                pass  # Event loop is stopping, that's fine
                        else:
                            # Synchronous close
                            self.orders_ws.close()
                    self.print("Orders WebSocket cleanup initiated")
                except Exception as e:
                    self.print(f"Error closing orders WebSocket: {e}")
            
            if hasattr(self, 'private_ws') and self.private_ws:
                try:
                    # Try graceful close first
                    if hasattr(self.private_ws, 'close') and callable(self.private_ws.close):
                        if asyncio.iscoroutinefunction(self.private_ws.close):
                            # It's an async method - try to close gracefully but don't hang
                            try:
                                loop = asyncio.get_running_loop()
                                if not loop.is_closed():
                                    task = loop.create_task(self.private_ws.close())
                                    # Don't wait for completion during shutdown
                            except (RuntimeError, AttributeError):
                                pass  # Event loop is stopping, that's fine
                        else:
                            # Synchronous close
                            self.private_ws.close()
                    self.print("Private WebSocket cleanup initiated")
                except Exception as e:
                    self.print(f"Error closing private WebSocket: {e}")
            
            # Cancel all pending orders
            try:
                self.cancel_all_orders()
                self.print("All orders cancelled during close")
            except Exception as e:
                self.print(f"Error cancelling orders during close: {e}")
            
            self.print("OKX client closed successfully")
            
        except Exception as e:
            self.print(f"Error during OKX client close: {e}")
            import traceback
            traceback.print_exc()

    def close_position(self):
        client_id = self.get_client_id()
        if self.get_position() > 0:
            self.queue.put_nowait(('create_order', {'price': 0, 
                                                    'size': self.get_position(), 
                                                    'side': OrderType.ASK, 
                                                    'client_id': client_id,
                                                    'reduceOnly': True}))
            self.print(f"Closed long position {self.get_position()} {client_id=}")
            # ord_id = await self.create_order(0, self.get_position(), 'sell', 'market')
            # message = f"Closed long position {self.get_position()} {client_id=}"
            # loop = asyncio.get_event_loop()
            # loop.create_task(self.telegram.async_send_message(message, TG_Groups.MainGroup))
            # self.print(message)
        elif self.get_position() < 0:
            self.queue.put_nowait(('create_order', {'price': 0, 
                                                    'size': abs(self.get_position()), 
                                                    'side': OrderType.BID, 
                                                    'client_id': client_id,
                                                    'reduceOnly': True}))
            self.print(f"Closed short position {self.get_position()} {client_id=}")
            # message = f"Closed short position {self.get_position()} {client_id=}"
            # loop = asyncio.get_event_loop()
            # loop.create_task(self.telegram.async_send_message(message, TG_Groups.MainGroup))
            # self.print(message)

    def run_candles_fetching(self):
        wst_trades = threading.Thread(target=self._run_ws, args=['trades', 
                                                            uvloop.new_event_loop(), 
                                                            self.WS_PBL])
        wst_trades.daemon = True
        wst_trades.start()
        wst_candles = threading.Thread(target=self._run_ws, args=['candles', 
                                                                  asyncio.new_event_loop(), 
                                                                  self.WS_CND])
        wst_candles.daemon = True
        wst_candles.start()

if __name__ == "__main__":
    import configparser
    import sys
    config = configparser.ConfigParser()
    config.read(sys.argv[1], "utf-8")
    # df = pd.read_csv('historical_1s_BTC_0.2d.csv', index_col=0, parse_dates=True)
    # candles = []
    # for _, row in df.iterrows():
    #     candle = Candle([
    #         row.name,
    #         row['open'],
    #         row['high'],
    #         row['low'],
    #         row['close'],
    #         row['volume_coin'],
    #         row['volume_usd']
    #     ])
    #     candles.append(candle)
    client = OKXClient(config['OKX'], config['SETTINGS'], candles=None)
    # q = asyncio.Queue()
    # q_response = asyncio.Queue()
    # client.run(q, q_response)
    # # # pos = client.get_position()
    # # # print(pos)
    # client.cancel_all_orders()
    # if pos > 0:
    #     q.put_nowait(('create_order', {'price': 0, 
    #                                 'size': pos, 
    #                                 'side': OrderType.ASK,
    #                                 'client_id': '1',
    #                                 'reduceOnly': False}))
    # else:
    #     q.put_nowait(('create_order', {'price': 0, 
    #                                 'size': abs(pos), 
    #                                 'side': OrderType.BID,
    #                                 'client_id': '1',
    #                                 'reduceOnly': False}))
    # client.test_batch_orders()
    # client.data_fetcher.fetch_historical_data(symbol='BTC', timeframe=0, days=0.2, start_date='2026-03-09 15:30:00')
    client.run_candles_fetching()
    while True:
        time.sleep(1)
        # client.close_position()

        # print(client.get_position())
        # print(client.get_balance())
    # for _ in range(1):
    #     time_start = time.time()
    #     candles = client._candles_request([], '1s', int((time_start + 100) * 1000))
    #     print(datetime.datetime.fromtimestamp(time_start, datetime.timezone.utc))
    #     print(len(candles))
    #     for candle in candles:
    #         print(datetime.datetime.fromtimestamp(float(candle.timestamp) / 1000, datetime.timezone.utc))
    #     print(f"Candles request time: {time.time() - time_start} sec")
    #     time.sleep(1)
        # data = client.single_candle_request(candle_type='1s')
        # print(data)
        # print(f"Single candle request time: {time.time() - time_start} sec")
    # candles = client.get_candles(timeframe=3, days=2)