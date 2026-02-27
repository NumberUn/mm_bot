"""
Hyperliquid exchange client with the same interface and method outcomes as OKXClient (okx.py).
Uses Hyperliquid API: https://api.hyperliquid.xyz (mainnet) / https://api.hyperliquid-testnet.xyz (testnet).
Config: [HYPERLIQUID] or [OKX] with private_key, account_address; optional base_url for testnet.
Requires: pip install hyperliquid-python-sdk eth-account
"""
from __future__ import annotations

import json
import datetime
import time
import threading
import asyncio
import aiohttp
import uvloop
import socket
import inspect
import random
import string
import requests

from core.telegram import Telegram, TG_Groups
from database import Database
from core.enums import OrderType, Candle, OrderStatus, Order, timeframes
from fetch_historical_data import DataFetcher
import pandas as pd
import numpy as np
from aiohttp.resolver import AsyncResolver
from core.wrappers import try_exc_async, try_exc_regular

asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())

# Optional: Hyperliquid SDK (Info + Exchange)
try:
    import eth_account
    from hyperliquid.info import Info
    from hyperliquid.exchange import Exchange
    from hyperliquid.utils.constants import MAINNET_API_URL
    from hyperliquid.utils.signing import sign_l1_action, get_timestamp_ms, order_request_to_order_wire, order_wires_to_order_action
    from hyperliquid.utils.types import Cloid
    _HL_AVAILABLE = True
except ImportError as e:
    _HL_AVAILABLE = False
    _HL_IMPORT_ERROR = str(e)
    Cloid = None  # type: ignore


# API URLs (mirror GitBook)
HL_MAINNET = "https://api.hyperliquid.xyz"
HL_TESTNET = "https://api.hyperliquid-testnet.xyz"
WS_MAINNET = "wss://api.hyperliquid.xyz/ws"
WS_TESTNET = "wss://api.hyperliquid-testnet.xyz/ws"


