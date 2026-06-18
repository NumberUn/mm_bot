"""
Hyperliquid exchange client — OKX-compatible interface (mirrors clients/okx.py).

Pure aiohttp/requests + hand-rolled EIP-712 signing (clients/hl_signing.py).
NO hyperliquid-python-sdk dependency. eth_account/eth_utils/msgpack are used
only as crypto primitives (the analogue of hmac/base64 in okx.py).

Design notes (see HYPERLIQUID_CLIENT_PLAN.md):
  * REST: POST /info (reads, unsigned), POST /exchange (writes, signed L1 actions).
  * Sizes are in COIN units -> contract_value = 1.0 so okx.py sizing math passes
    through unchanged.
  * Prices follow HL rules (5 sig figs AND <= 6 - szDecimals decimals) via
    hl_signing.normalize_price; fit_price stays strict (raise on NaN/None).
  * HL has no native 1s candle feed and no per-order WS fill push like OKX's
    'orders' channel, so candles are built from the public `trades` feed with a
    wall-clock roller (ported verbatim from okx.py), and fills are taken from the
    `userFills` WS stream. Both are the "adapt missing API with REST/other feeds"
    approach requested for parity.
  * Algo/trigger orders map onto HL trigger orders (t.trigger + tpsl); the algo
    methods return OKX-shaped dicts ({'code','data':[{'sCode','algoId',...}]}) so
    main.py's parsing is unchanged.

Funding period note: HL funding is HOURLY (OKX is 8h). get_current_funding_rate
returns the raw HL hourly rate; no silent rescaling (see HYPERLIQUID_CLIENT_PLAN
§8 risk F).
"""
from __future__ import annotations

import json
import math
import datetime
import time
import threading
import asyncio
import socket
import inspect
import random
import string

import requests
import aiohttp
import uvloop
import pandas as pd
import numpy as np
from aiohttp.resolver import AsyncResolver

import eth_account

from core.telegram import Telegram, TG_Groups
from database import Database
from core.enums import OrderType, Candle, OrderStatus, Order, timeframes
from fetch_historical_data import DataFetcher
from core.wrappers import try_exc_async, try_exc_regular
from clients.hl_signing import (
    sign_l1_action,
    float_to_wire,
    to_cloid_hex,
    normalize_price,
)

asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())

HL_MAINNET = "https://api.hyperliquid.xyz"
HL_TESTNET = "https://api.hyperliquid-testnet.xyz"
WS_MAINNET = "wss://api.hyperliquid.xyz/ws"
WS_TESTNET = "wss://api.hyperliquid-testnet.xyz/ws"

# OKX bar suffix -> HL candle interval.
_OKX_TO_HL_INTERVAL = {
    "1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m",
    "1H": "1h", "2H": "2h", "4H": "4h", "8H": "8h", "12H": "12h", "1D": "1d",
}
_INTERVAL_MS = {
    "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000, "8h": 28_800_000,
    "12h": 43_200_000, "1d": 86_400_000,
}


