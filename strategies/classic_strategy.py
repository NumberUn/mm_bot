from strategies.base_strategy import BaseStrategy
from order_web_counter import OrderWebCounter
from core.enums import Order, OrderType, PredictionResult


class ClassicStrategy(BaseStrategy):

    def __init__(self, prediction_module, settings, maker_fee, taker_fee, min_size, last_id, client):
        # Create OWC BEFORE super().__init__ because base class sets attributes
        # that are proxied to _owc via properties (bb_upper, first_bid_price, etc.)
        self._owc = OrderWebCounter(
            prediction_module=prediction_module,
            settings=settings,
            maker_fee=maker_fee,
            taker_fee=taker_fee,
            min_size=min_size,
            last_id=last_id,
            client=client
        )
        super().__init__(prediction_module, settings, maker_fee, taker_fee, min_size, last_id, client)

    # ------------------------------------------------------------------
    # Proxy attributes that main.py / simulator reads directly
    # ------------------------------------------------------------------

    @property
    def first_bid_price(self):
        return self._owc.first_bid_price

    @first_bid_price.setter
    def first_bid_price(self, v):
        self._owc.first_bid_price = v

    @property
    def first_ask_price(self):
        return self._owc.first_ask_price

    @first_ask_price.setter
    def first_ask_price(self, v):
        self._owc.first_ask_price = v

    @property
    def trade_params(self):
        return self._owc.trade_params

    @trade_params.setter
    def trade_params(self, v):
        self._owc.trade_params = v

    @property
    def similar_counts(self):
        return self._owc.similar_counts

    @similar_counts.setter
    def similar_counts(self, v):
        self._owc.similar_counts = v

    @property
    def last_executed_client_id(self):
        return self._owc.last_executed_client_id

    @last_executed_client_id.setter
    def last_executed_client_id(self, v):
        self._owc.last_executed_client_id = v

    @property
    def bb_upper(self):
        return self._owc.bb_upper

    @bb_upper.setter
    def bb_upper(self, v):
        self._owc.bb_upper = v

    @property
    def bb_lower(self):
        return self._owc.bb_lower

    @bb_lower.setter
    def bb_lower(self, v):
        self._owc.bb_lower = v

    @property
    def bb_middle(self):
        return self._owc.bb_middle

    @bb_middle.setter
    def bb_middle(self, v):
        self._owc.bb_middle = v

    @property
    def bb_position(self):
        return self._owc.bb_position

    @bb_position.setter
    def bb_position(self, v):
        self._owc.bb_position = v

    # ------------------------------------------------------------------
    # Delegated method calls
    # ------------------------------------------------------------------

    def create_order_web(self, candle_index, current_price, current_time, last_executed_order,
                         position, balance, prediction, bid_orders, ask_orders, trend_regime):
        return self._owc.create_order_web(
            candle_index, current_price, current_time, last_executed_order,
            position, balance, prediction, bid_orders, ask_orders, trend_regime
        )

    def update_market_indicators(self, candle_index=None, current_price=None, prediction=None):
        return self._owc.update_market_indicators(candle_index, current_price, prediction)

    def expand_web_side(self, side, order_size, order_price, current_time, position, bid_orders, ask_orders):
        return self._owc.expand_web_side(side, order_size, order_price, current_time, position, bid_orders, ask_orders)

    def get_takeprofit(self, prediction, current_price):
        return self._owc.get_takeprofit(prediction, current_price)