class HyperliquidClient:
    """Hyperliquid client with OKX-compatible interface (same method names and return shapes)."""

    BASE_URL = HL_MAINNET
    WS_PBL = WS_MAINNET
    WS_PRV = WS_MAINNET
    WS_CND = WS_MAINNET
    EXCHANGE_NAME = "Hyperliquid"

    def __init__(self, config, settings, bot=None, candles=None, lite_mode=False):
        if not _HL_AVAILABLE:
            raise RuntimeError(f"Hyperliquid SDK not installed: {_HL_IMPORT_ERROR}. Run: pip install hyperliquid-python-sdk eth-account")
        conf = config.get("HYPERLIQUID", config.get("OKX", {}))
        self.bot = bot
        self.leverage = float(settings["LEVERAGE"])
        self.file_name = str(__file__).split("/")[-1].split(".")[0]
        self.print(f"HyperliquidClient initialization started")
        self.queue = None
        self.symbol = settings["COIN"]
        self.base_url = conf.get("base_url", HL_MAINNET).rstrip("/")
        self.ws_url = WS_TESTNET if "testnet" in self.base_url else WS_MAINNET
        private_key = conf.get("private_key", conf.get("api_secret", ""))
        if not private_key:
            raise ValueError("HYPERLIQUID (or OKX) must have private_key or api_secret")
        self.wallet = eth_account.Account.from_key(private_key)
        self.account_address = conf.get("account_address", conf.get("api_key", self.wallet.address))
        if not self.account_address.startswith("0x"):
            self.account_address = self.wallet.address
        self.headers = {"Content-Type": "application/json", "Accept": "application/json", "Connection": "keep-alive"}
        self.last_ob_upd = None
        self.last_candle_upd = None
        self.telegram = Telegram()
        self._info = Info(self.base_url, skip_ws=True)
        self._exchange = Exchange(self.wallet, self.base_url, account_address=self.account_address)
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
            "second": 0,
            "short": int(settings["SHORT_TIMEFRAME"]),
            "medium": int(settings["MEDIUM_TIMEFRAME"]),
            "long": int(settings["LONG_TIMEFRAME"]),
            "global": int(settings["GLOBAL_TIMEFRAME"]),
        }
        self.frame_map = {
            int(self.timeframes["short"]): "short",
            int(self.timeframes["medium"]): "medium",
            int(self.timeframes["long"]): "long",
            int(self.timeframes["global"]): "global",
        }
        self.request_ids = {}
        self.local_candles = {
            "second": [0, 0, 0, 0, 0, 0, 0, 0, 0],
            "short": [0, 0, 0, 0, 0, 0, 0, 0, 0],
            "medium": [0, 0, 0, 0, 0, 0, 0, 0, 0],
            "long": [0, 0, 0, 0, 0, 0, 0, 0, 0],
            "global": [0, 0, 0, 0, 0, 0, 0, 0, 0],
        }
        self.last_candles_ts = {k: int(time.time()) for k in self.local_candles}
        self.last_candles = {k: v.copy() for k, v in self.local_candles.items()}
        self.local_candle = self.local_candles["second"]
        self.last_candle = self.last_candles["second"]
        self.first_count_done = False
        self.last_candle_ts = time.time()
        self.pings = []
        self.candles = []
        self.last_candle_update = {
            "second": int(time.time() * 1000),
            "short": int(time.time() * 1000),
            "medium": int(time.time() * 1000),
            "long": int(time.time() * 1000),
            "global": int(time.time() * 1000),
        }
        # When SHORT_TIMEFRAME=0 we build 1s candles from trades (HL has no 1s API).
        self._trades_1s_bucket = None  # {ts_sec, open, high, low, close, volume_coin, volume_usd} or None
        self._last_ghost_check_mono = time.monotonic()
        self.all_positions = {}
        self._agg_states = {"medium": None, "long": None, "global": None}
        self.data_fetcher = DataFetcher(self, self.symbol, 0)
        self.rate_limit = 0
        self.print(f"HyperliquidClient initialization completed")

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
        if not getattr(self, "candles_df", None) or len(self.candles_df) < 2:
            return []
        gaps = []
        for i in range(len(self.candles_df) - 1):
            if self.candles_df.index[i + 1] - self.candles_df.index[i] > pd.Timedelta(seconds=1):
                gaps.append(self.candles_df.index[i + 1])
        return gaps

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split("2026-")[-1][:18], self.file_name, line_number, *args, **kwargs)

    @try_exc_regular
    def request_instruments(self):
        meta = self._info.meta()
        out = []
        for asset_info in meta["universe"]:
            name = asset_info["name"]
            sz_dec = asset_info["szDecimals"]
            step = 10 ** (-sz_dec)
            out.append({
                "instId": f"{name}-SWAP",
                "ctValCcy": name,
                "settleCcy": "USDT",
                "state": "live",
                "tickSz": "0.1" if name == "BTC" else "0.01",
                "lotSz": str(step),
                "minSz": str(step),
                "ctVal": "1",
                "ctType": "linear",
            })
        return out

    @try_exc_regular
    def get_http_balance(self):
        state = self._info.user_state(self.account_address)
        withdrawable = float(state.get("withdrawable", 0))
        margin = state.get("marginSummary", {}) or state.get("crossMarginSummary", {})
        total = float(margin.get("accountValue", withdrawable))
        return {
            "free": withdrawable,
            "total": total,
            "timestamp": round(datetime.datetime.now(datetime.timezone.utc).timestamp()),
        }

    @try_exc_regular
    def get_orderbook(self):
        return self.orderbook

    @try_exc_regular
    def get_orderbook_http(self):
        l2 = self._info.l2_snapshot(self.symbol)
        levels = l2.get("levels", [[], []])
        bids = [[float(lev["px"]), float(lev["sz"])] for lev in (levels[0] or [])[:10]]
        asks = [[float(lev["px"]), float(lev["sz"])] for lev in (levels[1] or [])[:10]]
        if not bids:
            mids = self._info.all_mids()
            mid = float(mids.get(self.symbol, 0))
            bids = [[mid - 0.5, 0.01]]
            asks = [[mid + 0.5, 0.01]]
        ts = int(l2.get("time", time.time() * 1000))
        ob = {"asks": asks, "bids": bids, "timestamp": ts}
        self.orderbook = ob
        return ob

    @try_exc_regular
    def get_instrument(self, symbol):
        resp = self.request_instruments()
        for inst in resp:
            if inst["ctValCcy"] == symbol and inst["settleCcy"] == "USDT":
                contract_value = 1.0
                step_size = float(inst["lotSz"])
                min_size = float(inst["minSz"])
                quantity_precision = max(1, len(str(step_size).split(".")[-1]) if "." in str(step_size) else 1)
                tick = float(inst["tickSz"])
                price_precision = self.get_price_precision(tick)
                self.print(f"Instrument: {inst['instId']}")
                return {
                    "instrument_id": inst["instId"],
                    "coin": inst["ctValCcy"],
                    "state": inst["state"],
                    "settleCcy": inst["settleCcy"],
                    "tick_size": tick,
                    "step_size": step_size,
                    "contract_value": contract_value,
                    "quantity_precision": quantity_precision,
                    "min_size": min_size,
                    "price_precision": price_precision,
                }
        raise ValueError(f"Instrument not found for {symbol}")

    @try_exc_regular
    def get_http_position(self):
        state = self._info.user_state(self.account_address)
        positions = state.get("assetPositions", [])
        for ap in positions:
            pos = ap.get("position", {})
            if pos.get("coin") != self.symbol:
                continue
            szi = float(pos.get("szi", 0))
            if abs(szi) < 1e-12:
                continue
            entry = float(pos.get("entryPx", 0) or 0)
            mark = float(self._info.all_mids().get(self.symbol, entry))
            value = float(pos.get("positionValue", 0))
            pnl = float(pos.get("unrealizedPnl", 0))
            side = "LONG" if szi > 0 else "SHORT"
            amount = abs(szi)
            amount_usd = value if szi > 0 else -value
            return {
                "side": side,
                "amount_usd": amount_usd,
                "amount": self.fit_size(amount),
                "entry_price": entry,
                "pnl": pnl,
                "timestamp": int(time.time() * 1000),
                "last_entry_price": 0,
                "last_timestamp": 0,
                "top_pnl": 0,
                "last_change_time": int(time.time() * 1000),
            }
        return {
            "side": "NONE",
            "amount_usd": 0,
            "amount": 0,
            "entry_price": 0,
            "pnl": 0,
            "timestamp": 0,
            "last_entry_price": 0,
            "last_timestamp": 0,
            "top_pnl": 0,
            "last_change_time": 0,
        }

    @try_exc_regular
    def get_position(self):
        return self.position.get("amount", 0)

    @try_exc_regular
    def get_fee(self):
        return getattr(self, "fee", 0)

    @try_exc_regular
    def get_tick_size(self):
        return self.instrument["tick_size"]

    @try_exc_regular
    def get_min_size(self):
        return self.instrument["min_size"]

    @try_exc_regular
    def get_balance(self):
        return self.balance.get("total", 0)

    @try_exc_regular
    def get_balance_btc(self):
        return self.balance.get("total", 0) / self.get_current_price()

    @try_exc_regular
    def get_current_price(self):
        ob = self.get_orderbook()
        if ob and ob.get("bids") and ob.get("asks"):
            return (ob["bids"][0][0] + ob["asks"][0][0]) / 2
        self.get_orderbook_http()
        ob = self.orderbook
        return (ob["bids"][0][0] + ob["asks"][0][0]) / 2

    @try_exc_regular
    def fit_price(self, price):
        tick_size = self.instrument["tick_size"]
        price_precision = self.instrument["price_precision"]
        rounded_price = round(price / tick_size) * tick_size
        return round(rounded_price, price_precision)

    @try_exc_regular
    def fit_size(self, size):
        quantity_precision = self.instrument["quantity_precision"]
        step_size = self.instrument["step_size"]
        precised_amount = int(size / step_size) * step_size
        return round(precised_amount, quantity_precision)

    @staticmethod
    @try_exc_regular
    def get_price_precision(tick_size):
        if "." in str(tick_size):
            return len(str(tick_size).split(".")[1])
        if "e-" in str(tick_size).lower():
            return int(str(tick_size).lower().split("e-")[1])
        return 0

    @try_exc_regular
    def get_contract_value(self):
        return self.instrument["contract_value"]

    @try_exc_regular
    def get_last_web_order(self, side: OrderType):
        min_price = float("inf")
        max_price = float("-inf")
        position_expand = 0
        for order in self.orders.values():
            if order["side"] == side:
                position_expand += order["expect_amount_coin"]
                if side == OrderType.BID:
                    if order["expect_price"] < min_price:
                        min_price = order["expect_price"]
                else:
                    if order["expect_price"] > max_price:
                        max_price = order["expect_price"]
        price = min_price if side == OrderType.BID else max_price
        return price, position_expand

    @staticmethod
    @try_exc_regular
    def get_timestamp():
        now = datetime.datetime.now(datetime.timezone.utc)
        return now.isoformat("T", "milliseconds").split("+")[0] + "Z"

    @staticmethod
    @try_exc_regular
    def id_generator(size=2, chars=string.ascii_letters):
        return "".join(random.choice(chars) for _ in range(size))

    def get_order_status(self, order):
        # Hyperliquid open order: live. Filled/cancel from fills or updates.
        status = order.get("status") if isinstance(order, dict) else getattr(order, "status", None)
        if status == "live" or order.get("oid") and not order.get("fillSz"):
            return OrderStatus.NEW
        if status == "filled" or order.get("fillSz") and float(order.get("fillSz", 0)) >= float(order.get("sz", 0)):
            return OrderStatus.FULLY_EXECUTED
        if status == "canceled":
            return OrderStatus.NOT_EXECUTED
        return OrderStatus.PARTIALLY_EXECUTED

    @try_exc_regular
    def reformat_order(self, order):
        # Map HL order to OKX-like dict. HL open_orders: coin, limitPx, oid, side (A/B), sz, timestamp; no clOrdId in open_orders.
        contract_value = self.get_contract_value()
        oid = order.get("oid", order.get("orderId", ""))
        market = order.get("instId", f"{order.get('coin', self.symbol)}-SWAP")
        side = "buy" if order.get("side", order.get("side", "B")) == "B" else "sell"
        expect_price = float(order.get("limitPx", order.get("px", order.get("limit_px", 0))))
        sz = float(order.get("sz", order.get("origSz", order.get("sz", 0))))
        fill_sz = float(order.get("fillSz", order.get("filledSz", 0)))
        avg_px = order.get("avgPx", order.get("avgPx"))
        if avg_px is not None:
            avg_px = float(avg_px)
        fact_price = avg_px or expect_price
        usd_size = (fill_sz / contract_value) * fact_price if fill_sz else 0
        real_fee = abs(float(order.get("fee", 0))) / usd_size if usd_size else 0
        u_time = order.get("timestamp", order.get("uTime", int(time.time() * 1000)))
        if isinstance(u_time, (int, float)):
            ts_ms = u_time if u_time > 1e12 else u_time * 1000
        else:
            ts_ms = int(time.time() * 1000)
        return {
            "datetime_exchange": datetime.datetime.fromtimestamp(ts_ms / 1000, datetime.timezone.utc),
            "timestamp": pd.Timestamp(ts_ms, unit="ms"),
            "timestamp_ms": ts_ms / 1000,
            "local_timestamp": pd.Timestamp.now(),
            "order_id": str(oid),
            "status": self.get_order_status(order),
            "side": side,
            "market": market,
            "expect_price": expect_price,
            "expect_amount_coin": sz / contract_value,
            "expect_amount_usd": expect_price * sz / contract_value,
            "factual_price": fact_price,
            "factual_amount_coin": fill_sz / contract_value if fill_sz else 0,
            "factual_amount_usd": usd_size,
            "factual_fee": real_fee,
            "client_id": str(order.get("clOrdId", order.get("cloid", ""))),
            "order_type": order.get("ordType", "limit"),
        }

    @try_exc_regular
    def _get_all_orders(self):
        raw = self._info.open_orders(self.account_address)
        if not raw:
            return {}
        reformatted = {}
        for o in raw:
            oid = o.get("oid")
            if oid is None:
                continue
            # Build OKX-like raw order for reformat_order
            rec = {
                "oid": oid,
                "instId": f"{o.get('coin', self.symbol)}-SWAP",
                "side": "buy" if o.get("side") == "B" else "sell",
                "px": str(o.get("limitPx", 0)),
                "sz": str(o.get("sz", 0)),
                "fillSz": "0",
                "avgPx": "",
                "fee": "0",
                "clOrdId": "",
                "uTime": str(o.get("timestamp", int(time.time() * 1000))),
                "state": "live",
                "ordType": "limit",
            }
            reformatted[str(oid)] = self.reformat_order(rec)
        return reformatted

    @try_exc_regular
    def unpack_all_orders(self, response):
        if isinstance(response, dict) and response.get("code") != "0":
            self.print(f"error get all orders: {response.get('msg', response)}")
            return {}
        orders = response if isinstance(response, list) else response.get("data", [])
        reformatted = {}
        for order in orders:
            oid = order.get("oid", order.get("ordId"))
            if oid is not None:
                rec = {
                    "oid": oid,
                    "instId": f"{order.get('coin', self.symbol)}-SWAP",
                    "side": "buy" if order.get("side") == "B" else "sell",
                    "px": str(order.get("limitPx", order.get("px", 0))),
                    "sz": str(order.get("sz", order.get("origSz", 0))),
                    "fillSz": str(order.get("fillSz", order.get("filledSz", 0))),
                    "avgPx": str(order.get("avgPx", "")),
                    "fee": str(order.get("fee", 0)),
                    "clOrdId": str(order.get("cloid", order.get("clOrdId", ""))),
                    "uTime": str(order.get("timestamp", order.get("uTime", int(time.time() * 1000)))),
                    "state": order.get("status", "live"),
                    "ordType": "limit",
                }
                reformatted[str(oid)] = self.reformat_order(rec)
        return reformatted

    def get_order_subtype(self, sent_data, client_id_int):
        reason = sent_data.get("reason", "limit")
        if self.bot and (tp_cl_id := self.bot.take_profit_order.get("client_id")):
            if client_id_int == tp_cl_id:
                reason = "take_profit"
        return reason

    def convert_order_price_to_string(self, price):
        if "e-" in str(price):
            parts = str(price).split("e-")
            price = "0." + "0" * (int(parts[1]) - 1) + "".join(parts[0].split("."))
        return str(price)

    def _to_cloid(self, client_id):
        """Convert client_id (int or str) to Hyperliquid Cloid; 128-bit hex expected by API."""
        if client_id is None or Cloid is None:
            return None
        try:
            s = str(client_id)
            if s.isdigit():
                s = hex(int(s))[2:].zfill(32)
            return Cloid.from_str(s)
        except Exception:
            return None

    # ---------- Order placement (Exchange) ----------
    @try_exc_async
    async def create_order(self, price, size, side, client_id=None, reduceOnly=False, queue_response=None, loop=None):
        side_buy = side == OrderType.BID
        order_type = {"limit": {"tif": "Gtc"}}
        cloid = self._to_cloid(client_id)
        try:
            if price == 0:
                resp = self._exchange.market_open(self.symbol, side_buy, size, reduce_only=reduceOnly, cloid=cloid)
            else:
                resp = self._exchange.order(
                    self.symbol, side_buy, size, float(price), order_type, reduce_only=reduceOnly, cloid=cloid
                )
        except Exception as e:
            self.print(f"create order error: {e}")
            if queue_response:
                queue_response.put_nowait({self.id_generator(): [{"sCode": "1", "sMsg": str(e)}]})
            return None
        status = resp.get("status") if isinstance(resp, dict) else None
        if status == "ok" and isinstance(resp, dict) and resp.get("response", {}).get("data", {}).get("statuses"):
            st = resp["response"]["data"]["statuses"][0]
            if isinstance(st, dict) and "resting" in st:
                oid = st["resting"].get("oid")
                if queue_response:
                    queue_response.put_nowait({self.id_generator(): [{"ordId": str(oid), "sCode": "0"}]})
                return str(oid)
        if queue_response:
            queue_response.put_nowait({self.id_generator(): [{"sCode": "1", "sMsg": str(resp)}]})
        return None

    @try_exc_async
    async def cancel_order(self, order_id, client_id, ws, queue_response):
        rid = self.id_generator()
        try:
            if order_id:
                self._exchange.cancel(self.symbol, order_id)
            elif client_id:
                self._exchange.cancel_by_cloid(self.symbol, self._to_cloid(client_id))
        except Exception as e:
            self.print(f"error cancel order: {e}")
            self.restart_ws = True
            if queue_response:
                queue_response.put_nowait({rid: []})
            return
        if queue_response:
            queue_response.put_nowait({rid: [{"sCode": "0"}]})

    @try_exc_async
    async def ws_batch_orders(self, orders: list, request_id, queue_response, ws):
        order_requests = []
        for o in orders:
            order_requests.append({
                "coin": self.symbol,
                "is_buy": o.order_side == OrderType.BID,
                "sz": o.size,
                "limit_px": o.price,
                "order_type": {"limit": {"tif": "Gtc"}},
                "reduce_only": False,
                "cloid": self._to_cloid(o.client_id),
            })
        try:
            resp = self._exchange.bulk_orders(order_requests)
        except Exception as e:
            self.print(f"ws_batch_orders error: {e}")
            queue_response.put_nowait({request_id: [{"sCode": "51000", "sMsg": str(e)}]})
            self.restart_ws = True
            return
        statuses = []
        if isinstance(resp, dict) and resp.get("status") == "ok":
            data = resp.get("response", {}).get("data", {})
            for st in data.get("statuses", []):
                if isinstance(st, dict) and "resting" in st:
                    statuses.append({"ordId": str(st["resting"]["oid"]), "sCode": "0", "clOrdId": ""})
                else:
                    statuses.append(st if isinstance(st, dict) else {"sCode": "1", "sMsg": str(st)})
        else:
            statuses = [{"sCode": "1", "sMsg": str(resp)}]
        queue_response.put_nowait({request_id: statuses})

    @try_exc_async
    async def ws_batch_orders_modify(self, orders: list, request_id, queue_response, ws):
        modifies = []
        for o in orders:
            oid = getattr(o, "order_id", None) or next((v.get("order_id") for v in self.orders.values() if str(v.get("client_id")) == str(o.client_id)), None)
            if not oid:
                oid = self._to_cloid(o.client_id)
            if oid is None:
                continue
            oid_raw = int(oid) if isinstance(oid, str) and oid.isdigit() else oid
            mod = {
                "oid": oid_raw,
                "order": {
                    "coin": self.symbol,
                    "is_buy": o.order_side == OrderType.BID,
                    "sz": o.size,
                    "limit_px": o.price,
                    "order_type": {"limit": {"tif": "Gtc"}},
                    "reduce_only": False,
                },
            }
            modifies.append(mod)
        if not modifies:
            queue_response.put_nowait({request_id: []})
            return
        try:
            resp = self._exchange.bulk_modify_orders_new(modifies)
        except Exception as e:
            queue_response.put_nowait({request_id: [{"sCode": "51000"}]})
            self.restart_ws = True
            return
        statuses = []
        if isinstance(resp, dict) and resp.get("status") == "ok":
            for _ in modifies:
                statuses.append({"sCode": "0"})
        else:
            statuses = [{"sCode": "1", "sMsg": str(resp)}]
        queue_response.put_nowait({request_id: statuses})

    @try_exc_async
    async def ws_batch_orders_cancel(self, orders: list, ws, queue_response):
        for o in orders:
            try:
                if getattr(o, "order_id", None):
                    self._exchange.cancel(self.symbol, o.order_id)
                elif getattr(o, "client_id", None):
                    self._exchange.cancel_by_cloid(self.symbol, self._to_cloid(o.client_id))
            except Exception as ex:
                self.print(f"error cancel: {ex}")
        if queue_response:
            queue_response.put_nowait({self.id_generator(): []})

    @try_exc_regular
    def cancel_all_orders(self):
        try:
            open_orders = self._info.open_orders(self.account_address)
            if open_orders:
                cancels = [{"coin": o["coin"], "oid": o["oid"]} for o in open_orders if o.get("coin") == self.symbol]
                if cancels:
                    self._exchange.bulk_cancel(cancels)
        except Exception as e:
            self.print(f"cancel_all_orders: {e}")
        self.orders = self._get_all_orders()

    # ---------- Candles (HL: candleSnapshot; intervals 1m,3m,5m,15m,30m,1h,2h,4h,8h,12h,1d) ----------
    @try_exc_regular
    def get_candles(self, timeframe: int, days: float, symbol: str = None, start_date: str = None):
        symbol = symbol or self.symbol
        if timeframe >= 60:
            interval = f"{timeframe // 60}h"
        elif timeframe == 0:
            interval = "1m"
        else:
            interval = f"{timeframe}m"
        end_ms = int(time.time() * 1000)
        start_ms = end_ms - int(days * 24 * 60 * 60 * 1000)
        if start_date:
            start_ms = int(pd.Timestamp(start_date).timestamp() * 1000)
            end_ms = start_ms + int(days * 24 * 60 * 60 * 1000)
        candles = self._candles_request([], interval, start_ms, symbol)
        candles.sort(key=lambda c: int(c.timestamp))
        return candles

    @try_exc_regular
    def _candles_request(self, candles: list, interval: str, start_time_ms: int, symbol: str = None):
        symbol = symbol or self.symbol
        end_time_ms = start_time_ms + 300 * 60 * 1000
        raw = self._info.candles_snapshot(symbol, interval, start_time_ms, end_time_ms)
        if not raw:
            return candles
        for c in raw:
            ts = int(c.get("t", c.get("T", 0)))
            o, h, l, cl = float(c.get("o", 0)), float(c.get("h", 0)), float(c.get("l", 0)), float(c.get("c", 0))
            vol = float(c.get("v", 0))
            vol_coin = vol
            vol_usd = vol_coin * cl if cl else 0
            candles.append(Candle([ts, o, h, l, cl, vol_coin, vol_usd]))
        return candles

    # ---------- WebSocket stubs (same interface as OKX; can poll or add real WS later) ----------
    @try_exc_async
    async def _login(self, ws):
        pass

    @try_exc_async
    async def _run_ws_loop(self, connection_type, loop, endpoint):
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(endpoint) as ws:
                if connection_type == "orderbook":
                    await self._subscribe_orderbook_hl(ws)
                elif connection_type == "candles":
                    await self._subscribe_candles_hl(ws, loop)
                else:
                    await self._subscribe_user_hl(ws, loop)
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await self._process_ws_msg_hl(msg, loop)
                    elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                        break

    async def _subscribe_orderbook_hl(self, ws):
        await ws.send_json({"method": "subscribe", "subscription": {"type": "l2Book", "coin": self.symbol}})

    async def _subscribe_candles_hl(self, ws, loop):
        # When short is 0 we use 1s candles built from trades (HL has no 1s); subscribe to trades for that.
        if self.timeframes["short"] == 0:
            await ws.send_json({"method": "subscribe", "subscription": {"type": "trades", "coin": self.symbol}})
        for tf_name, minutes in [("short", self.timeframes["short"]), ("medium", self.timeframes["medium"]),
                                  ("long", self.timeframes["long"]), ("global", self.timeframes["global"])]:
            if minutes == 0:
                continue  # 1s mode: short candles come from trades, not candle feed
            interval = "1m" if minutes == 1 else f"{minutes}m" if minutes < 60 else f"{minutes // 60}h"
            await ws.send_json({"method": "subscribe", "subscription": {"type": "candle", "coin": self.symbol, "interval": interval}})

    async def _subscribe_user_hl(self, ws, loop):
        pass

    async def process_ws_msg(self, msg, loop):
        """OKX-compatible name; delegates to Hyperliquid WS handling."""
        await self._process_ws_msg_hl(msg, loop)

    async def _process_ws_msg_hl(self, msg, loop):
        try:
            obj = json.loads(msg.data)
        except Exception:
            return
        if "channel" in obj and obj["channel"] == "l2Book":
            data = obj.get("data", {})
            if data.get("coin") == self.symbol:
                levels = data.get("levels", [[], []])
                bids = [[float(l["px"]), float(l["sz"])] for l in (levels[0] or [])[:10]]
                asks = [[float(l["px"]), float(l["sz"])] for l in (levels[1] or [])[:10]]
                if bids and asks:
                    self.orderbook = {"asks": asks, "bids": bids, "timestamp": int(time.time() * 1000)}
                    if self.bot and getattr(self.bot, "trend_regime", False):
                        await self.bot.check_for_triggers(self.orderbook)
        elif "channel" in obj and obj["channel"] == "trades" and self.timeframes["short"] == 0:
            data = obj.get("data")
            if isinstance(data, list) and data:
                await self._on_trades_hl(data, loop)

    @try_exc_async
    async def _flush_1s_candle_hl(self, bucket, loop):
        """Emit one 1s candle from aggregated bucket and run same flow as OKX (manage_stop_loss, count_order_web, simulate_single_candle)."""
        if not bucket or bucket.get("volume_coin", 0) == 0:
            return
        ts_ms = bucket["ts_sec"] * 1000
        candle_obj = Candle([
            ts_ms,
            float(bucket["open"]),
            float(bucket["high"]),
            float(bucket["low"]),
            float(bucket["close"]),
            float(bucket["volume_coin"]),
            float(bucket["volume_usd"]),
        ])
        if self.bot:
            self.bot._check_cooldown()
        # Match OKX 1s path: do not append to self.candles (1s are not accumulated in short queue)
        if self.bot:
            await self.bot.manage_stop_loss(candle_obj.close)
            if self.bot.ready and self.bot.prediction:
                if not self.first_count_done:
                    await self.bot.count_order_web()
                    self.first_count_done = True
                self.bot.simulator.simulate_single_candle(candle_obj, prediction=self.bot.prediction)
        self.last_candle_update["second"] = ts_ms

    @try_exc_async
    async def _on_trades_hl(self, trades: list, loop):
        """Aggregate trades into 1s buckets; flush when second rolls over."""
        for t in trades:
            if t.get("coin") != self.symbol:
                continue
            try:
                tm = int(t.get("time", 0))
                px = float(t.get("px", 0))
                sz = float(t.get("sz", 0))
            except (TypeError, ValueError):
                continue
            ts_sec = tm // 1000
            bucket_ts_ms = ts_sec * 1000
            # Flush all completed seconds before this one
            if self._trades_1s_bucket is not None and self._trades_1s_bucket["ts_sec"] < ts_sec:
                await self._flush_1s_candle_hl(self._trades_1s_bucket, loop)
                self._trades_1s_bucket = None
            # Start or update bucket for ts_sec
            if self._trades_1s_bucket is None or self._trades_1s_bucket["ts_sec"] < ts_sec:
                self._trades_1s_bucket = {
                    "ts_sec": ts_sec,
                    "open": px,
                    "high": px,
                    "low": px,
                    "close": px,
                    "volume_coin": sz,
                    "volume_usd": sz * px,
                }
            else:
                b = self._trades_1s_bucket
                b["high"] = max(b["high"], px)
                b["low"] = min(b["low"], px)
                b["close"] = px
                b["volume_coin"] += sz
                b["volume_usd"] += sz * px

    @try_exc_async
    async def _update_candles(self, obj, loop):
        pass

    @try_exc_async
    async def _update_orders(self, obj, loop):
        pass

    @try_exc_async
    async def _update_positions(self, obj):
        pass

    @try_exc_async
    async def _update_account(self, obj):
        pass

    @try_exc_regular
    def _run_ws(self, connection_type, loop, endpoint):
        while True:
            try:
                loop.run_until_complete(self._run_ws_loop(connection_type, loop, endpoint))
            except Exception as e:
                self.print(f"ws loop error {connection_type}: {e}")
                time.sleep(1)

    @try_exc_regular
    def _run_order_loop(self, loop, queue, queue_response):
        while True:
            try:
                loop.run_until_complete(self._orders_processing_loop(loop, queue, queue_response))
            except Exception as e:
                self.print(f"order loop error: {e}")
                time.sleep(1)

    async def _orders_processing_loop(self, loop, queue, queue_response):
        while True:
            try:
                task = queue.get_nowait()
                task_type, task_data = task[0], task[1]
                if task_type == "create_order":
                    await self.create_order(
                        task_data["price"], task_data["size"], task_data["side"],
                        task_data.get("client_id"), task_data.get("reduceOnly", False),
                        queue_response, loop,
                    )
                elif task_type == "cancel_order":
                    await self.cancel_order(
                        task_data.get("order_id"), task_data.get("client_id"),
                        None, queue_response,
                    )
                elif task_type == "batch_orders":
                    await self.ws_batch_orders(task_data[1], task_data[0], queue_response, None)
                elif task_type == "batch_orders_modify":
                    await self.ws_batch_orders_modify(task_data[1], task_data[0], queue_response, None)
                elif task_type == "batch_orders_cancel":
                    await self.ws_batch_orders_cancel(task_data, None, queue_response)
                await asyncio.sleep(max(0, self.rate_limit))
            except asyncio.QueueEmpty:
                await asyncio.sleep(0.001)
            except Exception as e:
                if getattr(self, "restart_ws", False):
                    return
                await asyncio.sleep(0.001)

    async def check_ghost_orders(self, queue, loop):
        pass

    async def _ping(self, ws, loop, queue):
        while True:
            try:
                await ws.ping()
                if self.bot and queue:
                    await self.check_ghost_orders(queue, loop)
            except Exception:
                return
            await asyncio.sleep(15)

    def set_leverage(self):
        pass

    def run(self, queue, queue_response):
        self.queue = queue
        self.queue_response = queue_response
        self.get_orderbook_http()
        for connection_type in ("private", "candles", "orderbook"):
            t = threading.Thread(
                target=self._run_ws,
                args=(connection_type, asyncio.new_event_loop(), self.ws_url),
                daemon=True,
            )
            t.start()
        t_order = threading.Thread(
            target=self._run_order_loop,
            args=(self.order_loop, queue, queue_response),
            daemon=True,
        )
        t_order.start()
        self.set_leverage()
        time.sleep(2)

    def close(self):
        try:
            self.print("Closing Hyperliquid client...")
            self.cancel_all_orders()
            self.print("Hyperliquid client closed.")
        except Exception as e:
            self.print(f"Error during close: {e}")

    def close_position(self):
        client_id = self.get_client_id()
        pos = self.get_position()
        if pos > 0:
            self.queue.put_nowait(("create_order", {"price": 0, "size": pos, "side": OrderType.ASK, "client_id": client_id, "reduceOnly": True}))
        elif pos < 0:
            self.queue.put_nowait(("create_order", {"price": 0, "size": abs(pos), "side": OrderType.BID, "client_id": client_id, "reduceOnly": True}))

    @try_exc_async
    async def _get_all_orders_async(self):
        return self._get_all_orders()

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
        return "\nCandles do not match\nwebsocket | local"

    @staticmethod
    def get_timeframe_from_channel(channel):
        return channel.split("candle")[-1]

    async def place_batch_orders(self, orders: list):
        order_requests = []
        for o in orders:
            order_requests.append({
                "coin": self.symbol,
                "is_buy": o.order_side == OrderType.BID,
                "sz": o.size,
                "limit_px": o.price,
                "order_type": {"limit": {"tif": "Gtc"}},
                "reduce_only": False,
                "cloid": self._to_cloid(o.client_id),
            })
        resp = self._exchange.bulk_orders(order_requests)
        statuses = resp.get("response", {}).get("data", {}).get("statuses", [])
        return [{"ordId": str(s.get("resting", {}).get("oid", "")), "sCode": "0"} if isinstance(s, dict) and "resting" in s else s for s in statuses]

    async def modify_batch_orders(self, orders: list):
        modifies = []
        for o in orders:
            oid = getattr(o, "order_id", None) or next((v.get("order_id") for v in self.orders.values() if v.get("client_id") == str(o.client_id)), None)
            if oid:
                modifies.append({
                    "oid": int(oid) if isinstance(oid, str) and oid.isdigit() else oid,
                    "order": {"coin": self.symbol, "is_buy": o.order_side == OrderType.BID, "sz": o.size, "limit_px": o.price, "order_type": {"limit": {"tif": "Gtc"}}, "reduce_only": False},
                })
        if modifies:
            self._exchange.bulk_modify_orders_new(modifies)
        return []


if __name__ == "__main__":
    import configparser
    import sys
    config = configparser.ConfigParser()
    config.read(sys.argv[1], "utf-8")
    section = "HYPERLIQUID" if config.has_section("HYPERLIQUID") else "OKX"
    if not config.has_section(section):
        config[section] = {"private_key": "", "account_address": "", "base_url": HL_TESTNET}
    client = HyperliquidClient(config[section], config["SETTINGS"])
    print("Balance:", client.get_balance())
    print("Position:", client.get_position())
    print("Orders:", len(client.orders))