class HyperliquidClient:
    BASE_URL = HL_MAINNET
    WS_PBL = WS_MAINNET
    WS_PRV = WS_MAINNET
    WS_CND = WS_MAINNET
    EXCHANGE_NAME = "Hyperliquid"

    def __init__(self, config, settings, bot=None, candles=None, lite_mode=False):
        self.bot = bot
        self.leverage = settings['LEVERAGE']
        self.settings = settings
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.print("HyperliquidClient initialization started")
        self.queue = None
        self.symbol = settings['COIN']
        # --- auth / endpoints ---
        private_key = config.get('private_key') or config.get('api_secret')
        if not private_key:
            raise ValueError("HYPERLIQUID config must define private_key")
        self.wallet = eth_account.Account.from_key(private_key)
        self.account_address = config.get('account_address') or config.get('api_key') or self.wallet.address
        if not str(self.account_address).startswith('0x'):
            self.account_address = self.wallet.address
        self.vault_address = config.get('vault_address') or None
        if self.vault_address == '':
            self.vault_address = None
        self.base_url = (config.get('base_url') or HL_MAINNET).rstrip('/')
        self.BASE_URL = self.base_url
        self.is_mainnet = 'testnet' not in self.base_url
        self.ws_url = WS_TESTNET if not self.is_mainnet else WS_MAINNET
        self.headers = {'Content-Type': 'application/json', 'Accept': 'application/json',
                        'Connection': 'keep-alive'}
        self.session = requests.Session()
        self._nonce_lock = threading.Lock()
        self._last_nonce = 0
        # --- state ---
        self.last_ob_upd = None
        self.last_candle_upd = None
        self.telegram = Telegram()
        self.orderbook = {}
        self._meta_universe = None
        self.instrument = self.get_instrument(self.symbol)
        self.balance = self.get_http_balance()
        self.position = self.get_http_position()
        self.print(f"Position: {self.position}")
        self.fee_maker = 0.0002
        self.fee_taker = 0.0005
        self.update_fee_rates()
        self.cancel_all_orders()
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
        self.first_candle_processed = {'short': False, 'medium': False,
                                       'long': False, 'global': False}
        self.request_ids = dict()
        self.local_candle = {
            'second': [0, 0, 0, 0, 0, 0, 0, 0],
            'short': [0, 0, 0, 0, 0, 0, 0, 0],
            'medium': [0, 0, 0, 0, 0, 0, 0, 0],
            'long': [0, 0, 0, 0, 0, 0, 0, 0],
            'global': [0, 0, 0, 0, 0, 0, 0, 0]
        }
        self.last_candles = {'second': {}, 'short': {}, 'medium': {},
                             'long': {}, 'global': {}}
        self.first_count_done = False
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
        self.new_candle = False
        self._last_ghost_check_mono = time.monotonic()
        self._pos_resync_counter = 0
        self._force_pos_resync = False
        self.all_positions = {}
        self._agg_states = {'medium': None, 'long': None, 'global': None}
        # WS candle "closed" detection (HL streams in-progress candles, no confirm flag).
        self._hl_prev_candle = {}   # interval -> last candle dict (becomes "closed" when t advances)
        self._fill_seen = set()     # dedup userFills by (oid, tid)
        self.data_fetcher = DataFetcher(self, self.symbol, 0)
        self.rate_limit = 0
        self.web_depth = int(settings['MM_WEB_DEPTH'])
        self._tf_watchdog_monotonic = time.monotonic()
        self.database = None
        self.async_session = None
        self.print("HyperliquidClient initialization completed")

    # ----------------------------------------------------------------- utils
    @staticmethod
    def get_client_id() -> int:
        return random.randint(1, 999999999999999999999)

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(datetime.datetime.now().strftime('%m-%d %H:%M:%S'), self.file_name, line_number, *args, **kwargs)

    @staticmethod
    @try_exc_regular
    def id_generator(size=2, chars=string.ascii_letters):
        return "".join(random.choice(chars) for _ in range(size))

    @staticmethod
    @try_exc_regular
    def get_timestamp():
        now = datetime.datetime.now(datetime.timezone.utc)
        return now.isoformat("T", "milliseconds").split("+")[0] + "Z"

    def _nonce(self) -> int:
        with self._nonce_lock:
            n = int(time.time() * 1000)
            if n <= self._last_nonce:
                n = self._last_nonce + 1
            self._last_nonce = n
            return n

    def get_and_update_candle_gaps(self):
        df = getattr(self, "candles_df", None)
        if df is None or len(df) < 2:
            return []
        gaps = []
        for i in range(len(df) - 1):
            if df.index[i + 1] - df.index[i] > pd.Timedelta(seconds=1):
                gaps.append(df.index[i + 1])
        return gaps

    def unpack_prediction(self, prediction):
        message = f"\nPrediction: {prediction.timestamp}\n"
        message += f"Current price: {prediction.current_price}\n"
        for tf in ('long', 'short', 'medium', 'global'):
            message += f"Volatility score {tf}: {getattr(prediction, f'volatility_score_{tf}')}\n"
        for tf in ('long', 'short', 'medium', 'global'):
            message += f"Trend strength {tf}: {getattr(prediction, f'trend_strength_{tf}')}\n"
        for tf in ('long', 'short', 'medium', 'global'):
            message += f"ATR {tf}: {getattr(prediction, f'atr_{tf}')}\n"
        return message

    # ------------------------------------------------------------- transport
    @try_exc_regular
    def _post_info(self, body: dict):
        for attempt in range(5):
            try:
                resp = self.session.post(self.base_url + '/info', json=body,
                                         headers=self.headers, timeout=15)
                return resp.json()
            except Exception as e:
                self.print(f"_post_info error ({body.get('type')}): {e}")
                time.sleep(0.2)
        raise RuntimeError(f"_post_info failed after retries: {body.get('type')}")

    @try_exc_regular
    def _post_exchange(self, action: dict, *, expires_after: int | None = None):
        """Sign and POST an L1 action. Returns the parsed HL response dict."""
        nonce = self._nonce()
        signature = sign_l1_action(self.wallet, action, self.vault_address, nonce,
                                   self.is_mainnet, expires_after)
        payload = {"action": action, "nonce": nonce, "signature": signature}
        if self.vault_address is not None:
            payload["vaultAddress"] = self.vault_address
        if expires_after is not None:
            payload["expiresAfter"] = expires_after
        resp = self.session.post(self.base_url + '/exchange', json=payload,
                                 headers=self.headers, timeout=15)
        return resp.json()

    # ------------------------------------------------------------ instrument
    @try_exc_regular
    def _meta_and_ctxs(self):
        return self._post_info({"type": "metaAndAssetCtxs"})

    @try_exc_regular
    def request_instruments(self):
        meta = self._post_info({"type": "meta"})
        self._meta_universe = meta.get("universe", [])
        return self._meta_universe

    @try_exc_regular
    def _asset_index(self, symbol):
        if self._meta_universe is None:
            self.request_instruments()
        for idx, a in enumerate(self._meta_universe):
            if a.get("name") == symbol:
                return idx, a
        raise ValueError(f"Asset {symbol} not in HL universe")

    @try_exc_regular
    def get_instrument(self, symbol):
        idx, asset = self._asset_index(symbol)
        sz_decimals = int(asset["szDecimals"])
        step_size = float(f"1e-{sz_decimals}") if sz_decimals > 0 else 1.0
        quantity_precision = sz_decimals if sz_decimals > 0 else 0
        # Mark price for tick / min-size derivation.
        mark = 0.0
        try:
            _, ctxs = self._meta_and_ctxs()
            mark = float(ctxs[idx].get("markPx") or ctxs[idx].get("oraclePx") or 0)
        except Exception as e:
            self.print(f"get_instrument: markPx fetch failed: {e}")
        # Price precision: min(6 - szDecimals, 5-sig-fig dp at current price).
        max_dp = max(0, 6 - sz_decimals)
        if mark > 0:
            digits_before = int(math.floor(math.log10(abs(mark)))) + 1
            sigfig_dp = max(0, 5 - digits_before)
            price_precision = min(max_dp, sigfig_dp)
        else:
            price_precision = max_dp
        tick_size = float(f"1e-{price_precision}") if price_precision > 0 else 1.0
        # Min order is $10 notional on HL; express in coin and round up to a lot.
        if mark > 0:
            raw_min = 10.0 / mark
            lots = math.ceil(raw_min / step_size)
            min_size = max(step_size, lots * step_size)
        else:
            min_size = step_size
        self.print(f"Instrument: {symbol} idx={idx} szDec={sz_decimals} "
                   f"tick={tick_size} step={step_size} min={min_size} mark={mark}")
        return {
            'instrument_id': symbol,
            'instrument_id_code': idx,
            'coin': symbol,
            'state': 'live',
            'settleCcy': 'USDC',
            'tick_size': tick_size,
            'step_size': step_size,
            'contract_value': 1.0,
            'quantity_precision': quantity_precision,
            'min_size': min_size,
            'price_precision': price_precision,
            'sz_decimals': sz_decimals,
        }

    @try_exc_regular
    def get_contract_value(self):
        return self.instrument['contract_value']

    @try_exc_regular
    def get_tick_size(self):
        return self.instrument['tick_size']

    @try_exc_regular
    def get_min_size(self):
        return self.instrument['min_size']

    @staticmethod
    @try_exc_regular
    def get_price_precision(tick_size):
        s = str(tick_size)
        if '.' in s:
            return len(s.split('.')[1])
        if 'e-' in s.lower():
            return int(s.lower().split('e-')[1])
        return 0

    # --------------------------------------------------------------- account
    @try_exc_regular
    def get_http_balance(self):
        state = self._post_info({"type": "clearinghouseState", "user": self.account_address})
        margin = state.get("marginSummary", {}) or {}
        withdrawable = float(state.get("withdrawable", 0) or 0)
        total = float(margin.get("accountValue", withdrawable) or withdrawable)
        return {'free': withdrawable, 'total': total,
                'timestamp': round(datetime.datetime.now(datetime.timezone.utc).timestamp())}

    @try_exc_regular
    def get_http_position(self):
        state = self._post_info({"type": "clearinghouseState", "user": self.account_address})
        for ap in state.get("assetPositions", []):
            pos = ap.get("position", {})
            if pos.get("coin") != self.symbol:
                continue
            szi = float(pos.get("szi", 0) or 0)
            if abs(szi) < 1e-12:
                break
            entry = float(pos.get("entryPx", 0) or 0)
            value = float(pos.get("positionValue", 0) or 0)
            pnl = float(pos.get("unrealizedPnl", 0) or 0)
            side = 'LONG' if szi > 0 else 'SHORT'
            amount = szi  # signed, coin units
            amount_usd = value if szi > 0 else -value
            return {'side': side,
                    'amount_usd': amount_usd,
                    'amount': amount,
                    'entry_price': entry,
                    'pnl': pnl,
                    'timestamp': int(time.time() * 1000),
                    'last_entry_price': 0,
                    'last_timestamp': 0,
                    'top_pnl': 0,
                    'last_change_time': int(state.get("time", int(time.time() * 1000)))}
        return {'side': 'NONE', 'amount_usd': 0, 'amount': 0, 'entry_price': 0,
                'pnl': 0, 'timestamp': 0, 'last_entry_price': 0, 'last_timestamp': 0,
                'top_pnl': 0, 'last_change_time': 0}

    @try_exc_regular
    def get_position(self):
        return self.position['amount']

    @try_exc_regular
    def get_fee(self):
        return getattr(self, 'fee', self.fee_taker)

    @try_exc_regular
    def get_balance(self):
        return self.balance['total']

    @try_exc_regular
    def get_balance_btc(self):
        px = self.get_current_price()
        return self.balance['total'] / px if px else 0

    @try_exc_regular
    def get_current_price(self):
        if self.last_trade_px:
            return self.last_trade_px
        ob = self.orderbook
        if ob.get('bids') and ob.get('asks'):
            return (ob['bids'][0][0] + ob['asks'][0][0]) / 2
        self.get_orderbook_http()
        ob = self.orderbook
        if ob.get('bids') and ob.get('asks'):
            return (ob['bids'][0][0] + ob['asks'][0][0]) / 2
        return 0

    @try_exc_regular
    def update_fee_rates(self):
        """maker = userAddRate, taker = userCrossRate (HL fractions). Keep defaults
        with a loud warning on failure (fees affect internal PnL accounting only)."""
        for attempt in range(3):
            try:
                resp = self._post_info({"type": "userFees", "user": self.account_address})
                maker = float(resp.get("userAddRate"))
                taker = float(resp.get("userCrossRate"))
                if not (-0.0005 <= maker < 0.002 and -0.0005 <= taker < 0.002):
                    raise ValueError(f"fee out of sane range maker={maker} taker={taker}")
                self.print(f"FEE RATES from exchange: maker {self.fee_maker} -> {maker}, "
                           f"taker {self.fee_taker} -> {taker}")
                self.fee_maker = maker
                self.fee_taker = taker
                return
            except Exception as e:
                self.print(f"WARN update_fee_rates attempt {attempt + 1}/3 failed: {e!r}")
                time.sleep(1)
        self.print(f"WARN: update_fee_rates FAILED — keeping maker={self.fee_maker} taker={self.fee_taker}")

    @try_exc_regular
    def get_current_funding_rate(self, symbol: str = None) -> float | None:
        """Raw HL funding rate (HOURLY — OKX is 8h; no rescaling, see plan §8 F)."""
        sym = symbol or self.symbol
        try:
            _, ctxs = self._meta_and_ctxs()
            idx, _ = self._asset_index(sym)
            return float(ctxs[idx]["funding"])
        except Exception as e:
            self.print(f"Funding rate error: {e}")
            return None

    # ------------------------------------------------------------- orderbook
    @try_exc_regular
    def get_orderbook(self):
        return self.orderbook

    @try_exc_regular
    def get_orderbook_http(self):
        l2 = self._post_info({"type": "l2Book", "coin": self.symbol})
        levels = l2.get("levels", [[], []])
        bids = [[float(x["px"]), float(x["sz"])] for x in (levels[0] or [])[:10]]
        asks = [[float(x["px"]), float(x["sz"])] for x in (levels[1] or [])[:10]]
        ob = {'asks': asks, 'bids': bids, 'timestamp': int(l2.get("time", time.time() * 1000))}
        self.orderbook = ob
        return ob

    # ----------------------------------------------------------- price/size
    def fit_price(self, price):
        # STRICT: no silent NaN/Inf/None fallback (memory: feedback_no_silent_fallbacks).
        if price is None:
            raise ValueError("fit_price: price is None — refuse to fabricate a value")
        try:
            pf = float(price)
        except (TypeError, ValueError) as e:
            raise ValueError(f"fit_price: non-numeric price={price!r} ({e})")
        if math.isnan(pf) or math.isinf(pf):
            raise ValueError(f"fit_price: NaN/Inf price={pf} — upstream bug")
        return normalize_price(pf, self.instrument['sz_decimals'], is_perp=True)

    def fit_size(self, size):
        if size is None:
            raise ValueError("fit_size: size is None")
        try:
            sf = float(size)
        except (TypeError, ValueError) as e:
            raise ValueError(f"fit_size: non-numeric size={size!r} ({e})")
        if math.isnan(sf) or math.isinf(sf):
            raise ValueError(f"fit_size: NaN/Inf size={sf}")
        quantity_precision = self.instrument['quantity_precision']
        step_size = self.instrument['step_size']
        from decimal import Decimal, ROUND_DOWN
        step_d = Decimal(str(step_size))
        precised = float((Decimal(str(sf)) / step_d).to_integral_value(rounding=ROUND_DOWN) * step_d)
        return round(precised, quantity_precision)

    def _contracts_to_coin(self, contracts):
        if contracts is None or contracts == '':
            raise ValueError("contracts_to_coin: empty 'pos' field — refuse to fabricate position")
        from decimal import Decimal
        return float(Decimal(str(contracts)) / Decimal(str(self.instrument['contract_value'])))

    def convert_order_price_to_string(self, price):
        if 'e-' in str(price):
            parts = str(price).split('e-')
            price = '0.' + '0' * (int(parts[1]) - 1) + ''.join(parts[0].split('.'))
        return str(price)

    def get_last_web_order(self, side: OrderType):
        min_price = float('inf')
        max_price = float('-inf')
        position_expand = 0
        for order in self.orders.values():
            if order['side'] == ('buy' if side == OrderType.BID else 'sell'):
                position_expand += order['expect_amount_coin']
                if side == OrderType.BID:
                    min_price = min(min_price, order['expect_price'])
                else:
                    max_price = max(max_price, order['expect_price'])
        price = min_price if side == OrderType.BID else max_price
        return price, position_expand

    # --------------------------------------------------------- order helpers
    def _order_wire(self, asset, is_buy, price, size, reduce_only, cloid_hex=None,
                    trigger=None):
        """Build an HL order wire (key order matters for msgpack signing)."""
        if trigger is None:
            order_type = {"limit": {"tif": "Gtc"}}
            px = normalize_price(float(price), self.instrument['sz_decimals'])
        else:
            # trigger = (is_market, trigger_px, tpsl)
            is_market, trig_px, tpsl = trigger
            trig_px = normalize_price(float(trig_px), self.instrument['sz_decimals'])
            order_type = {"trigger": {"isMarket": bool(is_market),
                                      "triggerPx": float_to_wire(trig_px),
                                      "tpsl": tpsl}}
            px = trig_px if (price in (None, 0)) else normalize_price(float(price), self.instrument['sz_decimals'])
        wire = {
            "a": int(asset),
            "b": bool(is_buy),
            "p": float_to_wire(float(px)),
            "s": float_to_wire(float(self.fit_size(size))),
            "r": bool(reduce_only),
            "t": order_type,
        }
        if cloid_hex:
            wire["c"] = cloid_hex
        return wire

    def _tpsl_for(self, side_is_buy: bool, trigger_px: float) -> str:
        """Map (side, trigger vs mark) to HL tpsl, matching OKX's implicit direction.
        fires_on_rise: buy->sl, sell->tp ; fires_on_fall: buy->tp, sell->sl."""
        mark = self.get_current_price() or trigger_px
        fires_on_rise = float(trigger_px) >= float(mark)
        if fires_on_rise:
            return "sl" if side_is_buy else "tp"
        return "tp" if side_is_buy else "sl"

    @staticmethod
    def _order_statuses(resp):
        if isinstance(resp, dict) and resp.get("status") == "ok":
            return resp.get("response", {}).get("data", {}).get("statuses", [])
        return None

    # --------------------------------------------------------- create/cancel
    @try_exc_async
    async def create_order(self, price, size, side, client_id=None, reduceOnly=False,
                           queue_response=None, loop=None):
        asset = self.instrument['instrument_id_code']
        is_buy = side == OrderType.BID
        cloid = to_cloid_hex(client_id) if client_id else None
        local_id = self.id_generator()
        if price == 0:
            mark = self.get_current_price()
            slip = 0.05
            px = mark * (1 + slip) if is_buy else mark * (1 - slip)
            wire = self._order_wire(asset, is_buy, px, size, reduceOnly, cloid)
            wire["t"] = {"limit": {"tif": "Ioc"}}  # marketable IOC == market order
        else:
            wire = self._order_wire(asset, is_buy, price, size, reduceOnly, cloid)
        action = {"type": "order", "orders": [wire], "grouping": "na"}
        qr = queue_response or getattr(self, 'queue_response', None)
        try:
            resp = self._post_exchange(action)
        except Exception as e:
            self.print(f"error send order: {e}")
            self.restart_ws = True
            if qr:
                qr.put_nowait({local_id: [{"sCode": "1", "sMsg": str(e), "clOrdId": str(client_id or '')}]})
            return None
        statuses = self._order_statuses(resp)
        if statuses is None:
            self.print(f"create order error: {resp}")
            if loop:
                loop.create_task(self.telegram.async_send_message(f"HL: {resp}", TG_Groups.Alerts))
            if qr:
                qr.put_nowait({local_id: [{"sCode": "1", "sMsg": str(resp), "clOrdId": str(client_id or '')}]})
            return None
        st = statuses[0] if statuses else {}
        oid = None
        if isinstance(st, dict):
            if "resting" in st:
                oid = st["resting"].get("oid")
            elif "filled" in st:
                oid = st["filled"].get("oid")
            elif "error" in st:
                self.print(f"create order rejected: {st['error']}")
                if loop:
                    loop.create_task(self.telegram.async_send_message(f"HL: {st['error']}", TG_Groups.Alerts))
                if qr:
                    qr.put_nowait({local_id: [{"sCode": "1", "sMsg": st['error'], "clOrdId": str(client_id or '')}]})
                return None
        data = [{"ordId": str(oid), "clOrdId": str(client_id or ''), "sCode": "0", "sMsg": ""}]
        self.print(f"order sent: {data}")
        if qr:
            qr.put_nowait({local_id: data})
        return str(oid) if oid is not None else None

    @try_exc_async
    async def cancel_order(self, order_id, client_id, ws, queue_response):
        asset = self.instrument['instrument_id_code']
        if order_id:
            action = {"type": "cancel", "cancels": [{"a": int(asset), "o": int(order_id)}]}
        elif client_id:
            action = {"type": "cancelByCloid",
                      "cancels": [{"asset": int(asset), "cloid": to_cloid_hex(client_id)}]}
        else:
            self.print("cancel_order: no order_id or client_id")
            return
        rid = self.id_generator()
        try:
            resp = self._post_exchange(action)
        except Exception as e:
            self.print(f"error cancel order: {e}")
            self.restart_ws = True
            return
        statuses = self._order_statuses(resp)
        if statuses is None:
            self.print(f"cancel error: {resp}")
        if queue_response:
            queue_response.put_nowait({rid: [{"sCode": "0"}]})

    @try_exc_regular
    def cancel_all_orders(self):
        try:
            open_orders = self._post_info({"type": "openOrders", "user": self.account_address})
        except Exception as e:
            self.print(f"cancel_all_orders: fetch failed {e}")
            self.orders = {}
            return []
        asset = self.instrument['instrument_id_code']
        cancels = [{"a": int(asset), "o": int(o["oid"])}
                   for o in (open_orders or []) if o.get("coin") == self.symbol and o.get("oid") is not None]
        if cancels:
            try:
                self._post_exchange({"type": "cancel", "cancels": cancels})
                self.print(f"Cancelled {len(cancels)} orders")
            except Exception as e:
                self.print(f"cancel_all_orders post failed: {e}")
        self.orders = self._get_all_orders()
        return cancels

    # ------------------------------------------------------- order read/shape
    @try_exc_regular
    def get_order_status(self, order):
        """Map HL order/fill record -> OrderStatus. `order` is the OKX-like dict
        produced by the reformatting helpers (carries a 'state' + sizes)."""
        state = order.get('state', 'live')
        sz = float(order.get('sz') or 0)
        fill_sz = float(order.get('fillSz') or 0)
        if state in ('filled',) or (sz and fill_sz >= sz - 1e-12 and fill_sz > 0):
            return OrderStatus.FULLY_EXECUTED
        if state in ('canceled', 'rejected', 'marginCanceled', 'reduceOnlyCanceled'):
            return OrderStatus.PARTIALLY_EXECUTED if fill_sz > 0 else OrderStatus.NOT_EXECUTED
        if fill_sz > 0:
            return OrderStatus.PARTIALLY_EXECUTED
        return OrderStatus.NEW

    @try_exc_regular
    def reformat_order(self, order):
        """Normalize an HL order/fill record into the OKX reformat_order shape."""
        contract_value = self.get_contract_value()
        oid = order.get('ordId') or order.get('oid') or ''
        market = order.get('instId') or f"{order.get('coin', self.symbol)}-SWAP"
        raw_side = order.get('side', 'buy')
        side = 'buy' if raw_side in ('buy', 'B', 'b') else 'sell'
        expect_price = float(order.get('px') or order.get('limitPx') or 0)
        sz = float(order.get('sz') or order.get('origSz') or 0)
        fill_sz = float(order.get('fillSz') or 0)
        avg_px = order.get('avgPx')
        fact_price = float(avg_px) if avg_px not in (None, '') else expect_price
        usd_size = (fill_sz / contract_value) * fact_price if fill_sz else 0
        real_fee = abs(float(order.get('fee') or 0)) / usd_size if usd_size else 0
        u_time = order.get('uTime') or order.get('timestamp') or int(time.time() * 1000)
        try:
            ts_ms = int(float(u_time))
        except (TypeError, ValueError):
            ts_ms = int(time.time() * 1000)
        if ts_ms < 1e12:
            ts_ms = int(ts_ms * 1000)
        return {
            'datetime_exchange': datetime.datetime.fromtimestamp(ts_ms / 1000, datetime.timezone.utc),
            'timestamp': pd.Timestamp(ts_ms),
            'timestamp_ms': ts_ms / 1000,
            'local_timestamp': pd.Timestamp.now(),
            'order_id': str(oid),
            'status': self.get_order_status(order),
            'side': side,
            'market': market,
            'expect_price': expect_price,
            'expect_amount_coin': sz / contract_value,
            'expect_amount_usd': expect_price * sz / contract_value,
            'factual_price': fact_price,
            'factual_amount_coin': fill_sz / contract_value if fill_sz else 0,
            'factual_amount_usd': usd_size,
            'factual_fee': real_fee,
            'client_id': str(order.get('clOrdId') or order.get('cloid') or ''),
            'order_type': order.get('ordType', 'limit'),
        }

    @try_exc_regular
    def _hl_open_to_okx(self, o: dict) -> dict:
        """HL openOrders row -> OKX-like raw order for reformat_order."""
        return {
            'ordId': o.get('oid'),
            'instId': f"{o.get('coin', self.symbol)}-SWAP",
            'coin': o.get('coin', self.symbol),
            'side': 'buy' if o.get('side') == 'B' else 'sell',
            'px': str(o.get('limitPx', 0)),
            'sz': str(o.get('sz', 0)),
            'fillSz': '0',
            'avgPx': '',
            'fee': '0',
            'cloid': str(o.get('cloid') or ''),
            'uTime': str(o.get('timestamp', int(time.time() * 1000))),
            'state': 'live',
            'ordType': 'limit',
        }

    @try_exc_regular
    def _get_all_orders(self):
        try:
            raw = self._post_info({"type": "openOrders", "user": self.account_address})
        except Exception as e:
            self.print(f"error get all orders: {e}")
            return {}
        out = {}
        for o in (raw or []):
            oid = o.get('oid')
            if oid is None or o.get('coin') != self.symbol:
                continue
            out[str(oid)] = self.reformat_order(self._hl_open_to_okx(o))
        return out

    @try_exc_async
    async def _get_all_orders_async(self):
        return self._get_all_orders()

    @try_exc_regular
    def unpack_all_orders(self, response):
        orders = response if isinstance(response, list) else response.get('data', [])
        out = {}
        for o in orders:
            oid = o.get('oid', o.get('ordId'))
            if oid is None:
                continue
            out[str(oid)] = self.reformat_order(self._hl_open_to_okx(o) if 'limitPx' in o else o)
        return out

    @try_exc_regular
    def get_order_subtype(self, sent_data, client_id_int):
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
        return reason

    @staticmethod
    def _rest_client_id_for_fills(order: dict) -> str:
        return (order.get('cloid') or order.get('clOrdId') or '').strip()

    @staticmethod
    def _client_id_int_for_sent_map(client_id_str):
        if client_id_str is None or client_id_str == '':
            return None
        s = str(client_id_str).strip()
        try:
            return int(s, 16) if s.startswith('0x') else int(s)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _avg_entry_after_fill(q_old, e_old, side, fill_qty, fill_px, q_new):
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

    @try_exc_regular
    def _algo_ws_storage_key(self, order: dict) -> str:
        oid = str(order.get('ordId') or order.get('oid') or '').strip()
        return oid or str(order.get('cloid') or '')

    # ----------------------------------------------------- algo/trigger orders
    # HL has no separate algo endpoint: trigger orders are normal orders with a
    # t.trigger type. These methods return OKX-shaped dicts so main.py is unchanged.
    def _algo_reg(self):
        if not hasattr(self, '_algo_registry'):
            self._algo_registry = {}
        return self._algo_registry

    @staticmethod
    def _ok_algo(oid=None, client_id=None):
        return {"code": "0", "data": [{"sCode": "0", "algoId": str(oid or ''),
                                       "algoClOrdId": str(client_id or ''), "sMsg": ""}]}

    @staticmethod
    def _err_algo(msg):
        return {"code": "1", "data": [{"sCode": "1", "sMsg": str(msg)}]}

    @try_exc_regular
    def place_trigger_algo_order(self, side, sz_coin, trigger_px, client_id, type='trigger') -> dict:
        side_is_buy = side in (OrderType.BID, "buy")
        reduce_only = (type == 'stop_loss')
        tpsl = self._tpsl_for(side_is_buy, float(trigger_px))
        cloid = to_cloid_hex(client_id)
        asset = self.instrument['instrument_id_code']
        wire = self._order_wire(asset, side_is_buy, 0, sz_coin, reduce_only, cloid,
                                trigger=(True, float(trigger_px), tpsl))
        action = {"type": "order", "orders": [wire], "grouping": "na"}
        try:
            resp = self._post_exchange(action)
        except Exception as e:
            self.print(f"place_trigger_algo_order error: {e}")
            return self._err_algo(e)
        statuses = self._order_statuses(resp)
        if not statuses:
            self.print(f"place_trigger_algo_order failed: {resp}")
            return self._err_algo(resp)
        st = statuses[0]
        if isinstance(st, dict) and "error" in st:
            self.print(f"place_trigger_algo_order rejected: {st['error']}")
            return self._err_algo(st['error'])
        oid = (st.get("resting") or st.get("filled") or {}).get("oid")
        self._algo_reg()[str(client_id)] = {"side": "buy" if side_is_buy else "sell",
                                            "type": type, "oid": str(oid)}
        return self._ok_algo(oid=oid, client_id=client_id)

    @try_exc_regular
    def cancel_trigger_algo_order(self, client_id=None, order_id=None) -> dict:
        asset = self.instrument['instrument_id_code']
        if order_id:
            action = {"type": "cancel", "cancels": [{"a": int(asset), "o": int(order_id)}]}
        elif client_id:
            action = {"type": "cancelByCloid",
                      "cancels": [{"asset": int(asset), "cloid": to_cloid_hex(client_id)}]}
        else:
            return {"code": "-1", "msg": "client_id or order_id required", "data": []}
        try:
            resp = self._post_exchange(action)
        except Exception as e:
            self.print(f"cancel_trigger_algo_order error: {e}")
            return self._err_algo(e)
        self._algo_reg().pop(str(client_id), None)
        statuses = self._order_statuses(resp)
        if statuses is None:
            # Cancel rejected — order likely already filled (double-fill suspect).
            self.print(f"cancel_trigger_algo_order rejected: {resp} — forcing resync")
            self._force_pos_resync = True
            return self._err_algo(resp)
        return {"code": "0", "data": [{"sCode": "0"}]}

    @try_exc_regular
    def amend_trigger_algo_order(self, new_px, new_sz, client_id=None, order_id=None) -> dict:
        """HL has no in-place trigger amend by cloid -> cancel + re-place with the
        same client_id. Needs the original side/type (kept in _algo_registry)."""
        key = str(client_id) if client_id else None
        reg = self._algo_reg().get(key) if key else None
        if not reg:
            self.print(f"amend_trigger_algo_order: unknown algo {client_id}/{order_id} — signal re-place")
            return self._err_algo("unknown algo order (no registry entry)")
        self.cancel_trigger_algo_order(client_id=client_id, order_id=order_id)
        side = OrderType.BID if reg["side"] == "buy" else OrderType.ASK
        return self.place_trigger_algo_order(side, new_sz, new_px, client_id, type=reg["type"])

    @try_exc_regular
    def get_algo_orders_list(self) -> list:
        try:
            rows = self._post_info({"type": "frontendOpenOrders", "user": self.account_address})
        except Exception as e:
            self.print(f"get_algo_orders_list error: {e}")
            return []
        return [o for o in (rows or [])
                if o.get('coin') == self.symbol and o.get('isTrigger')]

    @try_exc_regular
    def cancel_all_algo_orders(self) -> list:
        orders = self.get_algo_orders_list()
        results = []
        for o in orders:
            results.append(self.cancel_trigger_algo_order(order_id=o.get('oid')))
        if orders:
            self.print(f"cancel_all_algo_orders: cancelled {len(results)} trigger orders")
        return results

    @try_exc_async
    async def _get_all_algo_orders_async(self):
        out = {}
        for o in self.get_algo_orders_list():
            out[str(o.get('oid'))] = {'market': f"{o.get('coin', self.symbol)}-SWAP",
                                      'client_id': str(o.get('cloid') or '')}
        return out

    @try_exc_regular
    def get_algo_order_details(self, algo_id=None, algo_cl_ord_id=None) -> dict:
        for o in self.get_algo_orders_list():
            if (algo_id and str(o.get('oid')) == str(algo_id)) or \
               (algo_cl_ord_id and str(o.get('cloid')) == str(algo_cl_ord_id)):
                now = int(time.time() * 1000)
                return {"code": "0", "data": [{**o, "cTime": str(o.get('timestamp', now)),
                                               "uTime": str(o.get('timestamp', now))}]}
        return {"code": "1", "msg": "not found", "data": []}

    @try_exc_regular
    def get_algo_order_status(self, order: dict) -> str:
        state = (order.get('state') or '').strip()
        if state in ('triggered', 'filled'):
            return OrderStatus.FULLY_EXECUTED
        if state in ('canceled', 'rejected'):
            return OrderStatus.NOT_EXECUTED
        return OrderStatus.NEW

    @try_exc_regular
    def reformat_algo_order(self, order: dict) -> dict:
        base = self.reformat_order({
            'ordId': order.get('oid'),
            'coin': order.get('coin', self.symbol),
            'instId': f"{order.get('coin', self.symbol)}-SWAP",
            'side': order.get('side', 'buy'),
            'px': str(order.get('triggerPx') or order.get('limitPx') or 0),
            'sz': str(order.get('sz') or order.get('origSz') or 0),
            'fillSz': str(order.get('fillSz') or 0),
            'avgPx': str(order.get('avgPx') or ''),
            'fee': str(order.get('fee') or 0),
            'cloid': str(order.get('cloid') or ''),
            'uTime': str(order.get('timestamp', int(time.time() * 1000))),
            'state': order.get('state', 'live'),
            'ordType': 'trigger',
        })
        base['algo_id'] = str(order.get('oid') or '')
        base['algo_ord_type'] = order.get('orderType', 'trigger')
        return base

    @try_exc_regular
    def set_leverage(self):
        try:
            lev = int(float(self.leverage)) if self.leverage else 10
        except (TypeError, ValueError):
            lev = 10
        action = {"type": "updateLeverage", "asset": int(self.instrument['instrument_id_code']),
                  "isCross": True, "leverage": lev}
        try:
            resp = self._post_exchange(action)
            self.print(f"set_leverage {lev}x: {resp}")
        except Exception as e:
            self.print(f"set_leverage error: {e}")

    def close_position(self):
        client_id = self.get_client_id()
        pos = self.get_position()
        if pos > 0:
            self.queue.put_nowait(('create_order', {'price': 0, 'size': pos,
                                                    'side': OrderType.ASK,
                                                    'client_id': client_id, 'reduceOnly': True}))
            self.print(f"Closed long position {pos} {client_id=}")
        elif pos < 0:
            self.queue.put_nowait(('create_order', {'price': 0, 'size': abs(pos),
                                                    'side': OrderType.BID,
                                                    'client_id': client_id, 'reduceOnly': True}))
            self.print(f"Closed short position {pos} {client_id=}")
    # ---------------------------------------------------------------- candles
    @staticmethod
    def _hl_interval_to_minutes(interval: str):
        m = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60,
             "2h": 120, "4h": 240, "8h": 480, "12h": 720, "1d": 1440}
        return m.get(interval)

    @try_exc_regular
    def get_candles(self, timeframe: int, days: float, symbol: str = None, start_date: str = None):
        self.print(f"getting candles for {timeframe} {days}")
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
        step_in_ms = int(timeframe * 1000 * 300)
        candles = []
        candles = self._candles_request(candles, candle_type, after, symbol)
        while after <= now:
            time.sleep(0.05)
            after += step_in_ms
            candles = self._candles_request(candles, candle_type, after, symbol)
        seen = {}
        unique = []
        for c in candles:
            ts = int(c.timestamp)
            if ts not in seen:
                seen[ts] = True
                unique.append(c)
        unique.sort(key=lambda c: int(c.timestamp))
        if unique:
            self.print(f"candles first: {unique[0].timestamp} last: {unique[-1].timestamp} total: {len(unique)}")
        return unique

    @try_exc_regular
    def _candles_request(self, candles: list, candle_type: str, after: int, symbol: str = None):
        coin = (symbol or self.symbol).replace('-SWAP', '')
        interval = _OKX_TO_HL_INTERVAL.get(candle_type)
        if interval is None:
            # HL has no 1s (or sub-minute below config) history; live 1s is built
            # from trades. Do not fabricate — return what we have (no silent zero).
            self.print(f"_candles_request: HL has no '{candle_type}' history; skipping")
            return candles
        interval_ms = _INTERVAL_MS[interval]
        start_ms = int(after)
        end_ms = start_ms + interval_ms * 300
        body = {"type": "candleSnapshot",
                "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms}}
        try:
            data = self._post_info(body)
        except Exception as e:
            self.print(f"error getting candles: {e}")
            return candles
        if not data:
            return candles
        for c in data:
            ts = int(c.get('t', c.get('T', 0)))
            o, h, l, cl = float(c['o']), float(c['h']), float(c['l']), float(c['c'])
            vol_coin = float(c.get('v', 0))
            vol_usd = vol_coin * cl  # HL gives only base volume; USD is derived (approximation)
            candles.append(Candle([ts, o, h, l, cl, vol_coin, vol_usd]))
        return candles

    @try_exc_regular
    def single_candle_request(self, candle_type: str):
        now = int(time.time() * 1000)
        interval = _OKX_TO_HL_INTERVAL.get(candle_type, '1m')
        start = now - _INTERVAL_MS[interval] * 2
        return self._post_info({"type": "candleSnapshot",
                                "req": {"coin": self.symbol, "interval": interval,
                                        "startTime": start, "endTime": now}})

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
        m = f"\nCandles do not match\nwebsocket | local\n{timeframe_name.upper()}:"
        m += f"\n{candle.timestamp} | {local_candle[0]}"
        m += f"\n{candle.open} | {local_candle[1]}"
        m += f"\n{candle.high} | {local_candle[2]}"
        m += f"\n{candle.low} | {local_candle[3]}"
        m += f"\n{candle.close} | {local_candle[4]}"
        return m

    @staticmethod
    def get_timeframe_from_channel(channel):
        return channel.split('candle')[-1]

    @try_exc_async
    async def compare_candles(self, candle_obj, timeframe_name):
        last_candle = self.last_candles[timeframe_name].get(candle_obj.timestamp)
        if last_candle:
            if (last_candle[1] == candle_obj.open and last_candle[2] == candle_obj.high
                    and last_candle[3] == candle_obj.low and last_candle[4] == candle_obj.close):
                return
            await self.telegram.async_send_message(
                self.create_alert_message(candle_obj, last_candle, timeframe_name), TG_Groups.Alerts)
        elif timeframe_name != 'second':
            self.print(f"Candle {candle_obj.timestamp} not found in last_candles ({timeframe_name})")

    @try_exc_async
    async def _update_public_trades(self, obj, loop):
        contract_value = self.get_contract_value()
        for trade in obj.get('data', []):
            if trade.get('coin') not in (None, self.symbol):
                continue
            try:
                px = float(trade['px'])
                sz = float(trade['sz'])
            except (KeyError, TypeError, ValueError):
                continue
            sz_coin = sz / contract_value
            sz_usd = sz_coin * px
            for timeframe in ['second', 'short', 'medium', 'long', 'global']:
                lc = self.local_candle[timeframe]
                if lc[5] == 0:
                    lc[1] = px
                    lc[2] = px
                    lc[3] = px
                else:
                    if px > lc[2]:
                        lc[2] = px
                    if px < lc[3]:
                        lc[3] = px
                lc[5] += sz_coin
                lc[6] += sz_usd
                lc[4] = px
                lc[7] += 1
            self.last_trade_px = px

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
        if not self.bot or not getattr(self.bot, 'ready', False):
            return
        if getattr(self.bot, '_soft_reload_in_progress', False):
            return
        grace_ms = int(self.settings.get('CANDLE_STALE_GRACE_MS', 5000))
        now_ms = int(time.time() * 1000)
        stale = []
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
        if stale:
            self.print(f"CANDLE WATCHDOG: stale WS candles {','.join(stale)} (waiting for WS recovery)")

    @try_exc_async
    async def _check_for_new_candle_end(self):
        time_now_ms = time.time()
        _rebuild_last_price = None
        for timeframe in ['second', 'short', 'medium', 'long', 'global']:
            time_gap = self.candles_seconds[timeframe]
            if time_now_ms > self.last_candle_ts[timeframe] + time_gap + .006:
                period = self.candles_seconds[timeframe]
                time_now = (int(time_now_ms) // period) * period
                ts_candle = int(self.last_candle_ts[timeframe] * 1000)
                self.last_candle_ts[timeframe] = time_now
                saved = self.local_candle[timeframe].copy()
                saved[0] = ts_candle
                if len(self.last_candles[timeframe]) > 100:
                    prev_ts = ts_candle - 1000
                    self.last_candles[timeframe] = {ts_candle: saved,
                                                    prev_ts: self.last_candles[timeframe].get(prev_ts, [0] * 8)}
                else:
                    self.last_candles[timeframe][ts_candle] = saved
                candle_to_count = Candle(saved)
                ts_new = int(time_now * 1000)
                prev_close = self.local_candle[timeframe][4]
                self.local_candle[timeframe] = [ts_new, prev_close, prev_close, prev_close,
                                                prev_close, 0, 0, 0]
                if timeframe == 'second':
                    # HL has no 1s WS candle channel: drive the per-second bot hooks
                    # (manage_stop_loss + first count_order_web + sim) from this roller.
                    if self.bot:
                        await self.bot.manage_stop_loss(candle_to_count.close)
                        if self.bot.ready and self.bot.prediction:
                            if not self.first_count_done:
                                await self.bot.count_order_web(last_price=candle_to_count.close)
                                self.first_count_done = True
                            if self.local_candle[timeframe][1] != 0:
                                self.bot.simulator.simulate_single_candle(candle_to_count, prediction=self.bot.prediction)
                else:
                    if not self.first_candle_processed[timeframe]:
                        continue
                    frame_name = self.frame_map[self.candles_minutes[timeframe]]
                    self.bot.prediction_module.extend_dataframe_with_candle(candle_to_count, frame=frame_name, bot=self.bot)
                    if frame_name == 'short' or _rebuild_last_price is None:
                        _rebuild_last_price = candle_to_count.close
        if _rebuild_last_price is not None and self.bot and self.bot.ready:
            await self.bot.count_order_web(last_price=_rebuild_last_price)

    @try_exc_async
    async def _update_candles(self, obj, loop):
        """HL WS `candle` channel: used for self.candles (short queue), liveness/
        comparison, and the FIRST-candle bootstrap per frame. Ongoing extends come
        from the trades clock-roller (_check_for_new_candle_end), exactly like OKX."""
        data = obj.get('data')
        if not data:
            return
        rows = data if isinstance(data, list) else [data]
        for c in rows:
            interval = c.get('i')
            t = int(c.get('t', 0))
            prev = self._hl_prev_candle.get(interval)
            self._hl_prev_candle[interval] = c
            # A candle is "closed" once a newer open time appears for its interval.
            if not prev or int(prev.get('t', 0)) >= t:
                continue
            closed = prev
            tf_minutes = self._hl_interval_to_minutes(closed.get('i'))
            if tf_minutes is None:
                continue
            timeframe_name = self.frame_map.get(tf_minutes)
            if timeframe_name is None:
                continue
            candle_obj = Candle([int(closed['t']), float(closed['o']), float(closed['h']),
                                 float(closed['l']), float(closed['c']),
                                 float(closed.get('v', 0)), float(closed.get('v', 0)) * float(closed['c'])])
            ts_ms = self._to_ms(candle_obj.timestamp)
            short_minutes = int(self.timeframes['short'])
            if tf_minutes == short_minutes:
                self.candles.append(candle_obj)
            expected_ms = int(tf_minutes) * 60_000
            if ts_ms - self.last_candle_update[timeframe_name] > expected_ms:
                loop.create_task(self.telegram.async_send_message(
                    f"Candles pause ({timeframe_name}): {(ts_ms - self.last_candle_update[timeframe_name]) / 1000:.1f} sec",
                    TG_Groups.Alerts))
            self.last_candle_update[timeframe_name] = ts_ms
            loop.create_task(self.compare_candles(candle_obj, timeframe_name))
            if self.bot and getattr(self.bot, 'prediction_module', None):
                frame_name = timeframe_name
                if frame_name == 'short':
                    self.bot.append_candle_to_csv(candle_obj)
                if not self.first_candle_processed[timeframe_name]:
                    self.first_candle_processed[timeframe_name] = True
                    self.bot.prediction_module.extend_dataframe_with_candle(candle_obj, frame=frame_name, bot=self.bot)
                    if self.bot.ready:
                        await self.bot.count_order_web(last_price=candle_obj.close)

    # ------------------------------------------------------------- websockets
    @try_exc_async
    async def _login(self, ws):
        return  # HL public WS needs no auth; user streams carry the address.

    @try_exc_async
    async def _subscribe_orderbook(self, ws):
        await ws.send_json({"method": "subscribe", "subscription": {"type": "l2Book", "coin": self.symbol}})

    @try_exc_async
    async def _subscribe_public_trades(self, ws):
        await ws.send_json({"method": "subscribe", "subscription": {"type": "trades", "coin": self.symbol}})

    @try_exc_async
    async def _subscribe_candles(self, ws):
        for frame in ('short', 'medium', 'long', 'global'):
            minutes = int(self.timeframes.get(frame, 0) or 0)
            if minutes <= 0:
                continue
            suffix = timeframes.get(minutes)  # e.g. 15 -> '15m', 60 -> '1H'
            interval = _OKX_TO_HL_INTERVAL.get(suffix)
            if not interval:
                self.print(f"_subscribe_candles: no HL interval for {minutes}m")
                continue
            await ws.send_json({"method": "subscribe",
                                "subscription": {"type": "candle", "coin": self.symbol, "interval": interval}})

    @try_exc_async
    async def _subscribe_account(self, ws):
        await ws.send_json({"method": "subscribe",
                            "subscription": {"type": "webData2", "user": self.account_address}})

    @try_exc_async
    async def _subscribe_positions(self, ws):
        return  # positions arrive via webData2 (subscribed in _subscribe_account)

    @try_exc_async
    async def _subscribe_orders(self, ws):
        await ws.send_json({"method": "subscribe",
                            "subscription": {"type": "orderUpdates", "user": self.account_address}})
        await ws.send_json({"method": "subscribe",
                            "subscription": {"type": "userFills", "user": self.account_address}})

    @try_exc_async
    async def _subscribe_trigger_orders(self, ws):
        return  # HL trigger orders surface via orderUpdates/userFills, not a separate channel

    @try_exc_async
    async def process_ws_msg(self, msg, loop):
        if msg.type != aiohttp.WSMsgType.TEXT:
            return
        obj = json.loads(msg.data)
        channel = obj.get('channel')
        if channel == 'l2Book':
            await self._update_orderbook(obj)
        elif channel == 'trades':
            await self._update_public_trades(obj, loop)
        elif channel == 'candle':
            await self._update_candles(obj, loop)
        elif channel == 'orderUpdates':
            await self._update_orders(obj, loop)
        elif channel in ('userFills', 'userEvents'):
            await self._on_user_fills(obj, loop)
        elif channel == 'webData2':
            await self._update_positions(obj)
            await self._update_account(obj)
        elif channel == 'error':
            self.print(f"WS error: {obj}")

    @try_exc_async
    async def _update_orderbook(self, obj):
        data = obj.get('data', {})
        if data.get('coin') != self.symbol:
            return
        levels = data.get('levels', [[], []])
        bids = [[float(x['px']), float(x['sz'])] for x in (levels[0] or [])[:10]]
        asks = [[float(x['px']), float(x['sz'])] for x in (levels[1] or [])[:10]]
        if not bids or not asks:
            return
        last_ask = self.orderbook.get('ask_price')
        last_bid = self.orderbook.get('bid_price')
        ob = {'asks': asks, 'bids': bids, 'ask_price': asks[0][0], 'bid_price': bids[0][0],
              'timestamp': int(data.get('time', time.time() * 1000))}
        self.orderbook = ob
        if self.bot and (last_ask != ob['ask_price'] or last_bid != ob['bid_price']):
            await self.bot.check_for_triggers(ob)

    @try_exc_regular
    def _hl_order_update_to_okx(self, o: dict) -> dict:
        return {
            'ordId': o.get('oid'),
            'coin': o.get('coin', self.symbol),
            'instId': f"{o.get('coin', self.symbol)}-SWAP",
            'side': 'buy' if o.get('side') == 'B' else 'sell',
            'px': str(o.get('limitPx', 0)),
            'sz': str(o.get('sz', o.get('origSz', 0))),
            'fillSz': '0',
            'avgPx': '',
            'fee': '0',
            'cloid': str(o.get('cloid') or ''),
            'uTime': str(o.get('timestamp', int(time.time() * 1000))),
            'ordType': 'limit',
        }

    @try_exc_async
    async def _update_orders(self, obj, loop):
        """HL `orderUpdates`: maintain self.orders + order-web side effects on
        terminal status. Position/PnL/deal bookkeeping is done in _on_user_fills."""
        for upd in obj.get('data', []):
            o = upd.get('order', {})
            status = (upd.get('status') or '').strip()
            if o.get('coin') != self.symbol:
                continue
            rec = self._hl_order_update_to_okx(o)
            rec['state'] = 'live' if status == 'open' else status
            result = self.reformat_order(rec)
            oid = str(o.get('oid'))
            if status == 'open':
                self.orders[oid] = result
                continue
            if status == 'filled':
                if self.bot:
                    if (self.bot.stop_loss_order.get('client_id') is not None and
                            str(self.bot.stop_loss_order['client_id']) == str(result['client_id'])):
                        self.bot.stop_loss_order = {'client_id': None, 'price': None, 'size': None, 'side': None}
                    self.bot.last_sent_order = result if result['order_type'] == 'limit' else None
                    loop.create_task(self.bot.update_order_web(result))
                self.orders.pop(oid, None)
                continue
            # canceled / rejected / triggered / marginCanceled / reduceOnlyCanceled
            if result['client_id'] and self.bot:
                if result['client_id'] == str(self.bot.take_profit_order.get('client_id')):
                    self.bot.take_profit_order = {'client_id': None, 'price': None, 'size': None, 'side': None}
            self.orders.pop(oid, None)

    @try_exc_async
    async def _on_user_fills(self, obj, loop):
        """HL `userFills`/`userEvents`: authoritative executed qty/px/fee. Mirrors the
        position bookkeeping + insert_deal of okx.py _update_orders fill branch."""
        data = obj.get('data', {})
        if isinstance(data, dict):
            fills = data.get('fills', [])
            if data.get('isSnapshot'):
                # Snapshot replays historical fills — record their ids, don't re-book.
                for f in fills:
                    self._fill_seen.add((f.get('oid'), f.get('tid')))
                return
        else:
            fills = data if isinstance(data, list) else []
        for f in fills:
            if f.get('coin') != self.symbol:
                continue
            key = (f.get('oid'), f.get('tid'))
            if key in self._fill_seen:
                continue
            self._fill_seen.add(key)
            try:
                px = float(f['px'])
                sz = float(f['sz'])
            except (KeyError, TypeError, ValueError):
                continue
            fee = float(f.get('fee', 0) or 0)
            side = 'buy' if f.get('side') in ('B', 'b') else 'sell'
            usd = sz * px
            ts_ms = int(f.get('time', time.time() * 1000))
            result = {
                'datetime_exchange': datetime.datetime.fromtimestamp(ts_ms / 1000, datetime.timezone.utc),
                'timestamp': pd.Timestamp(ts_ms), 'timestamp_ms': ts_ms / 1000,
                'local_timestamp': pd.Timestamp.now(),
                'order_id': str(f.get('oid', '')), 'status': OrderStatus.FULLY_EXECUTED,
                'side': side, 'market': f"{self.symbol}-SWAP",
                'expect_price': px, 'expect_amount_coin': sz, 'expect_amount_usd': usd,
                'factual_price': px, 'factual_amount_coin': sz, 'factual_amount_usd': usd,
                'factual_fee': abs(fee) / usd if usd else 0,
                'client_id': str(f.get('cloid') or ''), 'order_type': 'limit',
            }
            client_id_int = self._client_id_int_for_sent_map(result['client_id'])
            if client_id_int is not None and self.bot:
                sent_data = self.bot.sent_orders_exp_px.get(client_id_int, {'price': 0, 'reason': 'Unknown', 'timestamp': 0})
            else:
                sent_data = {'price': 0, 'reason': 'Exchange triggered', 'timestamp': 0}
            expect_price = sent_data['price']
            reason = self.get_order_subtype(sent_data, client_id_int) or 'Unknown'
            ping = (result['timestamp_ms'] - sent_data['timestamp']) if sent_data.get('timestamp') else 0.0
            q_old = float(self.position['amount'])
            e_old = float(self.position.get('entry_price') or 0.0)
            if side == 'buy':
                self.position['amount'] += sz
                self.position['amount_usd'] += usd
            else:
                self.position['amount'] -= sz
                self.position['amount_usd'] -= usd
            q_new = float(self.position['amount'])
            self.position['entry_price'] = self._avg_entry_after_fill(q_old, e_old, side, sz, px, q_new)
            self.position['last_change_time'] = ts_ms
            if expect_price in (0, None):
                expect_price = result['expect_price']
            if self.database:
                deal_row = {**result, 'factual_price': px}
                loop.create_task(self.database.insert_deal(deal_row, self.position, self.get_balance(),
                                                           expect_price, ping, reason))

    @try_exc_async
    async def _update_trigger_orders(self, obj, loop):
        """Interface parity with okx.py. HL has no separate algo WS channel —
        trigger-order fills arrive via userFills, so delegate there."""
        await self._on_user_fills(obj, loop)

    @try_exc_async
    async def _update_positions(self, obj):
        chs = obj.get('data', {}).get('clearinghouseState') or obj.get('data', {})
        positions = chs.get('assetPositions', [])
        if not positions and 'assetPositions' not in chs:
            return
        last_position = self.position.copy()
        coins_present = []
        found = False
        for ap in positions:
            pos = ap.get('position', {})
            coin = pos.get('coin')
            coins_present.append(coin)
            szi = float(pos.get('szi', 0) or 0)
            entry = float(pos.get('entryPx', 0) or 0)
            value = float(pos.get('positionValue', 0) or 0)
            pnl = float(pos.get('unrealizedPnl', 0) or 0)
            inst = f"{coin}-SWAP"
            self.all_positions[inst] = {
                'side': 'LONG' if szi > 0 else 'SHORT',
                'amount_usd': value if szi > 0 else -value,
                'amount': szi,
                'entry_price': entry,
                'mark_px': (value / abs(szi)) if szi else 0,
            }
            if coin == self.symbol and abs(szi) > 1e-12:
                found = True
                mark = (value / abs(szi)) if szi else self.get_current_price()
                self.position = {
                    'side': 'LONG' if szi > 0 else 'SHORT',
                    'amount_usd': value if szi > 0 else -value,
                    'amount': szi,
                    'entry_price': entry,
                    'top_pnl': pnl if last_position.get('top_pnl', 0) < pnl else last_position.get('top_pnl', 0),
                    'mark_px': mark,
                    'pnl': pnl,
                    'timestamp': int(time.time() * 1000),
                    'last_entry_price': last_position.get('entry_price', 0),
                    'last_timestamp': last_position.get('timestamp', 0),
                    'last_change_time': int(chs.get('time', time.time() * 1000)),
                }
        if not found and self.symbol in coins_present:
            self.position = {'side': 'NONE', 'amount_usd': 0, 'amount': 0, 'entry_price': 0,
                             'top_pnl': 0, 'mark_px': self.get_current_price(),
                             'pnl': 0, 'timestamp': int(time.time() * 1000),
                             'last_entry_price': 0, 'last_timestamp': 0, 'last_change_time': 0}

    @try_exc_async
    async def _update_account(self, obj):
        chs = obj.get('data', {}).get('clearinghouseState') or obj.get('data', {})
        margin = chs.get('marginSummary', {}) or {}
        if margin:
            self.balance = {'free': float(chs.get('withdrawable', 0) or 0),
                            'total': float(margin.get('accountValue', 0) or 0),
                            'timestamp': round(datetime.datetime.now(datetime.timezone.utc).timestamp())}

    @try_exc_async
    async def _run_ws_loop(self, connection_type, loop, endpoint):
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(endpoint, heartbeat=30) as ws:
                if connection_type == 'market':
                    await self._subscribe_orderbook(ws)
                    await self._subscribe_public_trades(ws)
                    await self._subscribe_candles(ws)
                    loop.create_task(self._update_new_candle())
                else:  # user
                    if self.database is None:
                        self.database = Database(self.symbol)
                    self._ws_private = ws
                    await self._subscribe_account(ws)
                    await self._subscribe_orders(ws)
                loop.create_task(self._ping(ws, loop, None))
                async for msg in ws:
                    await self.process_ws_msg(msg, loop)
                await ws.close()

    @try_exc_regular
    def _run_ws(self, connection_type, loop, endpoint):
        while True:
            try:
                loop.run_until_complete(self._run_ws_loop(connection_type, loop, endpoint))
            except Exception as e:
                self.print(f"error running ws loop: {connection_type} {e}")
                time.sleep(0.2)

    @try_exc_async
    async def _ping(self, ws, loop, queue):
        while True:
            try:
                await ws.send_json({"method": "ping"})
            except Exception as e:
                self.print(f"_ping error: {e!r}")
                return
            await asyncio.sleep(30)

    @try_exc_regular
    def _run_order_loop(self, loop, queue, queue_response):
        while True:
            try:
                loop.run_until_complete(self.orders_processing_loop(loop, queue, queue_response))
            except Exception as e:
                self.print(f"order loop unexpected error: {e}")
                time.sleep(1)

    async def orders_processing_loop(self, loop, queue, queue_response):
        self.print("orders_processing_loop started")
        loop.create_task(self._ghost_check_loop(queue, loop))
        while True:
            try:
                task = queue.get_nowait()
                task_type, task_data = task[0], task[1]
                if task_type == 'create_order':
                    await self.create_order(task_data['price'], task_data['size'], task_data['side'],
                                            task_data.get('client_id'), task_data.get('reduceOnly', False),
                                            queue_response, loop)
                elif task_type == 'cancel_order':
                    await self.cancel_order(task_data.get('order_id'), task_data.get('client_id'), None, queue_response)
                elif task_type == 'batch_orders':
                    await self.ws_batch_orders(task_data[1], task_data[0], queue_response, None)
                elif task_type == 'batch_orders_modify':
                    await self.ws_batch_orders_modify(task_data[1], task_data[0], queue_response, None)
                elif task_type == 'batch_orders_cancel':
                    await self.ws_batch_orders_cancel(task_data, None, queue_response)
                await asyncio.sleep(self.rate_limit)
            except asyncio.QueueEmpty:
                await asyncio.sleep(0.0011)
            except Exception as e:
                self.print(f"orders_processing_loop error: {e!r}")
                await asyncio.sleep(0.0011)

    @try_exc_async
    async def _ghost_check_loop(self, queue, loop):
        while True:
            await asyncio.sleep(15)
            if self.bot:
                try:
                    await self.check_ghost_orders(queue, loop)
                except Exception as e:
                    self.print(f"ghost check error: {e!r}")

    @try_exc_async
    async def check_ghost_orders(self, queue, loop):
        now_mono = time.monotonic()
        if now_mono - self._last_ghost_check_mono < 14.0:
            return
        self._last_ghost_check_mono = now_mono
        valid_orders = [str(o.client_id) for o in self.bot.bid_orders + self.bot.ask_orders]
        if self.bot.take_profit_order['client_id']:
            valid_orders.append(str(self.bot.take_profit_order['client_id']))
        all_orders = await self._get_all_orders_async()
        ghost_orders = []
        for order_id, order in all_orders.items():
            if order['market'].startswith(self.symbol) and order.get('client_id') not in valid_orders:
                ghost_orders.append(Order(order_id=order_id))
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
        if ghost_orders:
            queue.put_nowait(('batch_orders_cancel', ghost_orders))
            self.print(f"cancelled {len(ghost_orders)} ghost orders")
        algo_orders = await self._get_all_algo_orders_async()
        ghost_algo_ids = [aid for aid, order in (algo_orders or {}).items()
                          if order['market'].startswith(self.symbol) and order.get('client_id') not in valid_orders]
        for algo_id in ghost_algo_ids:
            await loop.run_in_executor(None, lambda aid=algo_id: self.cancel_trigger_algo_order(order_id=aid))
        if ghost_algo_ids:
            self.print(f"cancelled {len(ghost_algo_ids)} ghost ALGO orders")
        # Periodic position resync (mirror okx.py).
        self._pos_resync_counter += 1
        if self._force_pos_resync or self._pos_resync_counter >= 4:
            self._pos_resync_counter = 0
            self._force_pos_resync = False
            try:
                last_change_ms = float(self.position.get('last_change_time') or 0)
            except (TypeError, ValueError):
                last_change_ms = 0
            if time.time() * 1000 - last_change_ms >= 5000:
                local_amt_before = float(self.position.get('amount') or 0)
                fresh = await loop.run_in_executor(None, self.get_http_position)
                if fresh:
                    local_amt = float(self.position.get('amount') or 0)
                    rest_amt = float(fresh.get('amount') or 0)
                    if local_amt != local_amt_before:
                        self.print(f"POSITION RESYNC skipped: fill during fetch ({local_amt_before} -> {local_amt})")
                    elif abs(rest_amt - local_amt) >= float(self.instrument['step_size']):
                        self.print(f"POSITION RESYNC: local {local_amt} -> REST {rest_amt} — adopting REST")
                        self.position.update(fresh)

    # ----------------------------------------------------------- batch orders
    @try_exc_async
    async def ws_batch_orders(self, orders: list, request_id, queue_response, ws):
        asset = self.instrument['instrument_id_code']
        wires = []
        for o in orders:
            is_buy = o.order_side == OrderType.BID
            wires.append(self._order_wire(asset, is_buy, o.price, o.size, False, to_cloid_hex(o.client_id)))
        action = {"type": "order", "orders": wires, "grouping": "na"}
        try:
            resp = self._post_exchange(action)
        except Exception as e:
            self.print(f"ws_batch_orders error: {e}")
            queue_response.put_nowait({request_id: [{"sCode": "51000", "sMsg": str(e),
                                                     "clOrdId": str(o.client_id)} for o in orders]})
            return
        statuses_raw = self._order_statuses(resp)
        out = []
        if statuses_raw is None:
            out = [{"sCode": "1", "sMsg": str(resp), "clOrdId": str(o.client_id)} for o in orders]
        else:
            for o, st in zip(orders, statuses_raw):
                if isinstance(st, dict) and ('resting' in st or 'filled' in st):
                    oid = (st.get('resting') or st.get('filled')).get('oid')
                    out.append({"ordId": str(oid), "clOrdId": str(o.client_id), "sCode": "0", "sMsg": ""})
                else:
                    err = st.get('error') if isinstance(st, dict) else str(st)
                    out.append({"clOrdId": str(o.client_id), "sCode": "1", "sMsg": str(err)})
        queue_response.put_nowait({request_id: out})

    @try_exc_async
    async def ws_batch_orders_modify(self, orders: list, request_id, queue_response, ws):
        asset = self.instrument['instrument_id_code']
        modifies, order_objs = [], []
        for o in orders:
            oid = getattr(o, 'order_id', None)
            if not oid:
                oid = next((k for k, v in self.orders.items() if str(v.get('client_id')) == str(o.client_id)), None)
            if not oid:
                continue
            is_buy = o.order_side == OrderType.BID
            wire = self._order_wire(asset, is_buy, o.price, o.size, False, to_cloid_hex(o.client_id))
            modifies.append({"oid": int(oid) if str(oid).isdigit() else oid, "order": wire})
            order_objs.append(o)
        if not modifies:
            queue_response.put_nowait({request_id: []})
            return
        try:
            resp = self._post_exchange({"type": "batchModify", "modifies": modifies})
        except Exception as e:
            self.print(f"ws_batch_orders_modify error: {e}")
            queue_response.put_nowait({request_id: [{"sCode": "1", "clOrdId": str(o.client_id)} for o in order_objs]})
            return
        statuses_raw = self._order_statuses(resp)
        out = []
        if statuses_raw is None:
            out = [{"sCode": "1", "sMsg": str(resp), "clOrdId": str(o.client_id)} for o in order_objs]
        else:
            for o, st in zip(order_objs, statuses_raw):
                if isinstance(st, dict) and ('resting' in st or 'filled' in st):
                    oid = (st.get('resting') or st.get('filled')).get('oid')
                    out.append({"ordId": str(oid), "clOrdId": str(o.client_id), "sCode": "0"})
                else:
                    err = st.get('error') if isinstance(st, dict) else str(st)
                    out.append({"clOrdId": str(o.client_id), "sCode": "1", "sMsg": str(err)})
        queue_response.put_nowait({request_id: out})

    @try_exc_async
    async def ws_batch_orders_cancel(self, orders: list, ws, queue_response):
        asset = self.instrument['instrument_id_code']
        oid_cancels, cloid_cancels = [], []
        for o in orders:
            if getattr(o, 'order_id', None):
                oid_cancels.append({"a": int(asset), "o": int(o.order_id)})
            elif getattr(o, 'client_id', None):
                cloid_cancels.append({"asset": int(asset), "cloid": to_cloid_hex(o.client_id)})
        try:
            if oid_cancels:
                self._post_exchange({"type": "cancel", "cancels": oid_cancels})
            if cloid_cancels:
                self._post_exchange({"type": "cancelByCloid", "cancels": cloid_cancels})
        except Exception as e:
            self.print(f"ws_batch_orders_cancel error: {e}")
        if queue_response:
            queue_response.put_nowait({self.id_generator(): []})

    async def place_batch_orders(self, orders: list):
        asset = self.instrument['instrument_id_code']
        wires = [self._order_wire(asset, o.order_side == OrderType.BID, o.price, o.size,
                                  False, to_cloid_hex(o.client_id)) for o in orders]
        resp = self._post_exchange({"type": "order", "orders": wires, "grouping": "na"})
        statuses_raw = self._order_statuses(resp) or []
        out = []
        for o, st in zip(orders, statuses_raw):
            if isinstance(st, dict) and ('resting' in st or 'filled' in st):
                oid = (st.get('resting') or st.get('filled')).get('oid')
                out.append({"ordId": str(oid), "clOrdId": str(o.client_id), "sCode": "0"})
            else:
                out.append({"clOrdId": str(o.client_id), "sCode": "1", "sMsg": str(st)})
        return out

    async def modify_batch_orders(self, orders: list):
        asset = self.instrument['instrument_id_code']
        modifies = []
        for o in orders:
            oid = getattr(o, 'order_id', None) or next(
                (k for k, v in self.orders.items() if str(v.get('client_id')) == str(o.client_id)), None)
            if oid:
                wire = self._order_wire(asset, o.order_side == OrderType.BID, o.price, o.size,
                                        False, to_cloid_hex(o.client_id))
                modifies.append({"oid": int(oid) if str(oid).isdigit() else oid, "order": wire})
        if modifies:
            self._post_exchange({"type": "batchModify", "modifies": modifies})
        return []

    # -------------------------------------------------------------- lifecycle
    @try_exc_regular
    def run(self, queue, queue_response):
        self.queue = queue
        self.queue_response = queue_response
        self.get_orderbook_http()
        wst_market = threading.Thread(target=self._run_ws, args=['market', asyncio.new_event_loop(), self.ws_url])
        wst_market.daemon = True
        wst_market.start()
        wst_user = threading.Thread(target=self._run_ws, args=['user', asyncio.new_event_loop(), self.ws_url])
        wst_user.daemon = True
        wst_user.start()
        wst_orders = threading.Thread(target=self._run_order_loop, args=[self.order_loop, queue, queue_response])
        wst_orders.daemon = True
        wst_orders.start()
        self.set_leverage()
        time.sleep(10)

    def close(self):
        try:
            self.print("Closing Hyperliquid client...")
            if hasattr(self, 'order_loop') and self.order_loop:
                try:
                    self.order_loop.stop()
                except Exception as e:
                    self.print(f"Error stopping order loop: {e}")
            try:
                self.cancel_all_orders()
                self.print("All orders cancelled during close")
            except Exception as e:
                self.print(f"Error cancelling orders during close: {e}")
            self.print("Hyperliquid client closed.")
        except Exception as e:
            self.print(f"Error during close: {e}")
