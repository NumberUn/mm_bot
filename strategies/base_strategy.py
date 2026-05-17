from abc import ABC, abstractmethod
import inspect
import datetime
from typing import Dict, Optional
from random import randint
import pandas as pd
from core.enums import OrderType, Order, PredictionResult


class BaseStrategy(ABC):

    def __init__(self,
                 prediction_module,
                 settings: dict,
                 maker_fee: float,
                 taker_fee: float,
                 min_size: float,
                 last_id: int,
                 client):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.prediction_module = prediction_module
        self.settings = settings
        self.client = client
        self.exchange_fee_maker = maker_fee
        self.exchange_fee_taker = taker_fee
        self.min_size = min_size

        # Common config values
        self.max_leverage = float(settings['LEVERAGE'])
        self.base_balance = float(settings.get('BASE_BALANCE', 0) or 0)
        self.base_fee = float(settings['BASE_FEE'])
        self.slippage = float(settings['SLIPPAGE'])
        self.min_size_treshold = self.min_size * float(settings['MIN_SIZE_TRESHOLD'])
        self.timeframe_weights = {
            'short': float(settings['SHORT_TIMEFRAME_WEIGHT']),
            'medium': float(settings['MEDIUM_TIMEFRAME_WEIGHT']),
            'long': float(settings['LONG_TIMEFRAME_WEIGHT']),
            'global': float(settings['GLOBAL_TIMEFRAME_WEIGHT']),
        }
        self._debug = settings.get('STRATEGY_DEBUG', '0') == '1'

        # Common attributes with defaults (read by main.py / simulator)
        self.first_bid_price: float = 0
        self.first_ask_price: float = 0
        self.trade_params: dict = {}
        self.similar_counts: int = 0
        self.last_executed_client_id = None
        self.bb_upper: float = 0.0
        self.bb_lower: float = 0.0
        self.bb_middle: float = 0.0
        self.bb_position: float = 0.0

    # ------------------------------------------------------------------
    # Shared utility methods
    # ------------------------------------------------------------------

    def get_client_id(self) -> int:
        return randint(1, 9999999999999)

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2026-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    def unpack_prediction(self, prediction) -> str:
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

    def get_weighted_trend_strength(self, prediction) -> float:
        trend_strength = (
            prediction.trend_strength_short * self.timeframe_weights['short'] +
            prediction.trend_strength_medium * self.timeframe_weights['medium'] +
            prediction.trend_strength_long * self.timeframe_weights['long'] +
            prediction.trend_strength_global * self.timeframe_weights['global']
        )
        return trend_strength

    def get_weighted_volatility_score(self, prediction) -> float:
        volatility_score = (
            prediction.volatility_score_short * self.timeframe_weights['short'] +
            prediction.volatility_score_medium * self.timeframe_weights['medium'] +
            prediction.volatility_score_long * self.timeframe_weights['long'] +
            prediction.volatility_score_global * self.timeframe_weights['global']
        )
        return volatility_score

    # ------------------------------------------------------------------
    # Optional hooks (no-ops by default; override in subclasses)
    # ------------------------------------------------------------------

    def update_market_indicators(self, candle_index=None, current_price=None, prediction=None):
        """Update market indicators. Override in subclasses that need it."""
        pass

    def expand_web_side(self, side, order_size, order_price, current_time, position, bid_orders, ask_orders):
        """Expand web on one side. Override in subclasses that need it."""
        raise NotImplementedError(f"{self.__class__.__name__} does not implement expand_web_side")

    def get_takeprofit(self, prediction, current_price: float) -> float:
        """Return take-profit fraction. Override in subclasses that need it."""
        raise NotImplementedError(f"{self.__class__.__name__} does not implement get_takeprofit")

    # ------------------------------------------------------------------
    # Abstract interface
    # ------------------------------------------------------------------

    @abstractmethod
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
        """Calculate and return (bid_orders, ask_orders, changed) for this candle."""
        ...
