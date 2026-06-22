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
    BASE_URL = 'https://www.okx.com'
    EXCHANGE_NAME = 'OKX'

    def __init__(self, config, settings, bot = None, candles = None, lite_mode = False):
        self.bot = bot
        self.leverage = settings['LEVERAGE']
        self.settings = settings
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
        # Defaults above are the OKX standard tier; pull the actual account
        # tier from the exchange (VIP levels shift both fees). Falls back to
        # the defaults with a loud warning on network failure.
        self.update_fee_rates()
        self.cancel_all_orders()
        self.cancel_all_algo_orders()
        self.orders = self._get_all_orders()
        self.last_trade_px = 0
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
        self.candles_seconds = {'second': 1,
                                    'short': int(int(settings['SHORT_TIMEFRAME']) * 60),
                                    'medium': int(int(settings['MEDIUM_TIMEFRAME']) * 60),
                                    'long': int(int(settings['LONG_TIMEFRAME']) * 60),
                                    'global': int(int(settings['GLOBAL_TIMEFRAME']) * 60)}
        self.candles_minutes = {'short': int(settings['SHORT_TIMEFRAME']),
                                'medium': int(settings['MEDIUM_TIMEFRAME']),
                                'long': int(settings['LONG_TIMEFRAME']),
                                'global': int(settings['GLOBAL_TIMEFRAME'])}
        self.first_candle_processed = {'short': False,
                                       'medium': False,
                                       'long': False,
                                       'global': False}
        self.request_ids = dict()
        self.local_candle = {
            'second': [0, 0, 0, 0, 0, 0, 0, 0],
            'short': [0, 0, 0, 0, 0, 0, 0, 0],
            'medium': [0, 0, 0, 0, 0, 0, 0, 0],
            'long': [0, 0, 0, 0, 0, 0, 0, 0],
            'global': [0, 0, 0, 0, 0, 0, 0, 0]
        }
        self.last_candles = {'second': {},
                             'short': {},
                             'medium': {},
                             'long': {},
                             'global': {}}
        self.first_count_done = False
        # Open time of the *current* bar, aligned to OKX-style boundaries (floor to period from Unix epoch).
        # Matches closed-candle ts from WS; avoids one arbitrary shared time.time() for all TFs.
        now_sec = time.time()
        now_ms = int(now_sec * 1000)
        self.last_candle_ts = {}
        self.last_candle_update = {}
        for tf in ('second', 'short', 'medium', 'long', 'global'):
            period = self.candles_seconds[tf]
            aligned_sec = (int(now_sec) // period) * period
            self.last_candle_ts[tf] = aligned_sec
            period_ms = period * 1000
            self.last_candle_update[tf] = (now_ms // period_ms) * period_ms
        self.pings = []
        self.candles = []
        self._last_ghost_check_mono = time.monotonic()
        self._pos_resync_counter = 0
        self._force_pos_resync = False  # set by cancel→51400 (double-fill suspect)
        # Child-order fill VWAP cache for triggered algos (key: child ordId).
        # The orders-algo push carries only actualPx (the trigger reference);
        # the REAL fill price is the child market order's avgPx, which arrives
        # on the 'orders' channel (and was otherwise discarded — algoId!='').
        # We stash it there and use it for the algo deal so recorded prices ==
        # real fills (PnL-inflation root, daily-report reconciliation 2026-06-18:
        # actualPx understated trigger_open entries -> report replayed -18.34
        # vs real -9.81).
        self._algo_child_px = {}
        # --- Streaming aggregation state (SHORT -> MEDIUM/LONG/GLOBAL) ---
        # We receive closed SHORT_TIMEFRAME candles from WS and build higher timeframes from them.
        # Each state tracks one in-progress aggregated candle bucket.
        self.all_positions = {}
        self._agg_states = {'medium': None, 'long': None, 'global': None}
        self.data_fetcher = DataFetcher(self, self.symbol, 0)
        self.rate_limit = 0
        self.web_depth = int(settings['MM_WEB_DEPTH'])
        self._tf_watchdog_monotonic = time.monotonic()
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
        print(datetime.datetime.now().strftime('%m-%d %H:%M:%S'), self.file_name, line_number, *args, **kwargs)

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
                self.print(f"Instrument Id Code: {instrument['instIdCode']}")
                return {'instrument_id': instrument['instId'],
                        'instrument_id_code': instrument['instIdCode'],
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
                    # Native-position fix (size-forensics root 2, 2026-06-12):
                    # amount was reconstructed as notionalUsd/markPx + fit_size
                    # floor — two lossy steps that ate sub-lot residuals
                    # (-0.0001 -> 0.0 at init) and skewed every web build by
                    # ±1 lot per rung (H-sz3). The exchange GIVES the exact
                    # position: pos (contracts) -> coin via contract_value,
                    # Decimal-exact, no floor (exchange pos is lot-quantized).
                    self.print(f"raw /positions row: pos={pos.get('pos')} "
                               f"notionalUsd={pos.get('notionalUsd')} avgPx={pos.get('avgPx')} "
                               f"uTime={pos.get('uTime')}")
                    side = 'LONG' if float(pos['pos']) > 0 else 'SHORT'
                    amount_usd = float(pos['notionalUsd'])
                    amount = abs(self._contracts_to_coin(pos['pos']))
                    entry_px = float(pos['avgPx'])
                    if side == 'SHORT':
                        amount_usd = -float(pos['notionalUsd'])
                        amount = -amount
                        pnl = amount * (entry_px - float(pos['markPx']))
                    if side == 'LONG':
                        pnl = amount * (float(pos['markPx']) - entry_px)
                    position = {'side': side,
                                'amount_usd': amount_usd,
                                'amount': amount,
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
        # ob = self.get_orderbook()
        return self.last_trade_px

    def update_fee_rates(self):
        """Fetch the account's actual maker/taker fee for this instrument.
        OKX sign convention: negative value = fee charged ("-0.0002" means
        you pay 0.02%), positive = rebate. We store fee as positive-cost,
        so fee = -float(raw). On failure keep the hardcoded defaults and
        warn loudly — fees affect internal PnL accounting only (the exchange
        charges the real rate regardless), and a degraded start beats a bot
        that can't restart overnight."""
        # OKX rejects instId for SWAP on this endpoint (400 code 50016
        # "instId and instType don't match") — per-instrument scoping for
        # derivatives goes via instFamily (verified live 2026-06-10).
        way = (f"/api/v5/account/trade-fee?instType=SWAP"
               f"&instFamily={self.instrument['instrument_id'].split('-SWAP')[0]}")
        for attempt in range(3):
            try:
                headers = self.get_private_headers('GET', way)
                headers.update(self.headers)
                resp = requests.get(url=self.BASE_URL + way, headers=headers, timeout=10).json()
                if resp.get('code') != '0' or not resp.get('data'):
                    raise ValueError(f"trade-fee error: {resp.get('msg')} {resp}")
                row = resp['data'][0]
                maker_raw = row.get('makerU') or row.get('maker')
                taker_raw = row.get('takerU') or row.get('taker')
                maker = -float(maker_raw)
                taker = -float(taker_raw)
                if not (-0.0005 <= maker < 0.002 and -0.0005 <= taker < 0.002):
                    raise ValueError(f"trade-fee out of sane range: maker={maker_raw} taker={taker_raw}")
                # Unconditional: smoke checks grep for this line; when the
                # fetched tier equals the defaults a change-only print is
                # indistinguishable from a silent failure.
                self.print(f"FEE RATES from exchange: maker {self.fee_maker} -> {maker}, "
                           f"taker {self.fee_taker} -> {taker}")
                self.fee_maker = maker
                self.fee_taker = taker
                return
            except Exception as e:
                self.print(f"WARN update_fee_rates attempt {attempt + 1}/3 failed: {e!r}")
                time.sleep(1)
        self.print(f"WARN: update_fee_rates FAILED after 3 tries — keeping hardcoded "
                   f"maker={self.fee_maker} taker={self.fee_taker}; PnL accounting may be off")

    # NOTE 2026-06-10: @try_exc_regular removed on purpose. The decorator
    # swallowed the strict ValueError below and returned None — silently
    # neutralising the no-silent-fallback policy this function implements.
    def fit_price(self, price):
        # STRICT: no silent NaN/Inf/None fallback. Invalid price = upstream
        # bug (broken prediction, broken anchor formula, corrupted WS data).
        # Fail loudly — masking with 0.0 hides root cause and lets bot
        # place/compare orders against phantom quote. See memory:
        # feedback_no_silent_fallbacks. Past incident: 27 rows with
        # NULL trend_strength_short in prod pred_cache went unnoticed
        # because fit_price silently coerced NaN anchor → 0.0 order price.
        if price is None:
            raise ValueError("fit_price: price is None — refuse to fabricate a value")
        try:
            pf = float(price)
        except (TypeError, ValueError) as e:
            raise ValueError(f"fit_price: non-numeric price={price!r} ({e})")
        import math
        if math.isnan(pf) or math.isinf(pf):
            raise ValueError(f"fit_price: NaN/Inf price={pf} — upstream bug")
        tick_size = self.instrument['tick_size']
        price_precision = self.instrument['price_precision']
        rounded_price = round(pf / tick_size) * tick_size
        return round(rounded_price, price_precision)

    def _contracts_to_coin(self, contracts):
        # Exact conversion of the exchange-native position: 'pos' is in
        # CONTRACTS; coin = contracts / contract_value (contract_value =
        # contracts per coin, see place_trigger_algo_order sz_body). Decimal
        # over str-reprs — same discipline as fit_size. STRICT: empty/invalid
        # input raises (no silent fallbacks). Sign is preserved.
        if contracts is None or contracts == '':
            raise ValueError("contracts_to_coin: empty 'pos' field — refuse to fabricate position")
        from decimal import Decimal
        return float(Decimal(str(contracts)) / Decimal(str(self.instrument['contract_value'])))

    # NOTE 2026-06-10: @try_exc_regular removed — same reason as fit_price.
    def fit_size(self, size):
        # STRICT: reject NaN/Inf/None instead of letting int(NaN) raise
        # an unhelpful ValueError deep in the rounding logic.
        if size is None:
            raise ValueError("fit_size: size is None")
        try:
            sf = float(size)
        except (TypeError, ValueError) as e:
            raise ValueError(f"fit_size: non-numeric size={size!r} ({e})")
        import math
        if math.isnan(sf) or math.isinf(sf):
            raise ValueError(f"fit_size: NaN/Inf size={sf}")
        quantity_precision = self.instrument['quantity_precision']
        step_size = self.instrument['step_size']
        # Decimal-exact truncation-toward-zero to lot step (ROUND_DOWN ==
        # old int() semantics, including negative amounts for shorts).
        # Two reasons:
        # 1) Compliance sim drivers used round-to-nearest -> systematic 1-lot
        #    live-vs-sim size divergence at step boundaries (sim 0.0009 vs
        #    live 0.0008 for sizes like 0.00089999). Floor is the canonical
        #    semantics (never send more size than computed); the stub in
        #    .claude/skills/compliance-test/scripts/03_run_simulator.py MUST
        #    stay in sync with this implementation.
        # 2) The old float path (int(sf / step) * step) truncates one step low
        #    when the division lands just under an integer (int(0.3 / 0.1) == 2).
        #    Verified safe for step=0.0001/BTC sizes, but not for coarser steps
        #    on other instruments — Decimal makes it exact for any step.
        from decimal import Decimal, ROUND_DOWN
        step_d = Decimal(str(step_size))
        precised_amount = float((Decimal(str(sf)) / step_d).to_integral_value(rounding=ROUND_DOWN) * step_d)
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
                elif connection_type == 'trigger_orders':
                    await loop.create_task(self._login(ws))
                    await asyncio.sleep(0.3)
                    await loop.create_task(self._subscribe_trigger_orders(ws))
                    # await loop.create_task(self._subscribe_orderbook(ws))
                elif connection_type == 'trades':
                    await loop.create_task(self._subscribe_public_trades(ws))
                    loop.create_task(self._update_new_candle())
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
            # elif channel == 'bbo-tbt':
            #     await self._update_orderbook(obj)
            elif channel == 'positions':
                await self._update_positions(obj)
            elif channel == 'trades-all':
                await self._update_public_trades(obj, loop)
            elif channel == 'orders-algo':
                await self._update_trigger_orders(obj, loop)

    @try_exc_async
    async def _update_new_candle(self):
        while True:
            await asyncio.sleep(0.003)
            await self._check_for_new_candle_end()
            now_mono = time.monotonic()
            if now_mono - self._tf_watchdog_monotonic >= 0.5:
                self._tf_watchdog_monotonic = now_mono
                await self._watch_closed_candles_freshness()

    @try_exc_async
    async def _watch_closed_candles_freshness(self):
        """Uses last_candle_update (ms) per TF — candle *open* time, same as _update_candles; no prediction_module.
        Next closed bar is due ~2×bar after that open → compare wall clock to last_open + 2*bar + grace."""
        if not self.bot or not self.bot.ready:
            return
        if self.bot._soft_reload_in_progress:
            return
        grace_ms = int(self.settings['CANDLE_STALE_GRACE_MS'])
        now_ms = int(time.time() * 1000)
        stale: list[str] = []
        for frame in ('short', 'medium', 'long', 'global'):
            minutes = int(self.timeframes.get(frame, 0) or 0)
            if minutes <= 0:
                continue
            last_open_ms = self.last_candle_update.get(frame)
            if last_open_ms is None:
                continue
            bar_ms = minutes * 60 * 1000
            if now_ms - last_open_ms > 2 * bar_ms + grace_ms:
                stale.append(frame)
            # self.print(f"CANDLE WATCHDOG: {frame} last open: {last_open_ms}, now: {now_ms}, bar: {bar_ms}, grace: {grace_ms}")
            # self.print(f"Formula if: {now_ms - last_open_ms} > {2 * bar_ms + grace_ms}")
        if not stale:
            return
        reason = f"stale WS candles: {','.join(stale)} (open+2×bar+{grace_ms}ms)"
        # soft_reload_candles_from_api was removed from MMBot — see main.py:47-50
        # ("currently disabled soft-reload codepath"). Calling it threw
        # AttributeError every watchdog tick on stale candles, polluting the
        # Alerts group. For now, log the watchdog event only; recovery relies
        # on WS reconnect. If real REST refetch is needed later, implement
        # MMBot.soft_reload_candles_from_api() and uncomment the await.
        self.print(f"CANDLE WATCHDOG: {reason} (soft reload disabled — waiting for WS recovery)")
        # await self.bot.soft_reload_candles_from_api(reason)

    @try_exc_async
    async def _check_for_new_candle_end(self):
        time_now_ms = time.time()
        # M2 (candle-close ordering, 2026-06-12): extend ALL closed frames
        # first, rebuild ONCE after. Calling count_order_web inside the loop
        # made the first rebuild of every :15/:30/:45/:00 minute run on stale
        # medium/long/global dfs (the long-TF trend_strength jumped within the
        # same minute at 10/10 hour boundaries of the 06-12 window — see
        # runs/compliance_20260612_184107_BTC/DIFF_60S.md mechanism 2).
        _rebuild_last_price = None
        for timeframe in ['second', 'short', 'medium', 'long', 'global']:
            time_gap = self.candles_seconds[timeframe]
            if time_now_ms > self.last_candle_ts[timeframe] + time_gap + .006:
                # Align rollover stamp to the TF period so local keys in
                # last_candles[tf] match exchange open-times. Without this
                # alignment time_now drifts by sub-period offsets and every
                # subsequent WS-close fires "Candle not found in last_candles".
                # Init already aligns (line 114); we just keep the invariant.
                period = self.candles_seconds[timeframe]
                time_now = (int(time_now_ms) // period) * period
                ts_candle = int(self.last_candle_ts[timeframe] * 1000)
                self.last_candle_ts[timeframe] = time_now
                # self.print(f"\nLOCAL candle {self.local_candle[0]}:")
                # self.print(f"open: {self.local_candle[1]}")
                # self.print(f"close: {self.local_candle[4]}")
                # self.print(f"high: {self.local_candle[2]}")
                # self.print(f"low: {self.local_candle[3]}")
                # self.print(f"volume_coin: {self.local_candle[5]}")
                # self.print(f"volume_usd: {self.local_candle[6]}")
                # self.print(f"new candle last update: {time_now_ms}\n")
                saved = self.local_candle[timeframe].copy()
                saved[0] = ts_candle
                if len(self.last_candles) > 100:
                    prev_ts = ts_candle - 1000
                    self.last_candles[timeframe] = {ts_candle: saved,
                                        prev_ts: self.last_candles[timeframe].get(prev_ts, [0]*8)}
                else:
                    self.last_candles[timeframe][ts_candle] = saved
                candle_to_count = Candle(saved)
                # self.candles.append(candle_to_count)
                ts_new = int(time_now * 1000)
                # On candle rollover, seed OHLC with the previous CLOSE (not the
                # previous O/H/L). If no trades arrive during the new bar, the
                # exchange returns O=H=L=C=last_traded_price; matching that
                # avoids spurious "Candles do not match" alerts on zero-volume
                # bars. As soon as the first trade arrives, the volume==0
                # branch in _update_public_trades resets O=H=L=px, so
                # bars-with-trades behaviour is unchanged.
                prev_close = self.local_candle[timeframe][4]
                self.local_candle[timeframe] = [ts_new,
                                    prev_close,
                                    prev_close,
                                    prev_close,
                                    prev_close,
                                    0,
                                    0,
                                    0]
                if timeframe == 'second':
                    if self.bot and self.bot.prediction and self.local_candle[timeframe][1] != 0:
                        self.bot.simulator.simulate_single_candle(candle_to_count, prediction=self.bot.prediction)
                else:
                    if not self.first_candle_processed[timeframe]:
                        continue
                    frame_name = self.frame_map[self.candles_minutes[timeframe]]
                    time_start = time.time()
                    self.bot.prediction_module.extend_dataframe_with_candle(candle_to_count, frame=frame_name, bot=self.bot)
                    self.print(f"extend_dataframe_with_candle time: {time.time() - time_start}")
                    # M2: defer the rebuild until every closed frame extended.
                    # last_price = the SHORT close when short closed (finest);
                    # higher-TF closes coincide with a short close anyway.
                    if frame_name == 'short' or _rebuild_last_price is None:
                        _rebuild_last_price = candle_to_count.close
        if _rebuild_last_price is not None and self.bot.ready:
            time_start = time.time()
            await self.bot.count_order_web(last_price=_rebuild_last_price)
            self.print(f"extend + count time: {time.time() - time_start}")
            # self.candles.insert(0, Candle(self.local_candle))
    
    @try_exc_async
    async def _update_public_trades(self, obj, loop):
        contract_value = self.get_contract_value()
        for trade in obj['data']:
            # self.print(f"public trades ping: {round(ping, 5)}")
            px = float(trade['px'])
            sz = float(trade['sz'])
            sz_coin = sz / contract_value
            sz_usd = sz_coin * px
            for timeframe in ['second', 'short', 'medium', 'long', 'global']:
                if self.local_candle[timeframe][5] == 0:
                    self.local_candle[timeframe][1] = px
                    self.local_candle[timeframe][2] = px
                    self.local_candle[timeframe][3] = px
                else:
                    if px > self.local_candle[timeframe][2]:
                        self.local_candle[timeframe][2] = px
                    if px < self.local_candle[timeframe][3]:
                        self.local_candle[timeframe][3] = px
                self.local_candle[timeframe][5] += sz_coin
                self.local_candle[timeframe][6] += sz_usd
                self.local_candle[timeframe][4] = px
                self.local_candle[timeframe][7] += 1
            if self.last_trade_px != px:
                    # if self.bot:
                    #     await self.bot.check_for_triggers(px)
                    #     await asyncio.sleep(0)
                self.last_trade_px = px
                
        # self.print(f"local candle: {self.local_candle}")
            # ts_trade = float(trade['ts']) / 1000
            # self.print(f"public trades ping: {time.time() - ts_trade}\n")
        # self.print(f"public trades: {obj['data'][0]}")

    @try_exc_async
    async def _update_orderbook(self, obj):
        orderbook = obj['data'][0]
        ts_ms = time.time()
        # if self.orderbook and ts_ms - self.orderbook['ts_ms'] > 0.5:
        #     loop.create_task(self.telegram.async_send_message(f"OB update pause: {ts_ms - self.orderbook['ts_ms']} sec", TG_Groups.Alerts))
        #     await asyncio.sleep(0)
        ts_ob = float(orderbook['ts']) / 1000
        if ts_ob - ts_ms > 0.05:
            self.print(f"OB update pause: {ts_ob - ts_ms} sec")
            return
        # self.print(f"orderbook ping: {ts_ms - ts_ob}")
        last_ask = self.orderbook.get('ask_price', None)
        last_bid = self.orderbook.get('bid_price', None)
        # self.print(f"update orderbook ping, sec: {ts_ms - ts_ob}")
        orderbook = {'ask_price': float(orderbook['asks'][0][0]),
                    'bid_price': float(orderbook['bids'][0][0])}
        # new_candle = self._update_new_candle(orderbook, new_candle)
        # self.print(f"ask: {self.orderbook['asks'][0][0]}")
        # self.print(f"bid: {self.orderbook['bids'][0][0]}")
        # self.print(f"ping: {ts_ms - ts_ob}\n")
        if self.bot:
            if last_ask != orderbook['ask_price'] or last_bid != orderbook['bid_price']:
                await self.bot.check_for_triggers(orderbook, ts_ob, ts_ms)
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
    def create_alert_message(candle, local_candle, timeframe_name):
        alert_message = f"\nCandles do not match\nwebsocket | local\n{timeframe_name.upper()}:"
        alert_message += f"\n{candle.timestamp} | {local_candle[0]}"
        alert_message += f"\n{candle.open} | {local_candle[1]}"
        alert_message += f"\n{candle.high} | {local_candle[2]}"
        alert_message += f"\n{candle.low} | {local_candle[3]}"
        alert_message += f"\n{candle.close} | {local_candle[4]}"
        alert_message += f"\n{round(float(candle.volume_coin), 6)} | {round(local_candle[5], 6)}"
        alert_message += f"\n{round(float(candle.volume_usd), 2)} | {round(local_candle[6], 2)}"
        alert_message += f"\nUpdates, num: {local_candle[7]}"
        # alert_message += f"\nAvg ping: {self.avg_ping}"
        return alert_message

    @staticmethod
    def get_timeframe_from_channel(channel):
        channel.split('candle')[1]

    @try_exc_async
    async def compare_candles(self, candle_obj, timeframe_name):
        if last_candle := self.last_candles[timeframe_name].get(candle_obj.timestamp):
            match = True
            if last_candle[1] != candle_obj.open:
                match = False
            if last_candle[2] != candle_obj.high:
                match = False
            if last_candle[3] != candle_obj.low:
                match = False
            if last_candle[4] != candle_obj.close:
                match = False
            if match:
                return
            await self.telegram.async_send_message(self.create_alert_message(candle_obj, last_candle, timeframe_name), TG_Groups.Alerts)
        else:
            # Suppress Telegram noise on 1s "not found": last_candles[second] is
            # capped at 100 entries in _check_for_new_candle_end, so under load
            # WS-closed 1s candles may arrive after the local entry already got
            # evicted. This is expected, not an actual mismatch. Local print only.
            if timeframe_name == 'second':
                self.print(f"Candle {candle_obj.timestamp} not found in last_candles (1s, expected eviction)")
            else:
                await self.telegram.async_send_message(f"Candle {candle_obj.timestamp} not found in last_candles", TG_Groups.Alerts)

    @try_exc_async
    async def _update_candles(self, obj, loop):
        # last_ts = self.candles[0].timestamp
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
        # self.print(f"channel: {channel}")
        if not channel.startswith('candle'):
            return
        for candle in obj.get('data', []):
            confirm = candle[-1]
            is_closed = str(confirm) == '1'
            if not is_closed:
                continue
            # if self.bot:
            #     self.bot._check_cooldown()
            timeframe_str = channel.split('candle')[1]  # e.g. '1s', '3m'
            candle_obj = Candle([int(candle[0]), 
                                float(candle[1]), 
                                float(candle[2]), 
                                float(candle[3]), 
                                float(candle[4]), 
                                float(candle[6]), 
                                float(candle[7])])
            # OKX candle arrays include a "confirm" flag at the end (1 => candle closed).
            # Since we may receive many updates for the *same* candle, only act on close.
            ts_ms = self._to_ms(candle_obj.timestamp)
            tf_minutes = _tf_to_minutes(timeframe_str)
            short_minutes = int(self.timeframes['short'])
            timeframe_name = _get_timeframe_name(tf_minutes)
            # Keep 1s candles out of the SHORT-timeframe queue (we don't accumulate them).
            # Only append closed SHORT candles to this queue (main.py uses it for gap handling).
            if is_closed and tf_minutes == short_minutes:
                self.candles.append(candle_obj)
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
            self.last_candle_update[timeframe_name] = ts_ms
            loop.create_task(self.compare_candles(candle_obj, timeframe_name))
            if timeframe_str == '1s':
                # self.print(f"\WS candle {candle_obj.timestamp}:")
                # self.print(f"open: {candle_obj.open}")
                # self.print(f"close: {candle_obj.close}")
                # self.print(f"high: {candle_obj.high}")
                # self.print(f"low: {candle_obj.low}")
                # self.print(f"volume_coin: {candle_obj.volume_coin}")
                # self.print(f"volume_usd: {candle_obj.volume_usd}\n")
                if self.bot:
                    await self.bot.manage_stop_loss(candle_obj.close)
                    if self.bot.ready and self.bot.prediction:
                        if not self.first_count_done:
                            await self.bot.count_order_web(last_price=candle_obj.close)
                            self.first_count_done = True
                continue
            if self.bot and getattr(self.bot, 'prediction_module', None):
                frame_name = self.frame_map[self.candles_minutes[timeframe_name]]
                # STARTUP-GAP HEAL: run the CSV append / gap-backfill path BEFORE
                # the first-candle extend. append_candle_to_csv detects a gap
                # (CSV last ts vs this candle) and, when ready, REST-backfills +
                # _resync_frames_after_backfill, which advances
                # last_index_by_frame to current on ALL frames. Bootstrap leaves
                # last_index on the last closed candle at start time, so the
                # first live candle is a gap and extend_dataframe_with_candle
                # raises. That raise propagates out of _update_candles
                # (try_exc_async swallows it), skipping the append/backfill that
                # used to sit below — so last_index stayed frozen and the
                # clock-based candle roller (_check_for_new_candle_end) re-raised
                # "non-monotonic candle timestamp" every period until a later WS
                # candle finally backfilled. Healing first breaks that startup
                # cascade on the very first candle. Steady state is unchanged:
                # first_candle_processed is set once per process, so this only
                # reorders the single first-candle path.
                if frame_name == 'short':
                    self.bot.append_candle_to_csv(candle_obj)
                if not self.first_candle_processed[timeframe_name]:
                    self.first_candle_processed[timeframe_name] = True
                    time_start = time.time()
                    self.bot.prediction_module.extend_dataframe_with_candle(candle_obj, frame=frame_name, bot=self.bot)
                    self.print(f"extend_dataframe_with_candle time: {time.time() - time_start}")
                    if self.bot.ready:
                        await self.bot.count_order_web(last_price=candle_obj.close)
                    self.print(f"extend + count time: {time.time() - time_start}")
            self.last_candle_update[timeframe_name] = ts_ms
            if timeframe_str == '3m' and self.symbol == 'BTC':
                balance = self.get_balance()
                loop.create_task(
                    self.telegram.balances_and_positions_message(self.all_positions, balance)
                )
  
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
                # Native-position fix (root 2): for OUR instrument use the
                # exact contracts->coin conversion instead of the lossy
                # notionalUsd/markPx estimate (kept above only for the
                # all_positions overview of other instruments).
                amount = self._contracts_to_coin(position['pos'])
                if float(position['pos']) <= 0:
                    amount = -abs(amount)
                # Check if orderbook has required keys before accessing
                if float(position['pos']) > 0:
                    real_pnl = (mark_px - float(position['avgPx'])) * amount
                else:
                    real_pnl = (float(position['avgPx']) - mark_px) * abs(amount)
                # self.print(f"{mark_px=} {position['avgPx']=} {real_pnl=} {amount=}")
                self.position = {'side': 'LONG' if float(position['pos']) > 0 else 'SHORT',
                                'amount_usd': amount_usd,
                                'amount': amount,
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
    async def _subscribe_trigger_orders(self, ws):
        msg = {"id": self.id_generator(),
                "op": "subscribe",
                "args": [{"channel": "orders-algo",
                        "instType": "SWAP",
                        "instFamily": self.instrument['instrument_id'].split('-SWAP')[0],
                        "instId": self.instrument['instrument_id']}]}
        await ws.send_json(msg)

    @try_exc_async
    async def _subscribe_candles(self, ws):
        # Subscribe to all candle streams we need directly (no streaming aggregation).
        # OKX candle channels are like: candle1s, candle3m, candle15m, candle1H, candle1D.
        inst_id = self.instrument['instrument_id']
        wanted_minutes = {
            int(self.timeframes['second']),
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
                    "channel": "trades-all",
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
                    except Exception as e:
                        # QueueEmpty is the NORMAL idle path of get_nowait()
                        # polling (~1k/s) — logging it floods the log at
                        # ~60 KB/s. Everything else is a real error.
                        if not isinstance(e, asyncio.QueueEmpty):
                            self.print(f"orders_processing_loop error: {e!r}")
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
                        {"instIdCode": self.instrument['instrument_id_code'],
                        "ordId": order_id}]}
        elif client_id:
            data = {"id": self.id_generator(),
                    "op": "cancel-order",
                    "args": [
                        {"instIdCode": self.instrument['instrument_id_code'],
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
            self.print(f"order cancelled: {response['data']}")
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
                        "instIdCode": self.instrument['instrument_id_code'],
                        "tdMode": "cross",
                        "sz": sz_body,
                        "ordType": "market",
                        'reduceOnly': 'true' if reduceOnly == True else 'false'}]}
        else:   
            msg = {"id": local_id,
                "op": "order",
                "args": [{"side": side,
                            "instIdCode": self.instrument['instrument_id_code'],
                            "tdMode": "cross",
                            "sz": sz_body,
                            "ordType": "limit",
                            "px": self.convert_order_price_to_string(price),
                            'reduceOnly': 'true' if reduceOnly == True else 'false'}]}
        if client_id:
            msg['args'][0]['clOrdId'] = str(client_id)
        self.print(f"Sending order {msg}\n")
        try:
            await self.orders_ws.send_json(msg)
            response = await self.orders_ws.receive()
            response = json.loads(response.data)
        except Exception as e:
            self.print(f"error send order: {e}")
            self.restart_ws = True
            return
        if response.get('id'):
            self.print(f"order sent: {response['data']}")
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
        self.print(f"check_ghost_orders started")
        now_mono = time.monotonic()
            # Keep this slightly under 15s (ping interval) to avoid drift corner cases
        if now_mono - self._last_ghost_check_mono < 14.0:
            return
        self._last_ghost_check_mono = now_mono
        valid_orders = [str(o.client_id) for o in self.bot.bid_orders + self.bot.ask_orders]
        if self.bot.take_profit_order['client_id']:
            valid_orders.append(str(self.bot.take_profit_order['client_id']))
        all_orders = await self._get_all_orders_async()
        self.print(f"all_orders: {len(all_orders)}")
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
            for o in self.bot.bid_orders[self.web_depth:]:
                if o.placed and not o.order_subtype.startswith('trigger'):
                    o.placed = False
                    ghost_orders.append(Order(client_id=o.client_id))
                    o.client_id = self.get_client_id()
            for o in self.bot.ask_orders[self.web_depth:]:
                if o.placed and not o.order_subtype.startswith('trigger'):
                    o.placed = False
                    ghost_orders.append(Order(client_id=o.client_id))
                    o.client_id = self.get_client_id()
        if len(ghost_orders) > 0:
            queue.put_nowait(('batch_orders_cancel', ghost_orders))
            message = f"cancelled {len(ghost_orders)} ghost orders"
            self.print(message)
            # loop.create_task(self.telegram.async_send_message(message, TG_Groups.Alerts))
        # Algo (trigger) orders live on a separate OKX endpoint and are NOT
        # returned by orders-pending, so the loop above can never see them.
        # Fetch orders-algo-pending and cancel any algo order whose
        # algoClOrdId is unknown to the bot (ghost after a missed WS event,
        # failed cancel, or bot restart).
        algo_orders = await self._get_all_algo_orders_async()
        ghost_algo_ids = []
        for algo_id, order in (algo_orders or {}).items():
            if order['market'].startswith(self.symbol):
                if order.get('client_id') not in valid_orders:
                    ghost_algo_ids.append(algo_id)
        for algo_id in ghost_algo_ids:
            # cancel_trigger_algo_order is sync REST — run in executor so the
            # WS loop is not blocked for the duration of the HTTP call.
            await loop.run_in_executor(
                None, lambda aid=algo_id: self.cancel_trigger_algo_order(order_id=aid))
        if ghost_algo_ids:
            self.print(f"cancelled {len(ghost_algo_ids)} ghost ALGO orders: {ghost_algo_ids}")
        # Periodic position resync: local position is updated incrementally
        # from WS fills only; a missed fill (WS reconnect, dropped message)
        # desyncs it until restart — SL/TP then act on a wrong size. Every
        # 4th ghost cycle (~1 min) adopt the REST truth, but only in a quiet
        # window (no position change for >=5s) so we don't race an in-flight
        # fill that REST hasn't reflected yet.
        self._pos_resync_counter += 1
        if self._force_pos_resync or self._pos_resync_counter >= 4:
            self._pos_resync_counter = 0
            self._force_pos_resync = False
            try:
                last_change_ms = float(self.position.get('last_change_time') or 0)
            except (TypeError, ValueError):
                last_change_ms = 0
            if time.time() * 1000 - last_change_ms >= 5000:
                # Snapshot local amount BEFORE the REST round-trip: if a WS
                # fill lands while the request is in flight, the post-fetch
                # local amount won't match the snapshot and we skip the cycle
                # instead of overwriting fresh local state with a stale REST
                # snapshot. last_change_time alone is not a sufficient guard:
                # _update_trigger_orders mutates amount without bumping it.
                local_amt_before = float(self.position.get('amount') or 0)
                fresh = await loop.run_in_executor(None, self.get_http_position)
                if fresh:
                    local_amt = float(self.position.get('amount') or 0)
                    rest_amt = float(fresh.get('amount') or 0)
                    if local_amt != local_amt_before:
                        self.print(f"POSITION RESYNC skipped: fill during REST fetch "
                                   f"({local_amt_before} -> {local_amt})")
                    elif abs(rest_amt - local_amt) >= float(self.instrument['step_size']):
                        msg = (f"POSITION RESYNC: local {local_amt} -> REST {rest_amt} "
                               f"(missed fill?) — adopting REST state")
                        self.print(msg)
                        self.position.update(fresh)
                        try:
                            loop.create_task(self.telegram.async_send_message(msg, TG_Groups.Alerts))
                        except Exception:
                            pass

    @try_exc_async
    async def _ping(self, ws, loop, queue):
        while True:
            try:
                await ws.ping()
                if self.bot and queue != None:
                    await self.check_ghost_orders(queue, loop)
            except Exception as e:
                self.print(f"_ping error: {e!r}")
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
                    time.sleep(10)
                    continue

    @try_exc_async
    async def _get_all_algo_orders_async(self):
        # Pending algo orders — separate endpoint from orders-pending, and
        # ordType is a REQUIRED single-value filter, so we query both types
        # the bot places: 'trigger' (trigger_open via place_trigger_algo_order
        # type='trigger') and 'conditional' (trigger_close via type='stop_loss').
        # Single attempt per type per ghost-check cycle: on error skip that
        # type and let the next cycle (>=14s later) retry — a missing type
        # only DELAYS a ghost sweep, it can never cancel a valid order.
        reformated_orders = dict()
        for ord_type in ('trigger', 'conditional'):
            way = f'/api/v5/trade/orders-algo-pending?ordType={ord_type}'
            headers = self.get_private_headers('GET', way)
            async with aiohttp.ClientSession() as session:
                try:
                    async with session.get(url=self.BASE_URL + way, headers=headers) as response:
                        data = await response.json()
                except Exception as e:
                    self.print(f"error get algo orders ({ord_type}): {e}")
                    continue
            if data.get('code') != '0':
                self.print(f"error get algo orders ({ord_type}): {data.get('msg')} {data}")
                continue
            for order in data.get('data', []):
                reformated_orders[order['algoId']] = {
                    'market': order.get('instId', ''),
                    'client_id': order.get('algoClOrdId') or '',
                }
        return reformated_orders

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
    def get_algo_order_status(self, order: dict) -> str:
        """Map ``orders-algo`` push ``state`` to :class:`OrderStatus` values.
        See OKX WS Algo orders channel: live, effective, canceled, order_failed, etc."""
        state = (order.get('state') or '').strip()
        if state == 'live':
            return OrderStatus.NEW
        if state == 'effective':
            return OrderStatus.FULLY_EXECUTED
        if state == 'partially_effective':
            return OrderStatus.PARTIALLY_EXECUTED
        if state == 'canceled':
            asz = float(order.get('actualSz') or 0)
            return OrderStatus.PARTIALLY_EXECUTED if asz > 0 else OrderStatus.NOT_EXECUTED
        if state in ('order_failed', 'partially_failed'):
            return OrderStatus.NOT_EXECUTED
        return OrderStatus.NEW

    @try_exc_regular
    def reformat_algo_order(self, order: dict) -> dict:
        """Normalize ``orders-algo`` payload to the same shape as :meth:`reformat_order`."""
        contract_value = self.get_contract_value()
        status = self.get_algo_order_status(order)
        u_time = order.get('uTime') or order.get('cTime') or '0'
        try:
            u_ms = int(u_time)
        except (TypeError, ValueError):
            u_ms = 0

        fact_price = float(order.get('actualPx') or 0) if order.get('actualPx') not in (None, '') else 0.0
        actual_sz_contracts = float(order.get('actualSz') or 0) if order.get('actualSz') not in (None, '') else 0.0
        factual_amount_coin = actual_sz_contracts / contract_value if contract_value else 0.0
        usd_size = actual_sz_contracts * fact_price / contract_value if contract_value and fact_price else 0.0
        real_fee = 0.0

        ord_px_raw = order.get('ordPx')
        ord_px_s = str(ord_px_raw).strip() if ord_px_raw is not None else ''
        if ord_px_s and ord_px_s != '-1':
            try:
                expect_price = float(ord_px_s)
            except ValueError:
                expect_price = 0.0
        else:
            expect_price = 0.0
        for key in ('triggerPx', 'tpTriggerPx', 'slTriggerPx', 'last'):
            raw = order.get(key)
            if raw not in (None, ''):
                try:
                    expect_price = float(raw)
                    break
                except ValueError:
                    continue

        sz_raw = order.get('sz') or '0'
        try:
            sz_contracts = float(sz_raw)
        except (TypeError, ValueError):
            sz_contracts = 0.0
        if expect_price > 0 and sz_contracts:
            expect_amount_usd = expect_price * sz_contracts / contract_value if contract_value else 0.0
        else:
            expect_amount_usd = usd_size

        child_ord_id = (order.get('ordId') or '').strip()
        if not child_ord_id:
            oid_list = order.get('ordIdList') or []
            if isinstance(oid_list, list) and oid_list:
                child_ord_id = str(oid_list[0])
        if not child_ord_id:
            lo = order.get('linkedOrd') or {}
            if isinstance(lo, dict) and lo.get('ordId'):
                child_ord_id = str(lo['ordId'])
        if not child_ord_id:
            child_ord_id = str(order.get('algoId') or '')

        client_raw = (order.get('clOrdId') or order.get('algoClOrdId') or '').strip()
        ord_type_algo = (order.get('ordType') or '').lower()
        if ord_px_s == '-1' or (not ord_px_s and ord_type_algo in ('trigger', 'conditional', 'oco')):
            reported_type = 'market'
        else:
            reported_type = 'limit'

        return {
            'datetime_exchange': datetime.datetime.fromtimestamp(u_ms / 1000, datetime.timezone.utc),
            'timestamp': pd.Timestamp(u_ms),
            'timestamp_ms': u_ms / 1000,
            'local_timestamp': pd.Timestamp.now(),
            'order_id': child_ord_id,
            'status': status,
            'side': (order.get('side') or 'buy').lower(),
            'market': order.get('instId', ''),
            'expect_price': expect_price,
            'expect_amount_coin': sz_contracts / contract_value if contract_value else 0.0,
            'expect_amount_usd': expect_amount_usd,
            'factual_price': fact_price,
            'factual_amount_coin': factual_amount_coin,
            'factual_amount_usd': usd_size,
            'factual_fee': real_fee,
            'client_id': client_raw,
            'order_type': reported_type,    
            'algo_id': str(order.get('algoId') or ''),
            'algo_ord_type': order.get('ordType', ''),
        }

    @try_exc_regular
    def get_contract_value(self):
        return self.instrument['contract_value']

    @staticmethod
    def _rest_client_id_for_fills(order: dict) -> str:
        """Prefer ``algoClOrdId`` — child market orders use ``clOrdId`` like ``O3434...``."""
        ac = (order.get('algoClOrdId') or '').strip()
        if ac:
            return ac
        return (order.get('clOrdId') or '').strip()

    @staticmethod
    def _client_id_int_for_sent_map(client_id_str) -> int | None:
        if client_id_str is None or client_id_str == '':
            return None
        s = str(client_id_str).strip()
        if s.isdigit():
            return int(s)
        try:
            return int(s)
        except ValueError:
            return None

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
            'client_id': self._rest_client_id_for_fills(order),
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
        # Defensive: missing/None reason → 'Unknown' so insert_deal's
        # limit-order classification can pick it up (Telegram must never
        # see `reason: None`).
        reason = sent_data.get('reason') or 'Unknown'
        if self.bot:
            tp_cl_id = self.bot.take_profit_order.get('client_id')
            sl_cl_id = self.bot.stop_loss_order.get('client_id')
            if client_id_int is not None:
                try:
                    cid = int(client_id_int)
                    if tp_cl_id is not None and cid == int(tp_cl_id):
                        reason = 'take_profit'
                    elif sl_cl_id is not None and cid == int(sl_cl_id):
                        reason = 'stop_loss'
                except (TypeError, ValueError):
                    pass
            self.print(f"reason: {reason}")
            self.print(f"tp_cl_id: {tp_cl_id}")
            self.print(f"sl_cl_id: {sl_cl_id}")
            self.print(f"client_id_int: {client_id_int}")
        return reason

    @staticmethod
    def _avg_entry_after_fill(
        q_old: float,
        e_old: float,
        side: str,
        fill_qty: float,
        fill_px: float,
        q_new: float,
    ) -> float:
        """Update average entry when position size is adjusted locally (+ long, − short)."""
        eps = 1e-12
        if fill_qty <= 0 or fill_px <= 0:
            return e_old
        if abs(q_new) < eps:
            return 0.0
        if abs(q_old) < eps:
            return float(fill_px)
        same_side = (q_old > eps and q_new > eps) or (q_old < -eps and q_new < -eps)
        abs_inc = abs(q_new) > abs(q_old) + eps
        if same_side and abs_inc:
            if q_old > 0:
                return (q_old * e_old + fill_qty * fill_px) / q_new
            return (abs(q_old) * e_old + fill_qty * fill_px) / abs(q_new)
        if same_side:
            return e_old
        return float(fill_px)

    @try_exc_async
    async def _update_orders(self, obj, loop):
        if obj.get('data') and obj.get('arg'):
            for order in obj.get('data'):
                if order.get('algoId') != '':
                    # Child order of a triggered algo: NOT recorded as a deal
                    # here (the orders-algo path is the recorder), but this is
                    # the ONLY push carrying its real fill VWAP (avgPx) + fee.
                    # Stash by child ordId so _update_trigger_orders writes the
                    # true price instead of actualPx. avgPx is cumulative, so
                    # the latest push per ordId is the final VWAP.
                    _cid = (order.get('ordId') or '').strip()
                    _avg = float(order.get('avgPx') or 0) if order.get('avgPx') not in (None, '') else 0.0
                    if _cid and _avg > 0:
                        self._algo_child_px[_cid] = {
                            'avgPx': _avg,
                            'fee': abs(float(order.get('fee') or 0) or 0.0)}
                        if len(self._algo_child_px) > 2000:
                            self._algo_child_px.pop(next(iter(self._algo_child_px)), None)
                    continue
                result = self.reformat_order(order)
                if result['factual_amount_coin']:
                    self.print(f"{order=}")
                    to_print = '\n'.join([f'    {str(x)}: {str(y)}' for x, y in result.items()])
                    self.print(f"update executed order:\n{to_print}\n")
                    client_id_int = self._client_id_int_for_sent_map(result['client_id'])
                    if client_id_int is not None and self.bot:
                        sent_data = self.bot.sent_orders_exp_px.get(
                            client_id_int, {'price': 0, 'reason': 'Unknown', 'timestamp': 0})
                    else:
                        sent_data = {'price': 0, 'reason': 'Exchange triggered', 'timestamp': 0}
                    expect_price = sent_data['price']
                    reason = self.get_order_subtype(sent_data, client_id_int) or 'Unknown'
                    # ping-fix: legacy/unknown senders have timestamp 0 — a raw
                    # fill-epoch "ping" is garbage; report 0.0 like the algo
                    # path does (okx.py _update_trigger_orders fallback).
                    ping = (result['timestamp_ms'] - sent_data['timestamp']) if sent_data.get('timestamp') else 0.0
                    q_old = float(self.position['amount'])
                    e_old = float(self.position.get('entry_price') or 0.0)
                    fill_q = float(result['factual_amount_coin'])
                    fill_px = float(result['factual_price'])
                    if fill_px <= 0:
                        fill_px = float(result.get('expect_price') or 0.0)
                    if result['side'] == 'buy':
                        self.position['amount'] = self.position['amount'] + result['factual_amount_coin']
                        self.position['amount_usd'] = self.position['amount_usd'] + result['factual_amount_usd']
                    else:
                        self.position['amount'] = self.position['amount'] - result['factual_amount_coin']
                        self.position['amount_usd'] = self.position['amount_usd'] - result['factual_amount_usd']
                    q_new = float(self.position['amount'])
                    self.position['entry_price'] = self._avg_entry_after_fill(
                        q_old, e_old, result['side'], fill_q, fill_px, q_new
                    )
                    if expect_price == 0 or expect_price is None:
                        self.print(f"expect price is 0 for order {result['client_id']}")
                        # self.print(f"{self.bot.sent_orders_exp_px=}")
                        expect_price = result['expect_price']
                    deal_row = {**result, 'factual_price': fill_px or result.get('factual_price') or 0}
                    loop.create_task(
                        self.database.insert_deal(deal_row, self.position, self.get_balance(), expect_price, ping, reason))
                    await asyncio.sleep(0)
                    if self.bot and result['status'] == OrderStatus.FULLY_EXECUTED:
                        if self.bot.stop_loss_order.get('client_id') is not None and str(
                            self.bot.stop_loss_order['client_id']
                        ) == str(result['client_id']):
                            self.bot.stop_loss_order = {
                                'client_id': None, 'price': None, 'size': None, 'side': None}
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
    def _algo_ws_storage_key(self, order: dict) -> str:
        """Stable dict key for ``self.orders`` when ``ordId`` may be empty on algo updates."""
        oid = (order.get('ordId') or '').strip()
        if oid:
            return oid
        oid_list = order.get('ordIdList') or []
        if isinstance(oid_list, list):
            for x in oid_list:
                xs = str(x).strip() if x is not None else ''
                if xs:
                    return xs
        lo = order.get('linkedOrd') or {}
        if isinstance(lo, dict) and lo.get('ordId'):
            return str(lo['ordId'])
        return str(order.get('algoId') or '')

    @try_exc_async
    async def _update_trigger_orders(self, obj, loop):
        """Algo-order pushes (``orders-algo``): mirror :meth:`_update_orders` using :meth:`reformat_algo_order`."""
        if not getattr(self, 'database', None):
            self.print("orders-algo: database not initialized yet, skip")
            return
        if not obj.get('data') or not obj.get('arg'):
            return
        # self.print(f"orders-algo update: {obj.get('data')}")
        for order in obj.get('data'):
            result = self.reformat_algo_order(order)
            storage_key = self._algo_ws_storage_key(order)
            if not storage_key:
                self.print(f"orders-algo: skip row without algoId/ordId {order}")
                continue
            if result['factual_amount_coin']:
                # Use the child order's real fill VWAP (avgPx, captured from the
                # 'orders' channel) instead of the algo's actualPx (trigger
                # reference). actualPx understated trigger_open entry prices and
                # inflated the daily report's replayed PnL (reconciliation
                # 2026-06-18: -8.55 USD on a single day). Drives BOTH the
                # recorded deal price and the local entry_price below, kept
                # consistent. Loud fallback (never silent) if the child push
                # hasn't landed yet — worst case == prior behaviour + a warning.
                _child = self._algo_child_px.get(result['order_id'])
                if _child and _child.get('avgPx', 0) > 0:
                    result['factual_price'] = _child['avgPx']
                    result['factual_amount_usd'] = result['factual_amount_coin'] * _child['avgPx']
                    if _child.get('fee'):
                        result['factual_fee'] = _child['fee']
                else:
                    self.print(f"WARN algo fill {result['order_id']}: child avgPx not seen, "
                               f"recording actualPx={result['factual_price']} (may inflate PnL)")
                self.print(f"orders-algo {storage_key}: {order.get('state')} actualPx={order.get('actualPx')} actualSz={order.get('actualSz')}")
                to_print = '\n'.join([f'    {str(x)}: {str(y)}' for x, y in result.items()])
                self.print(f"update executed algo order:\n{to_print}\n")
                client_id_int = self._client_id_int_for_sent_map(result['client_id'])
                if client_id_int is not None and self.bot:
                    sent_data = self.bot.sent_orders_exp_px.get(
                        client_id_int, {'price': 0, 'reason': 'Unknown', 'timestamp': 0})
                else:
                    sent_data = {'price': 0, 'reason': 'Exchange triggered', 'timestamp': 0}
                expect_price = sent_data['price']
                reason = self.get_order_subtype(sent_data, client_id_int) or 'Unknown'
                try:
                    ping = float(result['timestamp_ms']) - float(sent_data['timestamp'])
                except (TypeError, ValueError):
                    ping = 0.0
                q_old = float(self.position['amount'])
                e_old = float(self.position.get('entry_price') or 0.0)
                fill_q = float(result['factual_amount_coin'])
                fill_px = float(result['factual_price'])
                if fill_px <= 0:
                    fill_px = float(result.get('expect_price') or 0.0)
                if result['side'] == 'buy':
                    self.position['amount'] = self.position['amount'] + result['factual_amount_coin']
                    self.position['amount_usd'] = self.position['amount_usd'] + result['factual_amount_usd']
                else:
                    self.position['amount'] = self.position['amount'] - result['factual_amount_coin']
                    self.position['amount_usd'] = self.position['amount_usd'] - result['factual_amount_usd']
                q_new = float(self.position['amount'])
                self.position['entry_price'] = self._avg_entry_after_fill(
                    q_old, e_old, result['side'], fill_q, fill_px, q_new)
                if expect_price == 0 or expect_price is None:
                    self.print(f"expect price is 0 for algo order client_id={result['client_id']}")
                    expect_price = result['expect_price']
                deal_row = {**result, 'factual_price': fill_px or result.get('factual_price') or 0}
                loop.create_task(
                    self.database.insert_deal(deal_row, self.position, self.get_balance(), expect_price, ping, reason))
                await asyncio.sleep(0)
                if self.bot and result['status'] == OrderStatus.FULLY_EXECUTED:
                    if self.bot.stop_loss_order.get('client_id') is not None and str(
                        self.bot.stop_loss_order['client_id']
                    ) == str(result['client_id']):
                        self.bot.stop_loss_order = {
                            'client_id': None, 'price': None, 'size': None, 'side': None}
                    self.bot.last_sent_order = result if result['order_type'] == 'limit' else None
                    loop.create_task(self.bot.update_order_web(result))
                    await asyncio.sleep(0)
                if result['status'] == OrderStatus.FULLY_EXECUTED:
                    self.orders.pop(storage_key, None)
                    continue
            if result['status'] == OrderStatus.NOT_EXECUTED:
                if result['client_id'] != '':
                    if self.bot and result['client_id'] == str(self.bot.take_profit_order.get('client_id')):
                        self.bot.take_profit_order = {'client_id': None, 'price': None, 'size': None, 'side': None}
                self.orders.pop(storage_key, None)
                continue
            self.orders[storage_key] = result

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
        # unique_candles = unique_candles.pop(-1)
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
        for candle in reversed(data['data']):
            # Do NOT drop fields. OKX returns (ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm)
            # and our Candle parser expects the full layout to map volumes correctly.
            # self.print(datetime.datetime.fromtimestamp(float(candle[0]) / 1000, datetime.timezone.utc))
            if int(candle[8]) == 1: # confirm flag
                candles.append(Candle([int(candle[0]), 
                                    float(candle[1]), 
                                    float(candle[2]), 
                                    float(candle[3]), 
                                    float(candle[4]), 
                                    float(candle[6]), 
                                    float(candle[7])]))
            # candles.append(Candle([int(candle[0]), 
            #                         float(candle[1]), 
            #                         float(candle[2]), 
            #                         float(candle[3]), 
            #                         float(candle[4]), 
            #                         float(candle[6]), 
            #                         float(candle[7])]))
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
        wst_candles = threading.Thread(target=self._run_ws, args=['candles', 
                                                                  asyncio.new_event_loop(), 
                                                                  self.WS_CND])
        wst_candles.daemon = True
        wst_candles.start()
        # FIX 2026-05-26: removed a duplicate `wst_trades` thread that
        # subscribed to the same `WS_CND` 'trades' channel twice. Each
        # trade event therefore passed through _update_public_trades
        # twice, doubling `local_candle[timeframe][5/6]` accumulators
        # for medium/long/global timeframes. (short is overwritten on
        # rollover by the dedicated `candle1m` WS channel, so it appeared
        # correct at the 1m CSV level in exp 2 — that's why the bug was
        # invisible until we inspected medium-frame df_tails directly.)
        # Observed effect: prod's compute_data_df['medium'] had 2× volume
        # on every bar built post-start; bootstrap bars stayed at 1×. The
        # mix shifted POC/VAH/VAL_medium argmax and produced the medium-TF
        # cache divergence vs local sim. Verified by ratio analysis on
        # all unique medium bars in live trace JSONL: strictly binary
        # {1.0 bootstrap, 2.0 post-start} with OHLC identical to resample.
        wst_trades = threading.Thread(target=self._run_ws, args=['trades',
                                                                  asyncio.new_event_loop(),
                                                                  self.WS_CND])
        wst_trades.daemon = True
        wst_trades.start()
        wst_trigger_orders = threading.Thread(target=self._run_ws, args=['trigger_orders',
                                                                  asyncio.new_event_loop(), 
                                                                  self.WS_CND])
        wst_trigger_orders.daemon = True
        wst_trigger_orders.start()
        # Disabled: public_trades WS loop was only running a legacy 1s local-candle builder.
        # We already subscribe to candle1s in the candles WS.
        # wst_orderbook = threading.Thread(target=self._run_ws, args=['orderbook', 
        #                                                           uvloop.new_event_loop(), 
        #                                                           self.WS_PBL])
        # wst_orderbook.daemon = True
        # wst_orderbook.start()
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

    @try_exc_regular
    def get_algo_orders_list(self) -> list:
        """GET pending algo orders (trigger + conditional) for current SWAP ``instId``."""
        inst_id = self.instrument["instrument_id"]
        merged: list = []
        for ord_type in ("trigger", "conditional"):
            way = f"/api/v5/trade/orders-algo-pending?instType=SWAP&instId={inst_id}&ordType={ord_type}"
            headers = self.get_private_headers("GET", way)
            headers.update(self.headers)
            resp = requests.get(url=self.BASE_URL + way, headers=headers, timeout=30).json()
            self.print(
                f"get_algo_orders_list ordType={ord_type}: code={resp.get('code')} "
                f"n={len(resp.get('data') or [])}"
            )
            if resp.get("code") == "0" and resp.get("data"):
                merged.extend(resp["data"])
        return merged

    @try_exc_regular
    def cancel_all_algo_orders(self) -> list:
        """Cancel every pending row returned by :meth:`get_algo_orders_list`."""
        orders = self.get_algo_orders_list()
        results: list = []
        for order in orders:
            cid = (order.get("algoClOrdId") or "").strip()
            aid = (order.get("algoId") or "").strip()
            if cid:
                results.append(self.cancel_trigger_algo_order(client_id=cid))
            elif aid:
                results.append(self.cancel_trigger_algo_order(order_id=aid))
        self.print(f"cancel_all_algo_orders: submit cancel {len(results)} for {len(orders)} pending row(s)")
        return results

    @try_exc_regular
    def place_trigger_algo_order(self, side, sz_coin, trigger_px, client_id, type = 'trigger') -> dict:
        if side == OrderType.BID or side == "buy":
            side_s = "buy"
        elif side == OrderType.ASK or side == "sell":
            side_s = "sell"
        contract_value = self.get_contract_value()
        sz_body = str(round(float(sz_coin) * contract_value, 2))
        if type == 'stop_loss':
            body: dict = {
                "instId": self.instrument["instrument_id"],
                "tdMode": "cross",
                "side": side_s,
                "sz": sz_body,
                "ordType": "conditional",
                "slTriggerPx": self.convert_order_price_to_string(float(trigger_px)),
                'algoClOrdId': client_id,
                'reduceOnly': 'true',
                'slOrdPx': -1
            }
        elif type == 'trigger':
            body: dict = {
                "instId": self.instrument["instrument_id"],
                "tdMode": "cross",
                "side": side_s,
                "ordType": "trigger",
                "sz": sz_body,
                'algoClOrdId': client_id,
                "triggerPx": self.convert_order_price_to_string(float(trigger_px)),
                # "triggerPxType": "last",
                "orderPx": -1,
            }
        way = "/api/v5/trade/order-algo"
        body_json = json.dumps(body)
        headers = self.get_private_headers("POST", way, body_json)
        headers.update(self.headers)
        self.print(f"place_trigger_algo_order POST {way} body={body_json}")
        resp = requests.post(url=self.BASE_URL + way, headers=headers, data=body_json).json()
        self.print(f"place_trigger_algo_order response: {resp}")
        if resp.get("code") != "0":
            self.print(f"place_trigger_algo_order error: {resp.get('msg')} {resp}")
        return resp

    @try_exc_async
    async def place_trigger_algo_order_async(self, side, sz_coin, trigger_px, client_id, type='trigger') -> dict:
        # Async (aiohttp) mirror of place_trigger_algo_order for CONCURRENT grid
        # arming (asyncio.gather over the entry ladder). Stress test 2026-06-22:
        # 10 concurrent ~70ms vs ~600ms sequential, no rate-limit. Body/headers
        # are byte-identical to the sync path — keep in sync if that body changes.
        # The sync place_trigger_algo_order is left untouched.
        if side == OrderType.BID or side == "buy":
            side_s = "buy"
        elif side == OrderType.ASK or side == "sell":
            side_s = "sell"
        contract_value = self.get_contract_value()
        sz_body = str(round(float(sz_coin) * contract_value, 2))
        if type == 'stop_loss':
            body: dict = {
                "instId": self.instrument["instrument_id"],
                "tdMode": "cross",
                "side": side_s,
                "sz": sz_body,
                "ordType": "conditional",
                "slTriggerPx": self.convert_order_price_to_string(float(trigger_px)),
                'algoClOrdId': client_id,
                'reduceOnly': 'true',
                'slOrdPx': -1
            }
        elif type == 'trigger':
            body: dict = {
                "instId": self.instrument["instrument_id"],
                "tdMode": "cross",
                "side": side_s,
                "ordType": "trigger",
                "sz": sz_body,
                'algoClOrdId': client_id,
                "triggerPx": self.convert_order_price_to_string(float(trigger_px)),
                "orderPx": -1,
            }
        way = "/api/v5/trade/order-algo"
        body_json = json.dumps(body)
        headers = self.get_private_headers("POST", way, body_json)
        headers.update(self.headers)
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url=self.BASE_URL + way, headers=headers, data=body_json) as r:
                    resp = await r.json()
        except Exception as e:
            self.print(f"place_trigger_algo_order_async error: {e}")
            return {"code": "-1", "msg": str(e), "data": []}
        if resp.get("code") != "0":
            self.print(f"place_trigger_algo_order_async error: {resp.get('msg')} {resp}")
        return resp

    @try_exc_regular
    def cancel_trigger_algo_order(self, client_id = None, order_id = None) -> dict:
        inst = self.instrument["instrument_id"]
        if client_id:
            body = [{"instId": inst, "algoClOrdId": str(client_id)}]
        elif order_id:
            body = [{"instId": inst, "algoId": str(order_id)}]
        else:
            return {"code": "-1", "msg": "cancel_trigger_algo_order: client_id or order_id required", "data": []}
        way = "/api/v5/trade/cancel-algos"
        body_json = json.dumps(body)
        headers = self.get_private_headers("POST", way, body_json)
        headers.update(self.headers)
        self.print(f"cancel_trigger_algo_order POST {way} body={body_json}")
        resp = requests.post(url=self.BASE_URL + way, headers=headers, data=body_json).json()
        self.print(f"cancel_trigger_algo_order response: {resp}")
        if resp.get("code") != "0":
            self.print(f"cancel_trigger_algo_order error: {resp.get('msg')} {resp}")
        # Size-forensics root 1: cancel rejected with 51400 ("order already
        # filled") means the order we thought was cancellable has executed —
        # classic double-placement aftermath. Force a position resync on the
        # next ghost cycle instead of waiting out the минутный counter.
        for d in (resp.get('data') or []):
            if str(d.get('sCode')) == '51400':
                self.print(f"DOUBLE-FILL SUSPECT: cancel→51400 for "
                           f"{client_id or order_id} — forcing position resync")
                self._force_pos_resync = True
        return resp
    
    @try_exc_regular
    def amend_trigger_algo_order(self, new_px, new_sz, client_id = None, order_id = None) -> dict:
        """Amend trigger algo; ``order_id`` is OKX ``algoId`` (not child ``ordId``).
        ``new_sz`` is in coin, same as :meth:`place_trigger_algo_order` ``sz_coin``."""
        inst = self.instrument["instrument_id"]
        px_s = self.convert_order_price_to_string(new_px)
        contract_value = self.get_contract_value()
        sz_s = str(round(float(new_sz) * contract_value, 2))
        if client_id:
            body: dict = {
                "instId": inst,
                "algoClOrdId": str(client_id),
                "newSz": sz_s,
                "newTriggerPx": px_s,
                "newOrdPx": "-1",
            }
        elif order_id:
            body: dict = {
                "instId": inst,
                "algoId": str(order_id),
                "newSz": sz_s,
                "newTriggerPx": px_s,
                "newOrdPx": "-1",
            }
        else:
            return {"code": "-1", "msg": "amend_trigger_algo_order: client_id or order_id required", "data": []}
        way = "/api/v5/trade/amend-algos"
        body_json = json.dumps(body)
        headers = self.get_private_headers("POST", way, body_json)
        headers.update(self.headers)
        self.print(f"amend_trigger_algo_order POST {way} body={body_json}")
        resp = requests.post(url=self.BASE_URL + way, headers=headers, data=body_json).json()
        self.print(f"amend_trigger_algo_order response: {resp}")
        if resp.get("code") != "0":
            self.print(f"amend_trigger_algo_order error: {resp.get('msg')} {resp}")
        return resp

    @try_exc_regular
    def get_algo_order_details(self, algo_id=None, algo_cl_ord_id=None) -> dict:
        """GET /api/v5/trade/order-algo — returns ``data[0]`` with ``cTime`` / ``uTime`` (ms)."""
        if algo_id:
            way = f"/api/v5/trade/order-algo?algoId={algo_id}"
        elif algo_cl_ord_id:
            way = f"/api/v5/trade/order-algo?algoClOrdId={algo_cl_ord_id}"
        else:
            return {"code": "-1", "msg": "algo_id or algo_cl_ord_id required", "data": []}
        headers = self.get_private_headers("GET", way)
        headers.update(self.headers)
        resp = requests.get(url=self.BASE_URL + way, headers=headers, timeout=30).json()
        if resp.get("code") != "0":
            self.print(f"get_algo_order_details error: {resp.get('msg')} {resp}")
        return resp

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
                "instIdCode": self.instrument['instrument_id_code'],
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
            # side = 'sell' if order.order_side == OrderType.ASK else 'buy'
            # if side == 'sell' and ob['asks'][0][0] > order.price:
            #     continue
            # if side == 'buy' and ob['bids'][0][0] < order.price:
            #     continue
            sz_body = round(order.size * contract_value, 2)
            msg['args'].append({
                "instIdCode": self.instrument['instrument_id_code'],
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
                    msg['args'].append({'instIdCode': self.instrument['instrument_id_code'], 
                                        'ordId': order.order_id})
                    limit += 1
                    orders.remove(order)
                elif order.client_id != 0:
                    msg['args'].append({'instIdCode': self.instrument['instrument_id_code'], 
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
                "instIdCode": self.instrument['instrument_id_code'],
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
                "instIdCode": self.instrument['instrument_id_code'],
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

    @try_exc_regular
    def get_current_funding_rate(self, symbol: str = None) -> float | None:
        """Fetch current funding rate from OKX public API. Returns raw rate or None."""
        inst_id = symbol or self.symbol
        path = '/api/v5/public/funding-rate'
        params = {'instId': inst_id}
        resp = self.session.get(self.BASE_URL + path, params=params, timeout=5)
        data = resp.json()
        if data.get('code') == '0' and data.get('data'):
            return float(data['data'][0]['fundingRate'])
        self.print(f"Funding rate error: {data}")
        return None

def _algo_rest_latency_demo(client: OKXClient) -> None:
    """Create trigger algo → amend → cancel; print RTT and exchange timestamps vs local send time."""
    from time import perf_counter

    price = client.get_current_price()
    if not price:
        ob = client.get_orderbook_http()
        price = (ob["bids"][0][0] + ob["asks"][0][0]) / 2
    trigger_px = client.fit_price(price * 0.25)
    amended_px = client.fit_price(price * 0.26)
    sz_coin = client.fit_size(max(float(client.instrument["min_size"]), 0.001))
    client_id = str(int(time.time() * 1000))[-32:]

    print("[algo-test] --- place ---")
    t_send_ns = time.time_ns()
    t0 = perf_counter()
    resp = client.place_trigger_algo_order(OrderType.BID, sz_coin, trigger_px, client_id)
    t1 = perf_counter()
    print(f"[algo-test] place internal ping (HTTP RTT): {(t1 - t0) * 1000:.2f} ms")
    if resp.get("code") != "0" or not resp.get("data"):
        print(f"[algo-test] place failed: {resp}")
        return
    algo_id = resp["data"][0].get("algoId")
    print(f"[algo-test] place algoId={algo_id}")

    t2 = perf_counter()
    det = client.get_algo_order_details(algo_id=algo_id)
    t3 = perf_counter()
    print(f"[algo-test] GET order-algo internal ping: {(t3 - t2) * 1000:.2f} ms")
    row = (det.get("data") or [{}])[0]
    ctime = int(row.get("cTime") or 0)
    send_ms = t_send_ns / 1e6
    print(
        f"[algo-test] place: local_wall_ms≈{send_ms:.2f}, exchange cTime_ms={ctime}, "
        f"Δ≈{ctime - send_ms:.2f} ms (OKX ms vs local wall — includes clock skew)"
    )

    print("[algo-test] --- amend ---")
    t_send_amend_ns = time.time_ns()
    t4 = perf_counter()
    aresp = client.amend_trigger_algo_order(amended_px, sz_coin, client_id=client_id)
    t5 = perf_counter()
    print(f"[algo-test] amend internal ping (HTTP RTT): {(t5 - t4) * 1000:.2f} ms")
    print(f"[algo-test] amend resp tail: code={aresp.get('code')} data={aresp.get('data')}")

    t6 = perf_counter()
    det2 = client.get_algo_order_details(algo_id=algo_id)
    t7 = perf_counter()
    print(f"[algo-test] GET order-algo internal ping (after amend): {(t7 - t6) * 1000:.2f} ms")
    row2 = (det2.get("data") or [{}])[0]
    utime = int(row2.get("uTime") or 0)
    send_amend_ms = t_send_amend_ns / 1e6
    trig = row2.get("triggerPx", "")
    print(
        f"[algo-test] amend: local_wall_ms≈{send_amend_ms:.2f}, exchange uTime_ms={utime}, "
        f"Δ≈{utime - send_amend_ms:.2f} ms; triggerPx now={trig}"
    )

    print("[algo-test] --- cancel ---")
    t_send_cx_ns = time.time_ns()
    t8 = perf_counter()
    cresp = client.cancel_trigger_algo_order(client_id=client_id)
    t9 = perf_counter()
    print(f"[algo-test] cancel internal ping (HTTP RTT): {(t9 - t8) * 1000:.2f} ms")
    print(f"[algo-test] cancel resp tail: code={cresp.get('code')} data={cresp.get('data')}")
    send_cx_ms = t_send_cx_ns / 1e6
    print(f"[algo-test] cancel: local_wall_ms≈{send_cx_ms:.2f}")
    print("[algo-test] done.")


def _test_algo_pending_list_and_cancel_all(client: OKXClient, n_place: int = 2) -> None:
    """Place ``n_place`` far buy triggers, list pending via REST, cancel all, list again."""
    price = client.get_current_price()
    if not price:
        ob = client.get_orderbook_http()
        price = (ob["bids"][0][0] + ob["asks"][0][0]) / 2
    sz_coin = client.fit_size(max(float(client.instrument["min_size"]), 0.001))
    base = str(int(time.time() * 1000))

    print("[algo-pending-test] --- list before (should include any pre-existing pendings) ---")
    before = client.get_algo_orders_list()
    print(f"[algo-pending-test] pending rows: {len(before)}")

    print(f"[algo-pending-test] --- place {n_place} trigger BUY (far below market) ---")
    placed_ids: list[str] = []
    for i in range(n_place):
        cid = (base + str(i))[-32:]
        trig = client.fit_price(price * (0.18 + 0.02 * i))
        resp = client.place_trigger_algo_order(OrderType.BID, sz_coin, trig, cid)
        ok = resp.get("code") == "0"
        print(f"[algo-pending-test] place[{i}] client_id={cid} trigger={trig} ok={ok}")
        if ok:
            placed_ids.append(cid)
    position = client.get_position()
    if position != 0:
        if position > 0:
            side = OrderType.ASK
            sz_coin = position
            px = client.fit_price(price * 0.9)
        else:
            side = OrderType.BID
            sz_coin = abs(position)
            px = client.fit_price(price * 1.1)
        cid = (base + str(i))[-32:]
        resp = client.place_trigger_algo_order(side, sz_coin, px, cid, type='stop_loss')
        ok = resp.get("code") == "0"
        print(f"[algo-pending-test] place[{i}] client_id={cid} trigger={px} ok={ok}")
        if ok:
            placed_ids.append(cid)

    time.sleep(0.8)
    print("[algo-pending-test] --- get_algo_orders_list after place ---")
    mid = client.get_algo_orders_list()
    print(f"[algo-pending-test] pending rows: {len(mid)} (our client ids: {placed_ids})")

    print("[algo-pending-test] --- cancel_all_algo_orders ---")
    client.cancel_all_algo_orders()

    time.sleep(0.8)
    print("[algo-pending-test] --- get_algo_orders_list after cancel ---")
    after = client.get_algo_orders_list()
    print(f"[algo-pending-test] pending rows: {len(after)} (expect 0 if nothing else pending)")
    print("[algo-pending-test] done.")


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
    # if len(sys.argv) > 2 and sys.argv[2] == "--algo-pending-test":
    #     n = 2
    #     if len(sys.argv) > 3:
    #         try:
    #             n = max(1, int(sys.argv[3]))
    #         except ValueError:
    #             pass
        
    #     raise SystemExit(0)
    # if len(sys.argv) > 2 and sys.argv[2] == "--algo-test":
    #     _algo_rest_latency_demo(client)
    #     raise SystemExit(0)
    # q = asyncio.Queue()
    # q_response = asyncio.Queue()
    # client.run(q, q_response)
    # # # pos = client.get_position()
    # # # # print(pos)
    # # client.cancel_all_orders()
    # # if pos > 0:
    # #     q.put_nowait(('create_order', {'price': 0, 
    # #                                 'size': pos, 
    # #                                 'side': OrderType.ASK,
    # #                                 'client_id': '1',
    # #                                 'reduceOnly': False}))
    # # else:
    # time.sleep(1)
    # price = client.get_current_price()
    # q.put_nowait(('create_order', {'price': price * 0.95, 
    #                             'size': 0.001, 
    #                             'side': OrderType.BID,
    #                             'client_id': '1',
    #                             'reduceOnly': False}))
    # client.test_batch_orders()
    client.data_fetcher.fetch_historical_data(symbol='BTC', timeframe=1, days=70, start_date='2026-04-01 00:00:00')
    while True:
        time.sleep(1)
        # _algo_rest_latency_demo(client)
        # _test_algo_pending_list_and_cancel_all(client, n_place=3)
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