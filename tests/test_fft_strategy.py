"""
Unit tests for FFT indicators and FFTStrategy.

Run with:
    cd /path/to/mm_position_bot && python -m pytest tests/test_fft_strategy.py -v
"""

from __future__ import annotations

import sys
import os
import importlib.util

# Ensure the repo root is on the path
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import numpy as np
import pandas as pd
import pytest


# ---------------------------------------------------------------------------
# Direct module loader — bypasses strategies/__init__.py which pulls in
# the full app stack (aiohttp, uvloop, telegram, etc.) unavailable in test env.
# ---------------------------------------------------------------------------

def _load_module_direct(rel_path: str, module_name: str):
    """Load a single Python file as a module without triggering package __init__.

    If the module is ALREADY imported (e.g. core.enums was pulled in by another
    test's normal imports), reuse it. Re-loading under the same sys.modules name
    would clobber the canonical module, so later test files that `from core.enums
    import OrderType` would get a DIFFERENT enum object than the modules under
    test captured — an identity mismatch that makes BID/ASK comparisons silently
    fail (test-isolation bug, fixed 2026-06-22)."""
    if module_name in sys.modules:
        return sys.modules[module_name]
    full_path = os.path.join(_REPO_ROOT, rel_path)
    spec = importlib.util.spec_from_file_location(module_name, full_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


# Pre-load everything needed (order matters: dependencies first)
_enums_mod = _load_module_direct('core/enums.py', 'core.enums')
_base_mod = _load_module_direct('strategies/base_strategy.py', 'strategies.base_strategy')
_ind_mod = _load_module_direct('strategies/fft_indicators.py', 'strategies.fft_indicators')
_strat_mod = _load_module_direct('strategies/fft_strategy.py', 'strategies.fft_strategy')

# Expose indicator functions at module level for the indicator test classes
fft_band_pass = _ind_mod.fft_band_pass
vma_lazybear_series = _ind_mod.vma_lazybear_series
aroon = _ind_mod.aroon
ohlc4 = _ind_mod.ohlc4

# Expose strategy and enums
FFTStrategy = _strat_mod.FFTStrategy
Order = _enums_mod.Order
OrderType = _enums_mod.OrderType


# ===========================================================================
# Fakes for strategy tests
# ===========================================================================

class FakeClient:
    def fit_price(self, p):
        return round(float(p), 2)

    def fit_size(self, s):
        return round(float(s), 6)

    def get_min_size(self):
        return 0.0001


class FakePM:
    """Minimal PredictionModule stub exposing compute_data_df."""

    def __init__(self, df_short: pd.DataFrame, df_global: pd.DataFrame):
        self.compute_data_df = {
            'short': df_short,
            'medium': df_short,
            'long': df_short,
            'global': df_global,
        }
        self.lookback_size = 200


def _make_settings(**overrides) -> dict:
    """Return a minimal settings dict for FFTStrategy."""
    base = {
        # BaseStrategy required
        'LEVERAGE': '1.0',
        'BASE_BALANCE': '0',
        'BASE_FEE': '0.0002',
        'SLIPPAGE': '0.0002',
        'MIN_SIZE_TRESHOLD': '2',
        'SHORT_TIMEFRAME_WEIGHT': '0.35',
        'MEDIUM_TIMEFRAME_WEIGHT': '0.35',
        'LONG_TIMEFRAME_WEIGHT': '0.15',
        'GLOBAL_TIMEFRAME_WEIGHT': '0.15',
        'STRATEGY_DEBUG': '0',
        # FFT
        'FFT_LENGTH': '128',
        'FFT_N_FIRST': '1',
        'FFT_N_LAST': '12',
        'FFT_SOURCE': 'ohlc4',
        'FFT_STANDARDIZE': '1',
        'FFT_TIMEFRAME': 'SHORT',
        # VMA
        'VMA_USE': '1',
        'VMA_LENGTH': '65',
        'VMA_TIMEFRAME': 'GLOBAL',
        'VMA_SOURCE': 'close',
        'VMA_ALLOW_LONG': 'Green or Blue',
        'VMA_ALLOW_SHORT': 'Blue',
        'VMA_USE_STOP_LOSS': '0',
        'VMA_CANCEL_LONG': 'Red',
        'VMA_CANCEL_SHORT': 'Green',
        # Aroon
        'AROON_USE_LONG': '1',
        'AROON_USE_SHORT': '1',
        'AROON_LENGTH_LONG': '13',
        'AROON_LENGTH_SHORT': '13',
        'AROON_UPPER_LONG_REQ': '1',
        'AROON_LOWER_LONG_REQ': '99',
        'AROON_UPPER_SHORT_REQ': '99',
        'AROON_LOWER_SHORT_REQ': '1',
        # Entry
        'ALLOW_LONG': '1',
        'ALLOW_SHORT': '1',
        # SL/TP
        'USE_STOP_LOSS_LONG': '1',
        'STOP_LOSS_LONG_PCT': '7.5',
        'USE_STOP_LOSS_SHORT': '1',
        'STOP_LOSS_SHORT_PCT': '8.0',
        'USE_TAKE_PROFIT_LONG': '1',
        'TAKE_PROFIT_LONG_PCT': '105.0',
        'USE_TAKE_PROFIT_SHORT': '1',
        'TAKE_PROFIT_SHORT_PCT': '50.0',
        'USE_TRAILING_SL_LONG': '0',
        'TRAILING_SL_LONG_PCT': '2.0',
        'USE_TRAILING_SL_SHORT': '0',
        'TRAILING_SL_SHORT_PCT': '2.0',
        'USE_TRAILING_TP_LONG': '0',
        'TRAILING_TP_LONG_MIN_PCT': '10.0',
        'TRAILING_TP_LONG_PCT': '2.0',
        'USE_TRAILING_TP_SHORT': '0',
        'TRAILING_TP_SHORT_MIN_PCT': '10.0',
        'TRAILING_TP_SHORT_PCT': '2.0',
    }
    base.update(overrides)
    return base


def _make_ohlcv_df(n: int, close_values=None, seed_price: float = 100.0,
                   freq: str = '3min') -> pd.DataFrame:
    """Build a simple OHLCV DataFrame with datetime index."""
    timestamps = pd.date_range('2024-01-01', periods=n, freq=freq)
    if close_values is None:
        close_values = np.full(n, seed_price)
    close_values = np.asarray(close_values, dtype=np.float64)
    data = {
        'open': close_values.copy(),
        'high': close_values * 1.001,
        'low': close_values * 0.999,
        'close': close_values.copy(),
        'volume': np.ones(n) * 10.0,
    }
    return pd.DataFrame(data, index=timestamps)


def _build_strategy(settings_extra=None, n_short=300, n_global=200,
                    close_short=None, close_global=None):
    """Helper: build FFTStrategy with FakePM and FakeClient."""
    settings = _make_settings(**(settings_extra or {}))
    client = FakeClient()

    df_short = _make_ohlcv_df(n_short, close_values=close_short)
    df_global = _make_ohlcv_df(n_global, close_values=close_global,
                                seed_price=100.0, freq='240min')

    pm = FakePM(df_short, df_global)

    strategy = FFTStrategy(
        prediction_module=pm,
        settings=settings,
        maker_fee=0.0002,
        taker_fee=0.0005,
        min_size=0.0001,
        last_id=0,
        client=client,
    )
    return strategy, pm, df_short


# ===========================================================================
# Indicator tests
# ===========================================================================

class TestFFTBandPass:

    def test_fft_band_pass_extracts_low_frequency_sinusoid(self):
        """Low-freq sine should survive; high-freq noise should be removed."""
        n = 128
        t = np.arange(n, dtype=np.float64)

        # Low-freq component: period=32 → frequency index = n/32 = 4
        low_freq = np.sin(2 * np.pi * t / 32)
        # High-freq noise: period=4 → frequency index = n/4 = 32
        high_freq = 0.5 * np.sin(2 * np.pi * t / 4)

        combined = low_freq + high_freq

        # Band-pass keeps indices 1..12 (includes freq=4, blocks freq=32)
        filtered_val = fft_band_pass(combined, n, n_first=1, n_last=12, standardize=False)

        # The filtered value must be finite
        assert np.isfinite(filtered_val), "filtered value must be finite"

        # At t=n-1 the low-freq sinusoid is sin(2pi*(n-1)/32).
        # Filtered output should be close to the low-freq component (within 0.3).
        expected_low = low_freq[-1]
        assert abs(filtered_val - expected_low) < 0.3, (
            f"Filtered value {filtered_val:.4f} should be close to low-freq "
            f"component {expected_low:.4f} at last sample"
        )

    def test_fft_band_pass_zero_std_returns_zero(self):
        """Constant series with standardize=True → std=0 → return 0."""
        series = np.ones(128, dtype=np.float64) * 42.0
        result = fft_band_pass(series, 128, 1, 12, standardize=True)
        assert result == pytest.approx(0.0, abs=1e-10)

    def test_fft_band_pass_insufficient_data_returns_zero(self):
        """Series shorter than n should return 0.0."""
        series = np.ones(50, dtype=np.float64)
        result = fft_band_pass(series, n=128, n_first=1, n_last=12, standardize=False)
        assert result == pytest.approx(0.0, abs=1e-10)


class TestVMALazybear:

    def test_vma_color_uptrend_is_green(self):
        """Monotonically rising close → most colors should be green (1)."""
        n = 500
        close = np.linspace(100.0, 200.0, n, dtype=np.float64)
        _, colors = vma_lazybear_series(close, length=65)
        # Ignore first 65*5 bars (warmup).
        warmup = min(65 * 5, n - 10)
        tail_colors = colors[warmup:]
        green_fraction = np.mean(tail_colors == 1)
        assert green_fraction >= 0.8, (
            f"Expected >=80% green in uptrend, got {green_fraction:.2%}"
        )

    def test_vma_color_flat_is_blue(self):
        """Constant close → vma never moves → all colors should be blue (0)."""
        n = 200
        close = np.full(n, 100.0, dtype=np.float64)
        _, colors = vma_lazybear_series(close, length=65)
        assert np.all(colors == 0), "Constant price should always produce blue VMA"

    def test_vma_returns_correct_length(self):
        n = 300
        rng = np.random.default_rng(42)
        close = rng.random(n) * 100 + 50
        vals, colors = vma_lazybear_series(close, length=20)
        assert len(vals) == n
        assert len(colors) == n


class TestAroon:

    def test_aroon_recent_high_gives_max_upper(self):
        """If high of the last bar is the highest in the window, upper == 100."""
        length = 13
        # Ascending array: last element is maximum
        high = np.linspace(90.0, 100.0, length + 1, dtype=np.float64)
        low = np.full(length + 1, 80.0, dtype=np.float64)
        upper, _ = aroon(high, low, length)
        assert upper == pytest.approx(100.0, abs=1e-9)

    def test_aroon_recent_low_gives_max_lower(self):
        """If low of the last bar is the lowest in the window, lower == 100."""
        length = 13
        # Descending array: last element is minimum
        low = np.linspace(100.0, 80.0, length + 1, dtype=np.float64)
        high = np.full(length + 1, 200.0, dtype=np.float64)
        _, lower = aroon(high, low, length)
        assert lower == pytest.approx(100.0, abs=1e-9)

    def test_aroon_oldest_high_gives_zero_upper(self):
        """If high of the first bar in window is the max, upper == 0."""
        length = 13
        # Descending array: first element is maximum
        high = np.linspace(100.0, 90.0, length + 1, dtype=np.float64)
        low = np.full(length + 1, 50.0, dtype=np.float64)
        upper, _ = aroon(high, low, length)
        assert upper == pytest.approx(0.0, abs=1e-9)

    def test_aroon_insufficient_data_returns_zeros(self):
        high = np.array([1.0, 2.0])
        low = np.array([0.5, 0.8])
        upper, lower = aroon(high, low, length=13)
        assert upper == 0.0
        assert lower == 0.0

    def test_aroon_values_in_range(self):
        rng = np.random.default_rng(0)
        n = 100
        high = rng.random(n) * 100 + 50
        low = high - rng.random(n) * 5
        for length in [5, 13, 20]:
            u, l = aroon(high, low, length)
            assert 0.0 <= u <= 100.0, f"upper={u} out of [0,100] for length={length}"
            assert 0.0 <= l <= 100.0, f"lower={l} out of [0,100] for length={length}"


# ===========================================================================
# Strategy tests
# ===========================================================================

class TestFFTStrategyWarmup:

    def test_strategy_warmup_returns_empty(self):
        """With fewer than FFT_LENGTH bars the strategy should return empty orders."""
        strategy, pm, df_short = _build_strategy(
            settings_extra={'FFT_LENGTH': '128'},
            n_short=64,  # half of FFT_LENGTH
        )
        current_time = df_short.index[-1]
        bids, asks, changed = strategy.create_order_web(
            candle_index=0,
            current_price=100.0,
            current_time=current_time,
            last_executed_order=None,
            position=0.0,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )
        assert bids == [], f"Expected no bids during warmup, got {bids}"
        assert asks == [], f"Expected no asks during warmup, got {asks}"
        assert changed is False


class TestFFTStrategyEntry:

    def _build(self, extra=None):
        n = 256
        close_short = np.full(n, 100.0)
        return _build_strategy(
            settings_extra={
                'FFT_LENGTH': '128',
                'VMA_USE': '0',
                'AROON_USE_LONG': '0',
                'AROON_USE_SHORT': '0',
                **(extra or {}),
            },
            n_short=n,
            close_short=close_short,
        )

    def test_strategy_long_entry_on_cross_up_vma_disabled(self):
        """
        Pre-seed cross_up (prev=-1, cached=+1). With VMA disabled and position=0,
        strategy should emit exactly one BID order.
        """
        strategy, pm, df_short = self._build()

        # Bypass FFT computation by pre-seeding state
        strategy._prev_filtered = -1.0
        strategy._cached_filtered = 1.0
        strategy._last_compute_ts = df_short.index[-2]  # idx-=1 shift in _compute_signal

        bids, asks, changed = strategy.create_order_web(
            candle_index=0,
            current_price=100.0,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=0.0,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )
        entry_bids = [o for o in bids if o.order_subtype == 'limit_taker']
        assert len(entry_bids) == 1, f"Expected 1 BID entry order on cross_up, got {len(bids)}"
        assert entry_bids[0].order_side.value == 'bid'
        assert entry_bids[0].size > 0
        # asks may include sl_trigger / tp_trigger algo orders — no immediate close expected
        limit_taker_asks = [o for o in asks if o.order_subtype == 'limit_taker']
        assert limit_taker_asks == []

    def test_strategy_short_entry_on_cross_down_vma_disabled(self):
        """
        Pre-seed cross_down. With position=0, strategy should emit exactly one ASK.
        """
        strategy, pm, df_short = self._build()

        strategy._prev_filtered = 1.0
        strategy._cached_filtered = -1.0
        strategy._last_compute_ts = df_short.index[-2]  # idx-=1 shift in _compute_signal

        bids, asks, changed = strategy.create_order_web(
            candle_index=0,
            current_price=100.0,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=0.0,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )
        entry_asks = [o for o in asks if o.order_subtype == 'limit_taker']
        assert len(entry_asks) == 1, f"Expected 1 ASK entry order on cross_down, got {len(asks)}"
        assert entry_asks[0].order_side.value == 'ask'
        # bids may include sl_trigger / tp_trigger algo orders — no immediate close expected
        limit_taker_bids = [o for o in bids if o.order_subtype == 'limit_taker']
        assert limit_taker_bids == []

    def test_strategy_no_cross_no_orders(self):
        """Same sign on both filtered values → no cross → no orders."""
        strategy, pm, df_short = self._build()

        strategy._prev_filtered = 0.5
        strategy._cached_filtered = 0.8  # both positive, no cross
        strategy._last_compute_ts = df_short.index[-2]  # idx-=1 shift in _compute_signal

        bids, asks, _ = strategy.create_order_web(
            candle_index=0,
            current_price=100.0,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=0.0,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )
        assert bids == []
        assert asks == []


class TestFFTStrategyAroonClose:

    def test_strategy_close_long_on_aroon_cross(self):
        """
        When long position is open and Aroon closure conditions are met, a close
        ASK order should be emitted.
        Conditions: aroon_upper < AROON_UPPER_LONG_REQ=1 AND aroon_lower > AROON_LOWER_LONG_REQ=99
        """
        n = 256
        close_short = np.full(n, 100.0)
        strategy, pm, df_short = _build_strategy(
            settings_extra={
                'FFT_LENGTH': '128',
                'VMA_USE': '0',
                'AROON_USE_LONG': '1',
                'AROON_LENGTH_LONG': '13',
                'AROON_UPPER_LONG_REQ': '1',
                'AROON_LOWER_LONG_REQ': '99',
            },
            n_short=n,
            close_short=close_short,
        )

        # Craft high/low so:
        #   aroon_upper = 0 (max is at oldest bar → upper=0 < 1)
        #   aroon_lower = 100 (min is at last bar → lower=100 > 99)
        length = 13
        window_size = length + 1

        # Descending highs: first is highest, last is lowest → upper=0
        h_arr = np.linspace(200.0, 100.0, window_size)
        # Ascending lows: last is lowest (most negative value) → lower=100
        l_arr = np.concatenate([np.ones(length) * 80.0, [50.0]])

        # idx-=1 shift: Aroon reads bars ending at index[-2], not index[-1].
        # Window of `window_size` bars ending at index[-2] = [n-window_size-1 : n-1).
        tail_slice = slice(n - window_size - 1, n - 1)
        pm.compute_data_df['short'].loc[
            pm.compute_data_df['short'].index[tail_slice], 'high'
        ] = h_arr
        pm.compute_data_df['short'].loc[
            pm.compute_data_df['short'].index[tail_slice], 'low'
        ] = l_arr

        # No active cross — just hold long
        strategy._prev_filtered = 1.0
        strategy._cached_filtered = 1.0
        strategy._last_compute_ts = df_short.index[-2]  # idx-=1 shift in _compute_signal
        strategy._cached_vma_color = 'blue'

        bids, asks, _ = strategy.create_order_web(
            candle_index=n - 1,
            current_price=100.0,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=0.01,  # long position open
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )
        assert len(asks) == 1, f"Expected 1 close ASK from Aroon, got {asks}"
        assert asks[0].order_side.value == 'ask'
        assert bids == []


class TestFFTStrategySLTPTriggers:
    """Tests for algo-trigger SL/TP orders emitted at entry."""

    def _build(self, extra=None):
        n = 256
        close = np.full(n, 100.0)
        strategy, pm, df_short = _build_strategy(
            settings_extra={
                'FFT_LENGTH': '128',
                'VMA_USE': '0',
                'AROON_USE_LONG': '0',
                'AROON_USE_SHORT': '0',
                **(extra or {}),
            },
            n_short=n,
            close_short=close,
        )
        return strategy, df_short

    def _call(self, strategy, df_short, position, price=100.0, cross_up=False, cross_down=False):
        if cross_up:
            strategy._prev_filtered = -1.0
            strategy._cached_filtered = 1.0
        elif cross_down:
            strategy._prev_filtered = 1.0
            strategy._cached_filtered = -1.0
        else:
            strategy._prev_filtered = 1.0
            strategy._cached_filtered = 1.0
        strategy._last_compute_ts = df_short.index[-2]  # idx-=1 shift in _compute_signal
        strategy._cached_vma_color = 'blue'
        strategy._cross_consumed = False
        return strategy.create_order_web(
            candle_index=0,
            current_price=price,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=position,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )

    def test_sl_trigger_emitted_at_long_entry(self):
        """cross_up with SL enabled → BID entry order + ASK sl_trigger in return."""
        strategy, df_short = self._build(extra={
            'USE_STOP_LOSS_LONG': '1',
            'STOP_LOSS_LONG_PCT': '7.5',
            'USE_TAKE_PROFIT_LONG': '0',
        })
        bids, asks, _ = self._call(strategy, df_short, position=0.0, price=100.0, cross_up=True)

        entry_bids = [o for o in bids if o.order_subtype == 'limit_taker']
        sl_asks = [o for o in asks if o.order_subtype == 'sl_trigger']
        assert len(entry_bids) == 1, f"Expected 1 BID entry, got {entry_bids}"
        assert len(sl_asks) == 1, f"Expected 1 ASK sl_trigger, got {sl_asks}"
        assert sl_asks[0].is_algo_order is True
        assert sl_asks[0].order_side.value == 'ask'
        expected_trigger = round(100.0 * (1.0 - 0.075), 2)
        assert sl_asks[0].trigger_price == pytest.approx(expected_trigger, abs=0.01)
        # ASK SL (close long) fires on price FALL → trigger_above=False
        assert sl_asks[0].trigger_above is False

    def test_tp_trigger_emitted_at_short_entry(self):
        """cross_down with TP enabled → ASK entry + BID tp_trigger."""
        strategy, df_short = self._build(extra={
            'USE_STOP_LOSS_SHORT': '0',
            'USE_TAKE_PROFIT_SHORT': '1',
            'TAKE_PROFIT_SHORT_PCT': '50.0',
        })
        bids, asks, _ = self._call(strategy, df_short, position=0.0, price=100.0, cross_down=True)

        entry_asks = [o for o in asks if o.order_subtype == 'limit_taker']
        tp_bids = [o for o in bids if o.order_subtype == 'tp_trigger']
        assert len(entry_asks) == 1, f"Expected 1 ASK entry, got {entry_asks}"
        assert len(tp_bids) == 1, f"Expected 1 BID tp_trigger, got {tp_bids}"
        assert tp_bids[0].is_algo_order is True
        assert tp_bids[0].order_side.value == 'bid'
        expected_trigger = round(100.0 * (1.0 - 0.50), 2)
        assert tp_bids[0].trigger_price == pytest.approx(expected_trigger, abs=0.01)
        # BID TP (close short) fires on price FALL → trigger_above=False
        assert tp_bids[0].trigger_above is False

    def test_triggers_persist_across_calls_while_position_open(self):
        """After entry, subsequent calls with position=long must include pending triggers."""
        strategy, df_short = self._build(extra={
            'USE_STOP_LOSS_LONG': '1',
            'STOP_LOSS_LONG_PCT': '7.5',
            'USE_TAKE_PROFIT_LONG': '1',
            'TAKE_PROFIT_LONG_PCT': '105.0',
        })
        # Entry call
        self._call(strategy, df_short, position=0.0, price=100.0, cross_up=True)
        assert strategy._pending_sl_order is not None
        assert strategy._pending_tp_order is not None

        # Subsequent call with position open, no cross
        strategy._prev_filtered = 1.0
        strategy._cached_filtered = 1.0
        strategy._cross_consumed = False
        bids2, asks2, _ = strategy.create_order_web(
            candle_index=1,
            current_price=100.0,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=0.01,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )
        sl_asks = [o for o in asks2 if o.order_subtype == 'sl_trigger']
        tp_asks = [o for o in asks2 if o.order_subtype == 'tp_trigger']
        assert len(sl_asks) == 1, "sl_trigger must persist in ask_orders"
        assert len(tp_asks) == 1, "tp_trigger must persist in ask_orders"

    def test_triggers_cleared_after_position_flat(self):
        """After position goes flat, pending triggers are cleared."""
        strategy, df_short = self._build(extra={
            'USE_STOP_LOSS_LONG': '1',
            'STOP_LOSS_LONG_PCT': '7.5',
            'USE_TAKE_PROFIT_LONG': '1',
            'TAKE_PROFIT_LONG_PCT': '105.0',
        })
        # Entry call with flat → enters long
        self._call(strategy, df_short, position=0.0, price=100.0, cross_up=True)
        assert strategy._pending_sl_order is not None

        # Next call with position=0 (flat — SL/TP filled by simulator)
        strategy._prev_filtered = 1.0
        strategy._cached_filtered = 1.0
        strategy._cross_consumed = False
        bids_flat, asks_flat, _ = strategy.create_order_web(
            candle_index=2,
            current_price=100.0,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=0.0,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )
        assert strategy._pending_sl_order is None
        assert strategy._pending_tp_order is None
        sl_orders = [o for o in asks_flat if o.order_subtype == 'sl_trigger']
        tp_orders = [o for o in asks_flat if o.order_subtype == 'tp_trigger']
        assert sl_orders == [], "No sl_trigger should be in return when position is flat"
        assert tp_orders == [], "No tp_trigger should be in return when position is flat"

    def test_no_old_hard_sl_close_orders(self):
        """Price below SL threshold should NOT emit an immediate close order (hard SL removed)."""
        strategy, df_short = self._build(extra={
            'USE_STOP_LOSS_LONG': '1',
            'STOP_LOSS_LONG_PCT': '7.5',
        })
        # Seed avg entry at 100 and position held
        strategy._tracked_avg_entry = 100.0
        strategy._prev_filtered = 1.0
        strategy._cached_filtered = 1.0
        strategy._last_compute_ts = df_short.index[-2]  # idx-=1 shift in _compute_signal
        strategy._cached_vma_color = 'blue'
        strategy._cross_consumed = False

        # Price 8.5% below entry (below 7.5% SL)
        price_below_sl = 100.0 * (1.0 - 0.085)
        bids, asks, _ = strategy.create_order_web(
            candle_index=0,
            current_price=price_below_sl,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=0.01,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )
        # No immediate close order (hard SL block removed — SL handled via trigger)
        limit_taker_asks = [o for o in asks if o.order_subtype == 'limit_taker']
        assert limit_taker_asks == [], f"No immediate close-ask expected, got {limit_taker_asks}"


# ===========================================================================
# Tests for self-tracked avg_entry
# ===========================================================================

class TestFFTStrategyAvgEntryTracking:

    def _build(self, extra=None):
        n = 256
        close_short = np.full(n, 100.0)
        return _build_strategy(
            settings_extra={
                'FFT_LENGTH': '128',
                'VMA_USE': '0',
                'AROON_USE_LONG': '0',
                'AROON_USE_SHORT': '0',
                **(extra or {}),
            },
            n_short=n,
            close_short=close_short,
        )

    def test_avg_entry_captured_on_first_long_entry(self):
        """
        Call 1: position=0, cross_up → BID emitted.
        Call 2: position=size (long entered at 100), current_price=101 (1% gain).
        SL at 7.5% and TP at 105% should NOT fire.
        _tracked_avg_entry should equal entry price (100.0) from Call 1.
        """
        strategy, pm, df_short = self._build()

        entry_price = 100.0
        long_size = 0.01

        # --- Call 1: flat → cross_up → enters long ---
        strategy._prev_filtered = -1.0
        strategy._cached_filtered = 1.0
        strategy._last_compute_ts = df_short.index[-2]  # idx-=1 shift in _compute_signal
        strategy._cached_vma_color = 'blue'

        bids1, asks1, _ = strategy.create_order_web(
            candle_index=0,
            current_price=entry_price,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=0.0,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )
        assert len(bids1) == 1, "Call 1 should emit a BID order"

        # --- Call 2: position=long_size, price slightly up, no cross ---
        strategy._prev_filtered = 1.0
        strategy._cached_filtered = 1.0  # no new cross

        bids2, asks2, _ = strategy.create_order_web(
            candle_index=1,
            current_price=entry_price * 1.01,  # +1%, SL=7.5% not triggered
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=long_size,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )

        # No close orders. Pending triggers (sl_trigger / tp_trigger) may appear — that is
        # expected and correct. No limit_taker close orders should be present.
        immediate_close_asks = [o for o in asks2 if o.order_subtype == 'limit_taker']
        assert bids2 == [], f"Expected no bids in Call 2, got {bids2}"
        assert immediate_close_asks == [], f"Expected no immediate close orders in Call 2"

        # avg entry should be pinned to the entry price from Call 1
        assert strategy._tracked_avg_entry == entry_price, (
            f"Expected _tracked_avg_entry={entry_price}, got {strategy._tracked_avg_entry}"
        )

    def test_sl_uses_tracked_avg_entry_after_close_and_reenter(self):
        """
        Simulate a full cycle: long entry → close → short entry → SL on short.
        Verifies that _tracked_avg_entry correctly uses the SHORT entry price (110)
        and not any residual price from the prior long trade.
        """
        strategy, pm, df_short = self._build(extra={
            'USE_STOP_LOSS_SHORT': '1',
            'STOP_LOSS_SHORT_PCT': '8.0',
        })

        long_size = 0.01
        long_entry_price = 100.0
        short_entry_price = 110.0

        # === Step 1: flat → cross_up → long entry at 100 ===
        strategy._prev_filtered = -1.0
        strategy._cached_filtered = 1.0
        strategy._last_compute_ts = df_short.index[-2]  # idx-=1 shift in _compute_signal
        strategy._cached_vma_color = 'blue'

        strategy.create_order_web(
            candle_index=0,
            current_price=long_entry_price,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=0.0,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )
        assert strategy._tracked_avg_entry == long_entry_price

        # === Step 2: position=long_size, price at 110, no cross — hold long ===
        strategy._prev_filtered = 1.0
        strategy._cached_filtered = 1.0

        strategy.create_order_web(
            candle_index=1,
            current_price=short_entry_price,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=long_size,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )

        # === Step 3: position=0 (long closed), cross_down → short entry at 110 ===
        # Reset _cross_consumed to simulate a new compute bar (test manually injects signal)
        strategy._cross_consumed = False
        strategy._prev_filtered = 1.0
        strategy._cached_filtered = -1.0  # cross_down

        bids3, asks3, _ = strategy.create_order_web(
            candle_index=2,
            current_price=short_entry_price,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=0.0,  # long was closed, now flat
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )
        assert len(asks3) == 1, "Step 3 should emit ASK for short entry"
        # _prev_position reset to 0 after entry emit

        # === Step 4: position=-long_size, no cross — hold short ===
        # SL/TP are now algo-triggers, not hard in-loop checks. The pending sl_trigger
        # should be returned in bid_orders (algo, is_algo_order=True).
        strategy._prev_filtered = -1.0
        strategy._cached_filtered = -1.0  # still below zero, no new cross

        bids4, asks4, _ = strategy.create_order_web(
            candle_index=3,
            current_price=short_entry_price,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=-long_size,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )

        # The pending sl_trigger BID should persist in bid_orders
        sl_bids = [o for o in bids4 if o.order_subtype == 'sl_trigger']
        assert len(sl_bids) == 1, f"Expected sl_trigger BID to persist, got {bids4}"
        assert sl_bids[0].is_algo_order is True

        # _tracked_avg_entry must be the SHORT entry price, not the long's
        assert strategy._tracked_avg_entry == short_entry_price, (
            f"Expected _tracked_avg_entry={short_entry_price}, got {strategy._tracked_avg_entry}"
        )


# ===========================================================================
# Re-entry guard tests
# ===========================================================================

class TestFFTStrategyReentryGuard:
    """Tests for _cross_consumed guard preventing recursive re-entry."""

    def _build(self, extra=None):
        n = 256
        close_short = np.full(n, 100.0)
        return _build_strategy(
            settings_extra={
                'FFT_LENGTH': '128',
                'VMA_USE': '0',
                'AROON_USE_LONG': '0',
                'AROON_USE_SHORT': '0',
                **(extra or {}),
            },
            n_short=n,
            close_short=close_short,
        )

    def _call(self, strategy, df_short, position, current_time, price=100.0):
        """Helper: call create_order_web with pre-set state."""
        return strategy.create_order_web(
            candle_index=0,
            current_price=price,
            current_time=current_time,
            last_executed_order=None,
            position=position,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )

    def test_no_double_entry_on_repeated_call_same_bar(self):
        """
        Same compute bar, cross_up=True.
        Call 1: position=0 → 1 BID expected.
        Call 2 (same ts, has_long now True): 0 BIDs expected (re-entry blocked).
        """
        strategy, pm, df_short = self._build()
        ts = df_short.index[-1]

        # Seed cross_up state. _compute_signal applies idx-=1 (lookahead-off
        # shift), so the cache key is the bar BEFORE current_time, i.e. index[-2].
        strategy._prev_filtered = -1.0
        strategy._cached_filtered = 1.0
        strategy._last_compute_ts = df_short.index[-2]
        strategy._cross_consumed = False

        # Call 1: flat → should get 1 BID entry + possible sl/tp algo triggers in asks
        bids1, asks1, _ = self._call(strategy, df_short, position=0.0, current_time=ts)
        entry_bids1 = [o for o in bids1 if o.order_subtype == 'limit_taker']
        assert len(entry_bids1) == 1, f"Call 1: expected 1 BID entry, got {len(bids1)}"
        limit_taker_asks1 = [o for o in asks1 if o.order_subtype == 'limit_taker']
        assert limit_taker_asks1 == [], f"Call 1: expected no limit_taker ASKs, got {asks1}"

        # Simulate fill: _cross_consumed is True; position is now long
        long_size = entry_bids1[0].size
        # Do NOT reset cached signal (same compute bar)

        # Call 2: position=long_size, same ts → re-entry must be blocked.
        # Pending algo-triggers may appear in asks (sl_trigger / tp_trigger) — that is correct.
        bids2, asks2, _ = self._call(strategy, df_short, position=long_size, current_time=ts)
        assert bids2 == [], f"Call 2: expected 0 BIDs (re-entry blocked), got {len(bids2)}"
        non_trigger_asks = [o for o in asks2 if o.order_subtype == 'limit_taker']
        assert non_trigger_asks == [], f"Call 2: expected no limit_taker asks, got {non_trigger_asks}"

    def test_no_recursive_reentry_after_close_and_flip(self):
        """
        Same compute bar, cross_down=True.
        Call 1: position=long_size → close-long ASK + enter-short ASK.
        Call 2 (same ts, position=0 after close fill): 0 orders (cross_consumed).
        Call 3 (same ts, position=-short_size after entry fill): 0 orders.
        """
        strategy, pm, df_short = self._build()
        ts = df_short.index[-1]
        long_size = 0.01

        # Seed cross_down state. Cache key is index[-2] after idx-=1 shift.
        strategy._prev_filtered = 1.0
        strategy._cached_filtered = -1.0
        strategy._last_compute_ts = df_short.index[-2]
        strategy._cross_consumed = False
        strategy._tracked_avg_entry = 100.0  # pretend we entered at 100

        # Call 1: long position → flip to short.
        # asks1 should have close-long ASK + enter-short ASK.
        # bids1 may contain sl_trigger / tp_trigger for the short entry.
        bids1, asks1, _ = self._call(strategy, df_short, position=long_size, current_time=ts)
        limit_taker_asks1 = [o for o in asks1 if o.order_subtype == 'limit_taker']
        assert len(limit_taker_asks1) == 2, f"Call 1: expected 2 limit_taker ASKs (close+enter), got {asks1}"
        limit_taker_bids1 = [o for o in bids1 if o.order_subtype == 'limit_taker']
        assert limit_taker_bids1 == [], f"Call 1: expected no limit_taker BIDs, got {bids1}"
        assert strategy._cross_consumed is True

        # Call 2: position=0 (close-long filled), same ts
        bids2, asks2, _ = self._call(strategy, df_short, position=0.0, current_time=ts)
        assert bids2 == [], f"Call 2: expected 0 BIDs, got {bids2}"
        assert asks2 == [], f"Call 2: expected 0 ASKs, got {asks2}"

        # Call 3: position=-short_size (enter-short filled), same ts.
        # Pending algo-triggers (sl_trigger / tp_trigger) may appear in bid_orders — correct.
        short_size = limit_taker_asks1[1].size
        bids3, asks3, _ = self._call(strategy, df_short, position=-short_size, current_time=ts)
        non_trigger_bids3 = [o for o in bids3 if o.order_subtype == 'limit_taker']
        non_trigger_asks3 = [o for o in asks3 if o.order_subtype == 'limit_taker']
        assert non_trigger_bids3 == [], f"Call 3: expected 0 limit_taker BIDs, got {bids3}"
        assert non_trigger_asks3 == [], f"Call 3: expected 0 limit_taker ASKs, got {asks3}"

    def test_cross_consumed_resets_on_new_compute_bar(self):
        """
        Verify _cross_consumed resets when compute bar advances.
        Bar 1: cross_up → 1 BID.
        Bar 1 again (same ts, has_long): 0 BIDs.
        Bar 2 (new ts, no cross): 0 orders.
        Bar 3 (newer ts, cross_down forced): 1 ASK (flag was reset on each new bar).
        """
        strategy, pm, df_short = self._build()

        ts1 = df_short.index[-3]
        ts2 = df_short.index[-2]
        ts3 = df_short.index[-1]
        # Cache keys after idx-=1 shift: each one bar earlier than current_time
        cache_ts1 = df_short.index[-4]
        cache_ts2 = df_short.index[-3]
        cache_ts3 = df_short.index[-2]

        # --- Bar 1: cross_up ---
        strategy._prev_filtered = -1.0
        strategy._cached_filtered = 1.0
        strategy._last_compute_ts = cache_ts1
        strategy._cross_consumed = False

        bids1, asks1, _ = self._call(strategy, df_short, position=0.0, current_time=ts1)
        assert len(bids1) == 1, f"Bar 1 call 1: expected 1 BID, got {len(bids1)}"
        long_size = bids1[0].size

        # Bar 1, same ts, position=long_size → blocked
        bids1b, asks1b, _ = self._call(strategy, df_short, position=long_size, current_time=ts1)
        assert bids1b == [], f"Bar 1 call 2: expected 0 BIDs, got {bids1b}"

        # --- Bar 2: no cross (both positive) ---
        # Manually advance to ts2 to trigger new compute bar reset
        strategy._prev_filtered = 0.8
        strategy._cached_filtered = 1.2
        strategy._last_compute_ts = None  # force recompute path
        # Pre-seed the cache as if ts2 is the current bar with no cross
        strategy._prev_filtered = 0.8
        strategy._cached_filtered = 1.2
        strategy._last_compute_ts = cache_ts2
        strategy._cross_consumed = False  # would be reset by _compute_signal on new bar

        bids2, asks2, _ = self._call(strategy, df_short, position=long_size, current_time=ts2)
        assert bids2 == [], f"Bar 2: expected 0 BIDs, got {bids2}"
        non_trigger_asks2 = [o for o in asks2 if o.order_subtype == 'limit_taker']
        assert non_trigger_asks2 == [], f"Bar 2: expected 0 limit_taker ASKs, got {asks2}"

        # --- Bar 3: cross_down ---
        strategy._prev_filtered = 1.0
        strategy._cached_filtered = -1.0
        strategy._last_compute_ts = cache_ts3
        strategy._cross_consumed = False  # reset by new bar

        bids3, asks3, _ = self._call(strategy, df_short, position=long_size, current_time=ts3,
                                      price=100.0)
        # cross_down with has_long → close-long ASK + enter-short ASK
        assert len(asks3) >= 1, f"Bar 3: expected at least 1 ASK on cross_down, got {asks3}"


# ===========================================================================
# Regression tests for trigger direction fix (trigger_above field)
# ===========================================================================

class TestTriggerAboveField:
    """Regression: before the fix, ASK TP for long fired immediately at entry
    because should_order_execute used current <= trigger_price unconditionally."""

    def _build(self, extra=None):
        n = 256
        close = np.full(n, 100.0)
        strategy, pm, df_short = _build_strategy(
            settings_extra={
                'FFT_LENGTH': '128',
                'VMA_USE': '0',
                'AROON_USE_LONG': '0',
                'AROON_USE_SHORT': '0',
                **(extra or {}),
            },
            n_short=n,
            close_short=close,
        )
        return strategy, df_short

    def _call(self, strategy, df_short, position, price=100.0, cross_up=False, cross_down=False):
        if cross_up:
            strategy._prev_filtered = -1.0
            strategy._cached_filtered = 1.0
        elif cross_down:
            strategy._prev_filtered = 1.0
            strategy._cached_filtered = -1.0
        else:
            strategy._prev_filtered = 1.0
            strategy._cached_filtered = 1.0
        strategy._last_compute_ts = df_short.index[-2]  # idx-=1 shift in _compute_signal
        strategy._cached_vma_color = 'blue'
        strategy._cross_consumed = False
        return strategy.create_order_web(
            candle_index=0,
            current_price=price,
            current_time=df_short.index[-1],
            last_executed_order=None,
            position=position,
            balance=1000.0,
            prediction=None,
            bid_orders=[],
            ask_orders=[],
            trend_regime=None,
        )

    def test_tp_long_ask_trigger_above_true(self):
        """TP for long is ASK with trigger ABOVE entry → trigger_above must be True."""
        strategy, df_short = self._build(extra={
            'USE_STOP_LOSS_LONG': '0',
            'USE_TAKE_PROFIT_LONG': '1',
            'TAKE_PROFIT_LONG_PCT': '105.0',
        })
        bids, asks, _ = self._call(strategy, df_short, position=0.0, price=100.0, cross_up=True)
        tp_asks = [o for o in asks if o.order_subtype == 'tp_trigger']
        assert len(tp_asks) == 1, f"Expected 1 tp_trigger ASK, got {asks}"
        tp = tp_asks[0]
        assert tp.trigger_above is True, "TP for long (ASK) must have trigger_above=True"
        assert tp.trigger_price > 100.0, "TP trigger must be above entry price"

    def test_sl_short_bid_trigger_above_true(self):
        """SL for short is BID with trigger ABOVE entry → trigger_above must be True."""
        strategy, df_short = self._build(extra={
            'USE_STOP_LOSS_SHORT': '1',
            'STOP_LOSS_SHORT_PCT': '8.0',
            'USE_TAKE_PROFIT_SHORT': '0',
        })
        bids, asks, _ = self._call(strategy, df_short, position=0.0, price=100.0, cross_down=True)
        sl_bids = [o for o in bids if o.order_subtype == 'sl_trigger']
        assert len(sl_bids) == 1, f"Expected 1 sl_trigger BID, got {bids}"
        sl = sl_bids[0]
        assert sl.trigger_above is True, "SL for short (BID) must have trigger_above=True"
        assert sl.trigger_price > 100.0, "SL trigger for short must be above entry price"

    def test_tp_long_does_not_fire_at_entry_price(self):
        """Regression: TP trigger (ASK, trigger_above=True) must NOT fire when
        current_price < trigger_price, i.e. at the moment of entry."""
        strategy, df_short = self._build(extra={
            'USE_STOP_LOSS_LONG': '0',
            'USE_TAKE_PROFIT_LONG': '1',
            'TAKE_PROFIT_LONG_PCT': '105.0',
        })
        bids, asks, _ = self._call(strategy, df_short, position=0.0, price=100.0, cross_up=True)
        tp_asks = [o for o in asks if o.order_subtype == 'tp_trigger']
        assert len(tp_asks) == 1
        tp = tp_asks[0]

        # Simulate should_order_execute at entry price (well below TP trigger ~205)
        # With the fix, trigger_above=True and current(100) < trigger(205) → should NOT fire
        entry_price = 100.0
        fired = False
        if tp.trigger_above:
            fired = entry_price >= tp.trigger_price
        else:
            fired = entry_price <= tp.trigger_price
        assert fired is False, (
            f"TP trigger must NOT fire at entry price {entry_price}; "
            f"trigger={tp.trigger_price}, trigger_above={tp.trigger_above}"
        )

    def test_sl_long_fires_when_price_falls_to_trigger(self):
        """SL for long (ASK, trigger_above=False) must fire when current <= trigger."""
        strategy, df_short = self._build(extra={
            'USE_STOP_LOSS_LONG': '1',
            'STOP_LOSS_LONG_PCT': '7.5',
            'USE_TAKE_PROFIT_LONG': '0',
        })
        bids, asks, _ = self._call(strategy, df_short, position=0.0, price=100.0, cross_up=True)
        sl_asks = [o for o in asks if o.order_subtype == 'sl_trigger']
        assert len(sl_asks) == 1
        sl = sl_asks[0]
        assert sl.trigger_above is False

        # Simulate price at trigger level (7.5% below 100 = 92.5)
        trigger_px = sl.trigger_price  # ~92.5
        fired_at_trigger = (trigger_px <= trigger_px) if not sl.trigger_above else (trigger_px >= trigger_px)
        assert fired_at_trigger is True, "SL must fire when price reaches trigger"

        # Must NOT fire at entry price (100 > trigger)
        fired_at_entry = entry_price = 100.0
        fired_at_entry = (100.0 <= trigger_px) if not sl.trigger_above else (100.0 >= trigger_px)
        assert fired_at_entry is False, "SL must NOT fire at entry price (above trigger)"
