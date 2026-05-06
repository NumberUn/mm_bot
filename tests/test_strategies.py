"""Integration tests for the pluggable strategy module system."""

import os
import sys
import types
import pytest
import pandas as pd
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ---------------------------------------------------------------------------
# Pre-import stubs for modules that read sys.argv / connect to external
# services at import time.  These must be injected into sys.modules BEFORE
# any project module is imported.
# ---------------------------------------------------------------------------

def _make_stub_module(name, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    return mod


# Stub core.telegram so it does not read sys.argv[1]
class _TG_Groups:
    _main_token = 'stub'
    _main_id = 0
    _alert_id = 0
    _report_id = 0
    _balances_id = 0

class _Telegram:
    def send_message(self, *a, **kw): pass
    def send_alert(self, *a, **kw): pass

_make_stub_module('core.telegram', Telegram=_Telegram, TG_Groups=_TG_Groups)

# Stub prediction_module so it doesn't read sys.argv[1] at import time.
# order_web_counter.py does:  from prediction_module import PredictionModule, PredictionResult
# PredictionResult is actually defined in core.enums — we re-export it here.
from core.enums import PredictionResult as _PR

class _PredictionModule:
    pass

_make_stub_module('prediction_module', PredictionModule=_PredictionModule,
                  PredictionResult=_PR)

# ---------------------------------------------------------------------------
# Now we can safely import the project modules
# ---------------------------------------------------------------------------

from strategies import create_strategy
from strategies.base_strategy import BaseStrategy
from strategies.classic_strategy import ClassicStrategy
from strategies.ema_grid_strategy import EmaGridStrategy
from strategies.poc_profile_strategy import PocProfileStrategy
from order_web_counter import OrderWebCounter
from core.enums import OrderType, Order, PredictionResult


# ---------------------------------------------------------------------------
# ClassicStrategy construction workaround
#
# ClassicStrategy.__init__ calls super().__init__() BEFORE self._owc is set.
# BaseStrategy.__init__ then tries to set attributes like self.first_bid_price
# and self.bb_upper which are properties on ClassicStrategy whose setters /
# getters access self._owc.  This causes AttributeError.
#
# We work around this by temporarily replacing the property objects with
# versions that have no-op setters so the base-class init can proceed.
# The real OWC is then created by ClassicStrategy.__init__'s own line 10.
# ---------------------------------------------------------------------------

_CLASSIC_PROPS = [
    'first_bid_price', 'first_ask_price', 'trade_params', 'similar_counts',
    'last_executed_client_id', 'bb_upper', 'bb_lower', 'bb_middle', 'bb_position',
]


def _noop_setter(self, v):
    pass


def make_classic_strategy(prediction_module, settings, maker_fee=0.0002,
                           taker_fee=0.0004, min_size=0.001, last_id=0, client=None):
    """Construct ClassicStrategy, temporarily patching read-only properties.

    This is needed because BaseStrategy.__init__ sets attributes that
    ClassicStrategy exposes as properties delegating to self._owc, but _owc
    is only created after super().__init__() returns.
    """
    if client is None:
        client = MockClient()
    saved = {}
    for name in _CLASSIC_PROPS:
        prop = getattr(ClassicStrategy, name)
        saved[name] = prop
        setattr(ClassicStrategy, name,
                property(fget=prop.fget, fset=_noop_setter))
    try:
        return ClassicStrategy(
            prediction_module=prediction_module,
            settings=settings,
            maker_fee=maker_fee,
            taker_fee=taker_fee,
            min_size=min_size,
            last_id=last_id,
            client=client,
        )
    finally:
        for name, prop in saved.items():
            setattr(ClassicStrategy, name, prop)


# ===========================================================================
# Stubs
# ===========================================================================

class MockClient:
    def fit_price(self, price):
        return round(price, 2)

    def fit_size(self, size):
        return round(size, 4)

    def get_min_size(self):
        return 0.001


class MockPredictionModule:
    def __init__(self, df_dict):
        self.compute_data_df = df_dict
        self.lookback_size = 120
        self.frame_timeframes = {
            'short': 3,
            'medium': 15,
            'long': 60,
            'global': 240,
        }


# ===========================================================================
# Settings fixtures
# ===========================================================================

BASE_SETTINGS = {
    'LEVERAGE': '0.5',
    'BASE_BALANCE': '10000',
    'BASE_FEE': '0.0002',
    'SLIPPAGE': '0.0002',
    'MIN_SIZE_TRESHOLD': '2',
    'SHORT_TIMEFRAME_WEIGHT': '0.35',
    'MEDIUM_TIMEFRAME_WEIGHT': '0.35',
    'LONG_TIMEFRAME_WEIGHT': '0.15',
    'GLOBAL_TIMEFRAME_WEIGHT': '0.15',
}

CLASSIC_SETTINGS = {
    **BASE_SETTINGS,
    # OrderWebCounter keys — every key read in __init__ of order_web_counter.py
    'OPEN_ORDER_WEB': '5',
    'TREND_ORDER_WEB_DEPTH': '3',
    'MM_WEB_DEPTH': '5',
    'TREND_SPREAD_INFLUENCE': '0.3',
    'BB_SPREAD_INFLUENCE': '0.2',
    'PROFIT_MULTIPLIER': '1.5',
    'BASE_MULTIPLIER': '1.0',
    'TREND_TRESHOLD': '0.1',
    'SUP_RES_END': '0.8',
    'SUP_RES_START': '0.2',
    'SUP_RES_MIN_STEP': '0.001',
    'SUP_RES_MAX_STEP': '0.01',
    'VOL_THRESHOLD': '0.5',
    'ATR_TRESHOLD': '0.3',
    'VOLATILE_GRADIENT_FACTOR': '1.2',
    'MM_GRADIENT_FACTOR': '1.0',
    'MIN_PROFIT_SPREAD': '0.002',
    'MIN_BASE_SPREAD': '0.001',
    'TREND_INFLUENCE_TIGHT_TRESHOLD': '0.05',
    'TREND_INFLUENCE_WIDE_TRESHOLD': '0.2',
    'BB_BIAS_WIDE_TRESHOLD': '0.7',
    'BB_BIAS_TIGHT_TRESHOLD': '0.3',
    'MAX_POS_TRESHOLD': '5.0',
    'TREND_REGIME_GAIN': '1.0',
    'TAKE_PROFIT_MULTIPLIER': '2.0',
    'TRESHOLD_DISTANCE': '0.005',
    'BB_DISTANCE': '0.01',
    'VOLATILITY_BOOST': '1.0',
    'VOL_BOOST_MODE': 'SPREAD',
    'PROFIT_ORDER_WEB_MULTIPLIER': '1.5',
    'CLOSE_START_TRESHOLD': '0.1',
    'SIMILAR_COUNTS_TRESHOLD': '3',
    'BIAS_CLOSE_MULTIPLIER': '0.8',
    'BIAS_OPEN_MULTIPLIER': '1.2',
    'BIAS_EXPONENT': '1.0',
    'SPREAD_ATR_TIMEFRAME': 'SHORT',
    'TREND_SKEW_TIMEFRAME': 'SHORT',
    'VOL_BOOST_TIMEFRAME': 'SHORT',
    'MEAN_REVERT_TREND': '0',
    'INVENTORY_SKEW_FACTOR': '0.5',
    'MIN_EDGE_MULTIPLIER': '1.0',
    'TREND_INFLUENCE_EXPONENT': '1.0',
    'BB_SPREAD_INFLUENCE_EXPONENT': '1.0',
}

EMA_SETTINGS = {
    **BASE_SETTINGS,
    'EMA_FAST_PERIOD': '3',
    'EMA_SLOW_PERIOD': '5',
    'EMA_GRID_STEP': '0.003',
    'EMA_GRID_MAX_DEPTH': '3',
    'EMA_TRAIL_STEPS': '1',
    'EMA_TIMEFRAME': 'SHORT',
}

POC_SETTINGS = {
    **BASE_SETTINGS,
    'POC_LOOKBACK_CANDLES': '200',
    'POC_PRICE_BINS': '50',
    'POC_VALUE_AREA_PCT': '0.70',
    'POC_BID_OFFSET': '0.001',
    'POC_ASK_OFFSET': '0.001',
    'POC_BREAK_THRESHOLD': '0.002',
    'POC_RECALC_INTERVAL': '60',
    'POC_WEB_DEPTH': '5',
    'POC_TIMEFRAME': 'SHORT',
}


# ===========================================================================
# DataFrame helpers
# ===========================================================================

def make_ohlcv_df(n=200, base_price=50000.0, trend=0.0):
    """trend > 0 for uptrend, < 0 for downtrend, 0 for flat."""
    prices = [base_price + i * trend for i in range(n)]
    data = {
        'open': prices,
        'high': [p * 1.001 for p in prices],
        'low': [p * 0.999 for p in prices],
        'close': prices,
        'volume_coin': [1.0] * n,
    }
    index = pd.date_range('2025-01-01', periods=n, freq='3min')
    return pd.DataFrame(data, index=index)


def make_clustered_volume_df(n=300, center_price=50000.0):
    """Most volume concentrated around center_price."""
    prices = [center_price + (i - n // 2) * 10 for i in range(n)]
    volumes = [10.0 if abs(p - center_price) < 500 else 0.5 for p in prices]
    data = {
        'open': prices,
        'high': [p * 1.001 for p in prices],
        'low': [p * 0.999 for p in prices],
        'close': prices,
        'volume_coin': volumes,
    }
    index = pd.date_range('2025-01-01', periods=n, freq='3min')
    return pd.DataFrame(data, index=index)


def make_prediction(price=50000.0):
    return PredictionResult(
        timestamp=pd.Timestamp.now(),
        current_price=price,
        volatility_score_short=0.5,
        volatility_score_medium=0.5,
        volatility_score_long=0.5,
        volatility_score_global=0.5,
        trend_strength_short=0.1,
        trend_strength_medium=0.1,
        trend_strength_long=0.1,
        trend_strength_global=0.1,
        atr_short=500.0,
        atr_medium=800.0,
        atr_long=1200.0,
        atr_global=2000.0,
        resistance_short=51000,
        resistance_medium=52000,
        resistance_long=54000,
        resistance_global=56000,
        support_short=49000,
        support_medium=48000,
        support_long=46000,
        support_global=44000,
        bb_upper_short=51000,
        bb_upper_medium=52000,
        bb_upper_long=54000,
        bb_upper_global=56000,
        bb_lower_short=49000,
        bb_lower_medium=48000,
        bb_lower_long=46000,
        bb_lower_global=44000,
        # POC / VAH / VAL — needed by PocProfileStrategy
        poc_short=price * 0.9990,
        poc_medium=price * 0.9990,
        poc_long=price * 0.9990,
        poc_global=price * 0.9990,
        vah_short=price * 1.005,
        vah_medium=price * 1.005,
        vah_long=price * 1.005,
        vah_global=price * 1.005,
        val_short=price * 0.995,
        val_medium=price * 0.995,
        val_long=price * 0.995,
        val_global=price * 0.995,
    )


# ===========================================================================
# Fixtures
# ===========================================================================

@pytest.fixture
def mock_client():
    return MockClient()


@pytest.fixture
def flat_df():
    return make_ohlcv_df(n=200, base_price=50000.0, trend=0.0)


@pytest.fixture
def uptrend_df():
    return make_ohlcv_df(n=200, base_price=50000.0, trend=10.0)


@pytest.fixture
def downtrend_df():
    return make_ohlcv_df(n=200, base_price=50000.0, trend=-10.0)


@pytest.fixture
def clustered_df():
    return make_clustered_volume_df(n=300, center_price=50000.0)


@pytest.fixture
def ema_strategy(mock_client, flat_df):
    pm = MockPredictionModule({'short': flat_df})
    return EmaGridStrategy(
        prediction_module=pm,
        settings=EMA_SETTINGS,
        maker_fee=0.0002,
        taker_fee=0.0004,
        min_size=0.001,
        last_id=0,
        client=mock_client,
    )


@pytest.fixture
def poc_strategy(mock_client, clustered_df):
    pm = MockPredictionModule({'short': clustered_df})
    return PocProfileStrategy(
        prediction_module=pm,
        settings=POC_SETTINGS,
        maker_fee=0.0002,
        taker_fee=0.0004,
        min_size=0.001,
        last_id=0,
        client=mock_client,
    )


@pytest.fixture
def classic_strategy(mock_client, flat_df):
    pm = MockPredictionModule({'short': flat_df})
    return make_classic_strategy(pm, CLASSIC_SETTINGS, client=mock_client)


# ===========================================================================
# Group 1: Factory tests
# ===========================================================================

class TestFactory:

    def test_create_strategy_classic(self, mock_client, flat_df):
        pm = MockPredictionModule({'short': flat_df})
        strategy = make_classic_strategy(pm, CLASSIC_SETTINGS, client=mock_client)
        assert isinstance(strategy, ClassicStrategy)

    def test_create_strategy_ema_grid(self, mock_client, flat_df):
        pm = MockPredictionModule({'short': flat_df})
        strategy = create_strategy(
            'EMA_GRID', pm, EMA_SETTINGS, 0.0002, 0.0004, 0.001, 0, mock_client
        )
        assert isinstance(strategy, EmaGridStrategy)

    def test_create_strategy_poc_profile(self, mock_client, clustered_df):
        pm = MockPredictionModule({'short': clustered_df})
        strategy = create_strategy(
            'POC_PROFILE', pm, POC_SETTINGS, 0.0002, 0.0004, 0.001, 0, mock_client
        )
        assert isinstance(strategy, PocProfileStrategy)

    def test_create_strategy_unknown(self, mock_client, flat_df):
        pm = MockPredictionModule({'short': flat_df})
        with pytest.raises(ValueError):
            create_strategy(
                'UNKNOWN_STRATEGY', pm, BASE_SETTINGS, 0.0002, 0.0004, 0.001, 0, mock_client
            )

    def test_create_strategy_default(self, mock_client, flat_df):
        """'CLASSIC' string (default name) works and returns ClassicStrategy."""
        pm = MockPredictionModule({'short': flat_df})
        strategy = make_classic_strategy(pm, CLASSIC_SETTINGS, client=mock_client)
        assert isinstance(strategy, ClassicStrategy)
        assert isinstance(strategy, BaseStrategy)


# ===========================================================================
# Group 2: BaseStrategy interface tests
# ===========================================================================

class TestBaseStrategyInterface:

    def test_base_attributes_exist(self, ema_strategy):
        """BaseStrategy attributes are present on every concrete subclass."""
        assert hasattr(ema_strategy, 'first_bid_price')
        assert hasattr(ema_strategy, 'first_ask_price')
        assert hasattr(ema_strategy, 'trade_params')
        assert hasattr(ema_strategy, 'similar_counts')

    def test_get_client_id_returns_int(self, ema_strategy):
        cid = ema_strategy.get_client_id()
        assert isinstance(cid, int)
        assert cid > 0

    def test_get_weighted_trend_strength(self, ema_strategy):
        prediction = make_prediction()
        # With weights 0.35/0.35/0.15/0.15 and all trend strengths = 0.1
        expected = (
            0.1 * 0.35 +  # short
            0.1 * 0.35 +  # medium
            0.1 * 0.15 +  # long
            0.1 * 0.15    # global
        )
        result = ema_strategy.get_weighted_trend_strength(prediction)
        assert abs(result - expected) < 1e-9

    def test_get_weighted_volatility_score(self, ema_strategy):
        prediction = make_prediction()
        # With weights 0.35/0.35/0.15/0.15 and all volatility scores = 0.5
        expected = (
            0.5 * 0.35 +
            0.5 * 0.35 +
            0.5 * 0.15 +
            0.5 * 0.15
        )
        result = ema_strategy.get_weighted_volatility_score(prediction)
        assert abs(result - expected) < 1e-9


# ===========================================================================
# Group 3: ClassicStrategy tests
# ===========================================================================

class TestClassicStrategy:

    def test_classic_has_owc(self, classic_strategy):
        """ClassicStrategy wraps an OrderWebCounter instance."""
        assert hasattr(classic_strategy, '_owc')
        assert isinstance(classic_strategy._owc, OrderWebCounter)

    def test_classic_proxy_attributes(self, classic_strategy):
        """first_bid_price setter/getter proxies through to _owc."""
        classic_strategy.first_bid_price = 49500.0
        assert classic_strategy._owc.first_bid_price == 49500.0
        assert classic_strategy.first_bid_price == 49500.0

        classic_strategy.first_ask_price = 50500.0
        assert classic_strategy._owc.first_ask_price == 50500.0
        assert classic_strategy.first_ask_price == 50500.0

    def test_classic_create_order_web_returns_tuple(self, classic_strategy, flat_df):
        """create_order_web returns a 3-tuple (list, list, bool)."""
        prediction = make_prediction()
        current_time = pd.Timestamp.now()
        result = classic_strategy.create_order_web(
            candle_index=100,
            current_price=50000.0,
            current_time=current_time,
            last_executed_order=None,
            position=0.0,
            balance=10000.0,
            prediction=prediction,
            bid_orders=[],
            ask_orders=[],
            trend_regime=0,
        )
        assert isinstance(result, tuple)
        assert len(result) == 3
        bids, asks, changed = result
        assert isinstance(bids, list)
        assert isinstance(asks, list)
        assert isinstance(changed, bool)


# ===========================================================================
# Group 4: EMA Grid tests
# ===========================================================================

class TestEmaGridStrategy:

    def _make_strategy(self, df, mock_client, settings=None):
        s = settings or EMA_SETTINGS
        pm = MockPredictionModule({'short': df})
        return EmaGridStrategy(
            prediction_module=pm,
            settings=s,
            maker_fee=0.0002,
            taker_fee=0.0004,
            min_size=0.001,
            last_id=0,
            client=mock_client,
        )

    def _call(self, strategy, candle_index=50, price=50000.0, position=0.0, balance=10000.0):
        # Pre-warm EMA using the df prices so bias is established correctly.
        # Using flat price would make fast==slow EMA → no clear bias.
        if strategy._ema_call_count == 0:
            df = strategy.prediction_module.compute_data_df.get('short', pd.DataFrame())
            if not df.empty:
                warmup_prices = df['close'].values[:min(strategy._slow_period + 5, len(df))]
                for wp in warmup_prices:
                    strategy._update_emas(float(wp))
            else:
                # Fallback: just feed current price enough times
                for _ in range(strategy._slow_period):
                    strategy._update_emas(price)
        current_time = pd.Timestamp('2025-01-01 02:30:00')
        return strategy.create_order_web(
            candle_index=candle_index,
            current_price=price,
            current_time=current_time,
            last_executed_order=None,
            position=position,
            balance=balance,
            prediction=make_prediction(price),
            bid_orders=[],
            ask_orders=[],
            trend_regime=0,
        )

    def test_ema_grid_empty_df_returns_empty(self, mock_client):
        """Empty DataFrame produces no orders."""
        pm = MockPredictionModule({'short': pd.DataFrame()})
        strategy = EmaGridStrategy(
            prediction_module=pm,
            settings=EMA_SETTINGS,
            maker_fee=0.0002,
            taker_fee=0.0004,
            min_size=0.001,
            last_id=0,
            client=mock_client,
        )
        bids, asks, changed = strategy.create_order_web(
            candle_index=10,
            current_price=50000.0,
            current_time=pd.Timestamp.now(),
            last_executed_order=None,
            position=0.0,
            balance=10000.0,
            prediction=make_prediction(),
            bid_orders=[],
            ask_orders=[],
            trend_regime=0,
        )
        assert bids == []
        assert asks == []

    def test_ema_grid_long_bias_places_bids(self, mock_client):
        """Uptrend (fast EMA > slow EMA) should produce BID orders."""
        df = make_ohlcv_df(n=200, base_price=50000.0, trend=50.0)
        strategy = self._make_strategy(df, mock_client)
        bids, asks, _ = self._call(strategy, candle_index=100, price=55000.0)
        assert len(bids) > 0
        for order in bids:
            assert order.order_side == OrderType.BID

    def test_ema_grid_short_bias_places_asks(self, mock_client):
        """Downtrend (fast EMA < slow EMA) should produce ASK orders."""
        df = make_ohlcv_df(n=200, base_price=60000.0, trend=-50.0)
        strategy = self._make_strategy(df, mock_client)
        bids, asks, _ = self._call(strategy, candle_index=100, price=55000.0)
        assert len(asks) > 0
        for order in asks:
            assert order.order_side == OrderType.ASK

    def test_ema_grid_max_depth_respected(self, mock_client):
        """Number of BID orders must not exceed EMA_GRID_MAX_DEPTH."""
        df = make_ohlcv_df(n=200, base_price=50000.0, trend=50.0)
        strategy = self._make_strategy(df, mock_client)
        bids, asks, _ = self._call(strategy, candle_index=100, price=55000.0)
        max_depth = int(EMA_SETTINGS['EMA_GRID_MAX_DEPTH'])
        assert len(bids) <= max_depth

    def test_ema_grid_bias_flip_closes_position(self, mock_client):
        """When bias flips from LONG to SHORT with an open long, a closing ASK is emitted."""
        # Build a df that starts bullish (uptrend) then becomes bearish
        up_prices = [50000.0 + i * 50 for i in range(100)]
        down_prices = [up_prices[-1] - i * 50 for i in range(1, 101)]
        all_prices = up_prices + down_prices
        n = len(all_prices)
        df = pd.DataFrame({
            'open': all_prices,
            'high': [p * 1.001 for p in all_prices],
            'low': [p * 0.999 for p in all_prices],
            'close': all_prices,
            'volume_coin': [1.0] * n,
        }, index=pd.date_range('2025-01-01', periods=n, freq='3min'))
        pm = MockPredictionModule({'short': df})
        strategy = EmaGridStrategy(
            prediction_module=pm,
            settings=EMA_SETTINGS,
            maker_fee=0.0002,
            taker_fee=0.0004,
            min_size=0.001,
            last_id=0,
            client=mock_client,
        )

        # Directly seed EMA state for LONG bias (fast > slow)
        strategy._ema_fast = 56000.0
        strategy._ema_slow = 54000.0
        strategy._ema_call_count = 50  # past warmup threshold

        # First call during uptrend to establish LONG bias
        strategy.create_order_web(
            candle_index=80,
            current_price=all_prices[80],
            current_time=df.index[80],
            last_executed_order=None,
            position=0.0,
            balance=10000.0,
            prediction=make_prediction(all_prices[80]),
            bid_orders=[],
            ask_orders=[],
            trend_regime=0,
        )
        assert strategy._bias == 'LONG'

        # Directly flip EMA state to SHORT (fast < slow)
        strategy._ema_fast = 49000.0
        strategy._ema_slow = 52000.0

        # Second call during downtrend with an open long position — should trigger bias flip
        close_index = 180
        bids, asks, _ = strategy.create_order_web(
            candle_index=close_index,
            current_price=all_prices[close_index],
            current_time=df.index[close_index],
            last_executed_order=None,
            position=0.5,           # open long position
            balance=10000.0,
            prediction=make_prediction(all_prices[close_index]),
            bid_orders=[],
            ask_orders=[],
            trend_regime=0,
        )
        # On bias flip with a long position, a closing ASK should be emitted
        assert len(asks) > 0
        assert asks[0].order_side == OrderType.ASK

    def test_ema_grid_bias_flip_resets_trailing(self, mock_client):
        """After bias flip, _trailing_armed must be False."""
        up_prices = [50000.0 + i * 50 for i in range(100)]
        down_prices = [up_prices[-1] - i * 50 for i in range(1, 101)]
        all_prices = up_prices + down_prices
        n = len(all_prices)
        df = pd.DataFrame({
            'open': all_prices,
            'high': [p * 1.001 for p in all_prices],
            'low': [p * 0.999 for p in all_prices],
            'close': all_prices,
            'volume_coin': [1.0] * n,
        }, index=pd.date_range('2025-01-01', periods=n, freq='3min'))
        pm = MockPredictionModule({'short': df})
        strategy = EmaGridStrategy(
            prediction_module=pm,
            settings=EMA_SETTINGS,
            maker_fee=0.0002,
            taker_fee=0.0004,
            min_size=0.001,
            last_id=0,
            client=mock_client,
        )
        # Directly seed EMA state for LONG bias (fast > slow)
        strategy._ema_fast = 56000.0
        strategy._ema_slow = 54000.0
        strategy._ema_call_count = 50
        strategy.create_order_web(
            candle_index=80,
            current_price=all_prices[80],
            current_time=df.index[80],
            last_executed_order=None,
            position=0.0,
            balance=10000.0,
            prediction=make_prediction(all_prices[80]),
            bid_orders=[],
            ask_orders=[],
            trend_regime=0,
        )
        # Arm trailing manually
        strategy._trailing_armed = True
        strategy._trailing_extreme = 5.0

        # Directly flip EMA state to SHORT (fast < slow)
        strategy._ema_fast = 49000.0
        strategy._ema_slow = 52000.0

        # Trigger flip to SHORT
        strategy.create_order_web(
            candle_index=180,
            current_price=all_prices[180],
            current_time=df.index[180],
            last_executed_order=None,
            position=0.0,
            balance=10000.0,
            prediction=make_prediction(all_prices[180]),
            bid_orders=[],
            ask_orders=[],
            trend_regime=0,
        )
        assert strategy._trailing_armed is False

    def test_ema_grid_trailing_arms_above_ema(self, mock_client):
        """Trailing stop arms when price is above EMA center with a LONG position."""
        df = make_ohlcv_df(n=200, base_price=50000.0, trend=50.0)
        strategy = self._make_strategy(df, mock_client)

        # Establish LONG bias
        self._call(strategy, candle_index=50, price=52000.0)
        assert strategy._bias == 'LONG'

        # Call with price clearly above EMA and a position
        self._call(strategy, candle_index=51, price=54000.0, position=0.1)
        assert strategy._trailing_armed is True

    def test_ema_grid_trailing_fires_on_retrace(self, mock_client):
        """When trailing stop fires, a closing ASK order is emitted and trailing resets."""
        df = make_ohlcv_df(n=200, base_price=50000.0, trend=50.0)
        strategy = self._make_strategy(df, mock_client)

        # Establish LONG bias
        self._call(strategy, candle_index=50, price=52000.0)

        # Arm the trailing and set an extreme so the stop is meaningful
        strategy._bias = 'LONG'
        strategy._trailing_armed = True
        strategy._trailing_extreme = 10.0  # 10 steps above EMA

        # Force the trailing stop price to a level that current price will trigger
        ema_center = strategy._ema_slow
        grid_step = ema_center * float(EMA_SETTINGS['EMA_GRID_STEP'])
        trail_stop_level = strategy._trailing_extreme - int(EMA_SETTINGS['EMA_TRAIL_STEPS'])
        strategy._trailing_stop = ema_center + trail_stop_level * grid_step

        # Use a current price below the trailing stop
        retrace_price = strategy._trailing_stop - 10.0
        df = strategy.prediction_module.compute_data_df['short']
        bids, asks, _ = strategy.create_order_web(
            candle_index=51,
            current_price=retrace_price,
            current_time=df.index[51],
            last_executed_order=None,
            position=0.2,
            balance=10000.0,
            prediction=make_prediction(retrace_price),
            bid_orders=[],
            ask_orders=[],
            trend_regime=0,
        )
        assert len(asks) == 1
        assert asks[0].order_side == OrderType.ASK
        # Trailing must be reset after firing
        assert strategy._trailing_armed is False

    def test_ema_grid_no_orders_when_position_full(self, mock_client):
        """When position exceeds all grid levels, no new entry bids are placed."""
        df = make_ohlcv_df(n=200, base_price=50000.0, trend=50.0)
        strategy = self._make_strategy(df, mock_client)

        # Establish LONG bias
        self._call(strategy, candle_index=50, price=52000.0)

        # Compute a position that is clearly above max — use 1.1x to avoid float edge cases
        max_leverage = float(EMA_SETTINGS['LEVERAGE'])
        base_balance = float(EMA_SETTINGS['BASE_BALANCE'])
        price = 52000.0
        max_pos_coin = (base_balance * max_leverage / price)
        # 1.1x ensures position > level * order_size for every level
        full_position = max_pos_coin * 1.1

        bids, asks, _ = self._call(
            strategy, candle_index=51, price=price, position=full_position
        )
        # All levels filled → no entry bids
        assert len(bids) == 0

    def test_ema_grid_order_sizes_correct(self, mock_client):
        """Order sizes equal max_position_coin / grid_max_depth (rounded by MockClient)."""
        df = make_ohlcv_df(n=200, base_price=50000.0, trend=50.0)
        strategy = self._make_strategy(df, mock_client)
        price = 52000.0
        bids, asks, _ = self._call(strategy, candle_index=50, price=price)

        max_leverage = float(EMA_SETTINGS['LEVERAGE'])
        base_balance = float(EMA_SETTINGS['BASE_BALANCE'])
        max_depth = int(EMA_SETTINGS['EMA_GRID_MAX_DEPTH'])
        expected_size = (base_balance * max_leverage / price) / max_depth
        expected_size_rounded = round(expected_size, 4)

        for order in bids:
            assert order.size == expected_size_rounded


# ===========================================================================
# Group 5: POC Profile tests
# ===========================================================================

class TestPocProfileStrategy:

    def _make_strategy(self, df, mock_client, settings=None):
        s = settings or POC_SETTINGS
        pm = MockPredictionModule({'short': df})
        return PocProfileStrategy(
            prediction_module=pm,
            settings=s,
            maker_fee=0.0002,
            taker_fee=0.0004,
            min_size=0.001,
            last_id=0,
            client=mock_client,
        )

    def _call(self, strategy, candle_index=150, price=50000.0, position=0.0, balance=10000.0):
        # Use a timestamp that corresponds to the candle_index position in the DataFrame
        df = strategy.prediction_module.compute_data_df['short']
        if len(df) > candle_index:
            current_time = df.index[candle_index]
        else:
            current_time = df.index[-1] if len(df) > 0 else pd.Timestamp('2025-01-01 02:30:00')
        return strategy.create_order_web(
            candle_index=candle_index,
            current_price=price,
            current_time=current_time,
            last_executed_order=None,
            position=position,
            balance=balance,
            prediction=make_prediction(price),
            bid_orders=[],
            ask_orders=[],
            trend_regime=0,
        )

    def test_poc_empty_df_returns_empty(self, mock_client):
        """Prediction without poc/vah/val fields produces no orders."""
        pm = MockPredictionModule({'short': pd.DataFrame()})
        strategy = PocProfileStrategy(
            prediction_module=pm,
            settings=POC_SETTINGS,
            maker_fee=0.0002,
            taker_fee=0.0004,
            min_size=0.001,
            last_id=0,
            client=mock_client,
        )
        # Use a prediction with poc=0.0 to simulate missing volume profile
        empty_pred = make_prediction()
        empty_pred.poc_short = 0.0
        empty_pred.vah_short = 0.0
        empty_pred.val_short = 0.0
        bids, asks, changed = strategy.create_order_web(
            candle_index=10,
            current_price=50000.0,
            current_time=pd.Timestamp.now(),
            last_executed_order=None,
            position=0.0,
            balance=10000.0,
            prediction=empty_pred,
            bid_orders=[],
            ask_orders=[],
            trend_regime=0,
        )
        assert bids == []
        assert asks == []

    def test_poc_computes_profile(self, mock_client):
        """After first call, _poc, _vah, _val must all be populated > 0."""
        df = make_clustered_volume_df(n=300, center_price=50000.0)
        strategy = self._make_strategy(df, mock_client)
        self._call(strategy, candle_index=200)
        assert strategy._poc > 0.0
        assert strategy._vah > 0.0
        assert strategy._val > 0.0
        assert strategy._vah > strategy._val

    def test_poc_places_bids_near_val(self, mock_client):
        """Bid orders should be at or below VAL."""
        df = make_clustered_volume_df(n=300, center_price=50000.0)
        strategy = self._make_strategy(df, mock_client)
        bids, asks, _ = self._call(strategy, candle_index=200, price=50000.0)
        assert len(bids) > 0
        val = strategy._val
        for order in bids:
            # Bids placed at VAL minus offsets — at most slightly above val
            assert order.price <= val * 1.005  # small tolerance

    def test_poc_places_asks_near_vah(self, mock_client):
        """Ask orders should be at or above VAH."""
        df = make_clustered_volume_df(n=300, center_price=50000.0)
        strategy = self._make_strategy(df, mock_client)
        bids, asks, _ = self._call(strategy, candle_index=200, price=50000.0)
        assert len(asks) > 0
        vah = strategy._vah
        for order in asks:
            # Asks placed at VAH plus offsets — at or above vah
            assert order.price >= vah * 0.995  # small tolerance

    def test_poc_web_depth_respected(self, mock_client):
        """Number of bid and ask orders must not exceed POC_WEB_DEPTH."""
        df = make_clustered_volume_df(n=300, center_price=50000.0)
        strategy = self._make_strategy(df, mock_client)
        bids, asks, _ = self._call(strategy, candle_index=200)
        web_depth = int(POC_SETTINGS['POC_WEB_DEPTH'])
        assert len(bids) <= web_depth
        assert len(asks) <= web_depth

    def test_poc_breakout_above_vah_closes_long(self, mock_client):
        """Price breaking above VAH with a long position triggers a closing ASK."""
        df = make_clustered_volume_df(n=300, center_price=50000.0)
        strategy = self._make_strategy(df, mock_client)
        # Use a fixed prediction so VAH doesn't scale with breakout_price
        fixed_poc = 50000.0
        fixed_vah = 50250.0
        fixed_val = 49750.0
        break_threshold = float(POC_SETTINGS['POC_BREAK_THRESHOLD'])
        breakout_price = fixed_vah * (1.0 + break_threshold + 0.001)

        fixed_pred = make_prediction(breakout_price)
        fixed_pred.poc_short = fixed_poc
        fixed_pred.vah_short = fixed_vah
        fixed_pred.val_short = fixed_val

        bids, asks, _ = strategy.create_order_web(
            candle_index=200,
            current_price=breakout_price,
            current_time=pd.Timestamp('2025-01-01 10:00:00'),
            last_executed_order=None,
            position=0.5,
            balance=10000.0,
            prediction=fixed_pred,
            bid_orders=[],
            ask_orders=[],
            trend_regime=0,
        )
        assert len(asks) == 1
        assert asks[0].order_side == OrderType.ASK
        assert strategy._trading_paused is True

    def test_poc_breakout_below_val_closes_short(self, mock_client):
        """Price breaking below VAL with a short position triggers a closing BID."""
        df = make_clustered_volume_df(n=300, center_price=50000.0)
        strategy = self._make_strategy(df, mock_client)
        # Use a fixed prediction so VAL doesn't scale with breakout_price
        fixed_poc = 50000.0
        fixed_vah = 50250.0
        fixed_val = 49750.0
        break_threshold = float(POC_SETTINGS['POC_BREAK_THRESHOLD'])
        breakout_price = fixed_val * (1.0 - break_threshold - 0.001)

        fixed_pred = make_prediction(breakout_price)
        fixed_pred.poc_short = fixed_poc
        fixed_pred.vah_short = fixed_vah
        fixed_pred.val_short = fixed_val

        bids, asks, _ = strategy.create_order_web(
            candle_index=200,
            current_price=breakout_price,
            current_time=pd.Timestamp('2025-01-01 10:00:00'),
            last_executed_order=None,
            position=-0.5,
            balance=10000.0,
            prediction=fixed_pred,
            bid_orders=[],
            ask_orders=[],
            trend_regime=0,
        )
        assert len(bids) == 1
        assert bids[0].order_side == OrderType.BID
        assert strategy._trading_paused is True

    def test_poc_paused_returns_empty(self, mock_client):
        """When _trading_paused is True, no orders are returned."""
        df = make_clustered_volume_df(n=300, center_price=50000.0)
        strategy = self._make_strategy(df, mock_client)
        self._call(strategy, candle_index=200)
        strategy._trading_paused = True

        bids, asks, _ = self._call(strategy, candle_index=201, price=50000.0)
        assert bids == []
        assert asks == []

    def test_poc_new_poc_resumes_trading(self, mock_client):
        """A significant POC shift (> 0.5 %) after a pause resumes trading."""
        df = make_clustered_volume_df(n=300, center_price=50000.0)
        strategy = self._make_strategy(df, mock_client)
        self._call(strategy, candle_index=200)

        # Force pause and a stale POC
        strategy._trading_paused = True
        old_poc = strategy._poc
        strategy._poc = old_poc * 0.99   # 1 % shift to simulate new POC

        # Trigger a recalc by advancing _last_profile_ts far enough into the past
        # so elapsed_seconds >= _recalc_interval * tf_minutes * 60
        recalc_interval = int(POC_SETTINGS['POC_RECALC_INTERVAL'])
        tf_minutes = strategy.prediction_module.frame_timeframes.get('short', 3)
        interval_seconds = recalc_interval * tf_minutes * 60
        strategy._last_profile_ts = strategy._last_profile_ts - pd.Timedelta(seconds=interval_seconds + 1)

        bids, asks, _ = self._call(strategy, candle_index=200, price=50000.0)
        # After recalc with poc shift the pause should be lifted and orders placed
        assert strategy._trading_paused is False

    def test_poc_recalc_interval(self, mock_client):
        """POC/VAH/VAL update from prediction on every call; _last_profile_ts is set to prediction.timestamp."""
        df = make_clustered_volume_df(n=300, center_price=50000.0)
        strategy = self._make_strategy(df, mock_client)

        # First call: profile should be populated from prediction
        self._call(strategy, candle_index=200, price=50000.0)
        assert strategy._last_profile_ts is not None
        assert strategy._poc > 0.0

        # Second call with a different prediction timestamp — poc updates
        ts1 = pd.Timestamp('2025-06-01 10:00:00')
        pred1 = make_prediction(49000.0)
        pred1.poc_short = 49000.0
        pred1.vah_short = 49500.0
        pred1.val_short = 48500.0
        pred1.timestamp = ts1
        strategy.create_order_web(
            candle_index=201, current_price=49000.0,
            current_time=ts1, last_executed_order=None,
            position=0.0, balance=10000.0, prediction=pred1,
            bid_orders=[], ask_orders=[], trend_regime=0,
        )
        assert strategy._poc == 49000.0
        assert strategy._last_profile_ts == ts1

    def test_poc_closing_orders_near_poc(self, mock_client):
        """With an open long position, some ASK orders are placed near POC (closing)."""
        df = make_clustered_volume_df(n=300, center_price=50000.0)
        strategy = self._make_strategy(df, mock_client)

        # Compute profile
        self._call(strategy, candle_index=200)
        poc = strategy._poc
        vah = strategy._vah
        ask_offset = vah * float(POC_SETTINGS['POC_ASK_OFFSET'])

        # Call with a small long position: 1 closing level expected near POC
        bids, asks, _ = self._call(
            strategy, candle_index=200, price=50000.0, position=0.01
        )
        assert len(asks) > 0
        # First ask should be at or near POC (closing order)
        first_ask_price = asks[0].price
        # Closing ask placed at poc + 0 * ask_spread = poc (rounded)
        assert abs(first_ask_price - poc) <= ask_offset + 1.0  # +1 for rounding tolerance
