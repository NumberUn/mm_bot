"""
FFT + VMA + Aroon directional strategy.

Translated from Pine Script v5 (vovas_stuff.txt) to Python.
All indicators are computed internally — no dependency on prediction_module
indicator fields (only compute_data_df raw OHLCV DataFrames are used).

Structural style mirrors EmaGridStrategy.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from core.enums import Order, OrderType
from strategies.base_strategy import BaseStrategy
from strategies.fft_indicators import (
    fft_band_pass,
    vma_lazybear_series,
    aroon,
    ohlc4,
)

# ---------------------------------------------------------------------------
# Timeframe key mapping  (config string → compute_data_df key)
# ---------------------------------------------------------------------------
_TF_KEY_MAP = {
    'SHORT': 'short',
    'MEDIUM': 'medium',
    'LONG': 'long',
    'GLOBAL': 'global',
}


class FFTStrategy(BaseStrategy):
    """FFT band-pass + VMA filter + Aroon exit directional strategy.

    Entry rule  : zero-cross of the FFT-filtered source series.
    VMA filter  : optional HTF VMA color gate for entries.
    Exit rules  : Aroon cross, hard SL/TP, trailing SL/TP, VMA cancel.
    """

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def __init__(self,
                 prediction_module,
                 settings: dict,
                 maker_fee: float,
                 taker_fee: float,
                 min_size: float,
                 last_id: int,
                 client):
        super().__init__(prediction_module, settings, maker_fee, taker_fee,
                         min_size, last_id, client)

        # --- FFT params ---------------------------------------------------
        self._fft_n = int(settings.get('FFT_LENGTH', 128))
        self._fft_n_first = int(settings.get('FFT_N_FIRST', 1))
        self._fft_n_last = int(settings.get('FFT_N_LAST', 12))
        self._fft_source = str(settings.get('FFT_SOURCE', 'ohlc4')).lower()
        self._fft_standardize = str(settings.get('FFT_STANDARDIZE', '1')) == '1'
        _fft_tf_raw = str(settings.get('FFT_TIMEFRAME', 'SHORT')).upper()
        self._fft_tf_key = _TF_KEY_MAP.get(_fft_tf_raw, 'short')

        # --- VMA params ---------------------------------------------------
        self._vma_use = str(settings.get('VMA_USE', '1')) == '1'
        self._vma_length = int(settings.get('VMA_LENGTH', 65))
        _vma_tf_raw = str(settings.get('VMA_TIMEFRAME', 'GLOBAL')).upper()
        self._vma_tf_key = _TF_KEY_MAP.get(_vma_tf_raw, 'global')
        self._vma_source = str(settings.get('VMA_SOURCE', 'close')).lower()
        self._vma_allow_long = str(settings.get('VMA_ALLOW_LONG', 'Green or Blue'))
        self._vma_allow_short = str(settings.get('VMA_ALLOW_SHORT', 'Blue'))
        self._vma_use_stop_loss = str(settings.get('VMA_USE_STOP_LOSS', '0')) == '1'
        self._vma_cancel_long = str(settings.get('VMA_CANCEL_LONG', 'Red'))
        self._vma_cancel_short = str(settings.get('VMA_CANCEL_SHORT', 'Green'))

        # --- Aroon params -------------------------------------------------
        self._aroon_use_long = str(settings.get('AROON_USE_LONG', '1')) == '1'
        self._aroon_use_short = str(settings.get('AROON_USE_SHORT', '1')) == '1'
        self._aroon_length_long = int(settings.get('AROON_LENGTH_LONG', 13))
        self._aroon_length_short = int(settings.get('AROON_LENGTH_SHORT', 13))
        self._aroon_upper_long_req = float(settings.get('AROON_UPPER_LONG_REQ', 1))
        self._aroon_lower_long_req = float(settings.get('AROON_LOWER_LONG_REQ', 99))
        self._aroon_upper_short_req = float(settings.get('AROON_UPPER_SHORT_REQ', 99))
        self._aroon_lower_short_req = float(settings.get('AROON_LOWER_SHORT_REQ', 1))

        # --- Entry permission -------------------------------------------
        self._allow_long = str(settings.get('ALLOW_LONG', '1')) == '1'
        self._allow_short = str(settings.get('ALLOW_SHORT', '1')) == '1'

        # --- Hard SL/TP (percentages → fractions) -----------------------
        self._use_sl_long = str(settings.get('USE_STOP_LOSS_LONG', '1')) == '1'
        self._sl_long_pct = float(settings.get('STOP_LOSS_LONG_PCT', 7.5)) * 0.01
        self._use_sl_short = str(settings.get('USE_STOP_LOSS_SHORT', '1')) == '1'
        self._sl_short_pct = float(settings.get('STOP_LOSS_SHORT_PCT', 8.0)) * 0.01

        self._use_tp_long = str(settings.get('USE_TAKE_PROFIT_LONG', '1')) == '1'
        self._tp_long_pct = float(settings.get('TAKE_PROFIT_LONG_PCT', 105.0)) * 0.01
        self._use_tp_short = str(settings.get('USE_TAKE_PROFIT_SHORT', '1')) == '1'
        self._tp_short_pct = float(settings.get('TAKE_PROFIT_SHORT_PCT', 50.0)) * 0.01

        # --- Trailing SL ------------------------------------------------
        self._use_tsl_long = str(settings.get('USE_TRAILING_SL_LONG', '0')) == '1'
        self._tsl_long_pct = float(settings.get('TRAILING_SL_LONG_PCT', 2.0)) * 0.01
        self._use_tsl_short = str(settings.get('USE_TRAILING_SL_SHORT', '0')) == '1'
        self._tsl_short_pct = float(settings.get('TRAILING_SL_SHORT_PCT', 2.0)) * 0.01

        # --- Trailing TP ------------------------------------------------
        self._use_ttp_long = str(settings.get('USE_TRAILING_TP_LONG', '0')) == '1'
        self._ttp_long_min_pct = float(settings.get('TRAILING_TP_LONG_MIN_PCT', 10.0)) * 0.01
        self._ttp_long_pct = float(settings.get('TRAILING_TP_LONG_PCT', 2.0)) * 0.01
        self._use_ttp_short = str(settings.get('USE_TRAILING_TP_SHORT', '0')) == '1'
        self._ttp_short_min_pct = float(settings.get('TRAILING_TP_SHORT_MIN_PCT', 10.0)) * 0.01
        self._ttp_short_pct = float(settings.get('TRAILING_TP_SHORT_PCT', 2.0)) * 0.01

        # --- Internal state ---------------------------------------------
        self._prev_filtered: float | None = None
        self._cached_filtered: float | None = None
        self._last_compute_ts = None
        self._cached_vma_color: str = 'blue'   # 'green' / 'red' / 'blue'

        # VMA full-history cache
        self._vma_cache_id: int | None = None
        self._vma_color_array: np.ndarray | None = None

        # Trailing SL state
        self._tsl_armed: bool = False
        self._tsl_price: float = 0.0   # For long: running max stop, for short: running min stop

        # Trailing TP state
        self._ttp_armed: bool = False
        self._ttp_price: float = 0.0   # Same logic
        self._ttp_active: bool = False  # Activated once min-profit reached

        # Self-tracked avg entry price (independent of simulator state)
        self._tracked_avg_entry: float = 0.0
        self._prev_position: float = 0.0

        self._cross_consumed: bool = False  # True after we acted on the current compute bar's cross

        # Pending algo-trigger orders for SL and TP (filled by simulator on any intrabar tick)
        self._pending_sl_order: Order | None = None
        self._pending_tp_order: Order | None = None

        self._debug = settings.get('STRATEGY_DEBUG', '0') == '1'

    # ------------------------------------------------------------------
    # Helpers: compute_data_df access
    # ------------------------------------------------------------------

    def _get_compute_df(self, tf_key: str) -> pd.DataFrame:
        """Return the raw OHLCV DataFrame for the given timeframe key."""
        return self.prediction_module.compute_data_df[tf_key]

    def _build_source_series(self, df: pd.DataFrame, src_name: str,
                              idx_end: int, n: int) -> np.ndarray | None:
        """
        Build the source array of length *n* ending at df.iloc[idx_end].
        Returns None if there is not enough data.
        """
        idx_start = idx_end - n + 1
        if idx_start < 0:
            return None
        chunk = df.iloc[idx_start: idx_end + 1]
        if src_name == 'ohlc4':
            return ohlc4(
                chunk['open'].to_numpy(dtype=np.float64),
                chunk['high'].to_numpy(dtype=np.float64),
                chunk['low'].to_numpy(dtype=np.float64),
                chunk['close'].to_numpy(dtype=np.float64),
            )
        elif src_name == 'hl2':
            return ((chunk['high'] + chunk['low']) / 2).to_numpy(dtype=np.float64)
        elif src_name == 'hlc3':
            return ((chunk['high'] + chunk['low'] + chunk['close']) / 3).to_numpy(dtype=np.float64)
        else:  # 'close' or anything else
            return chunk['close'].to_numpy(dtype=np.float64)

    # ------------------------------------------------------------------
    # Signal computation (cached per compute candle)
    # ------------------------------------------------------------------

    def _compute_signal(self, current_time) -> dict | None:
        """
        Compute FFT filtered value, VMA color, and Aroon values for the
        bar that is currently closed (or last available) relative to
        *current_time*.

        Recalculates only when a new compute-candle has closed.
        Returns a dict with all signal fields, or None during warmup.
        """
        df_fft = self._get_compute_df(self._fft_tf_key)
        if df_fft is None or len(df_fft) < 2:
            return None

        # Find the LAST FULLY CLOSED bar at or before current_time.
        # searchsorted(side='right') - 1 returns the bar whose START timestamp
        # is <= current_time — but that bar may still be in progress (e.g., a
        # 1H FFT bar at 12:00 is "in progress" between 12:00 and 13:00 while
        # execution loops over 1m bars). Reading its OHLC reveals future data
        # because compute_data_df stores END-of-bar OHLC for all historical
        # bars upfront. The fix is the same Pine `[1]` shift that VMA already
        # applies below: step back by one bar so we use the previous bar that
        # has GUARANTEED closed (the next bar has started).
        idx = int(df_fft.index.searchsorted(current_time, side='right')) - 1
        idx = idx - 1  # vma[1] + lookahead_on emulation — avoid HTF lookahead
        if idx < 0:
            return None

        bar_ts = df_fft.index[idx]

        # Return cache if same bar
        if self._last_compute_ts == bar_ts and self._cached_filtered is not None:
            return self._make_signal_dict(df_fft, idx)

        # ---- FFT --------------------------------------------------------
        n = self._fft_n
        src_arr = self._build_source_series(df_fft, self._fft_source, idx, n)
        if src_arr is None:
            return None  # Warmup: not enough bars

        filtered = fft_band_pass(src_arr, n,
                                 self._fft_n_first, self._fft_n_last,
                                 self._fft_standardize)

        self._prev_filtered = self._cached_filtered
        self._cached_filtered = filtered

        # ---- VMA --------------------------------------------------------
        df_vma = self._get_compute_df(self._vma_tf_key)
        if df_vma is not None and len(df_vma) >= 2:
            # Build cache once. Detect changes in the underlying DataFrame by id() —
            # in this codebase compute_data_df is built once and not mutated, so id()
            # is a stable cache key. If it changes (e.g. live mode), recompute.
            if self._vma_cache_id != id(df_vma) or self._vma_color_array is None \
                    or len(self._vma_color_array) != len(df_vma):
                close_full = df_vma['close'].to_numpy(dtype=np.float64)
                _, full_colors = vma_lazybear_series(close_full, self._vma_length)
                self._vma_color_array = full_colors
                self._vma_cache_id = id(df_vma)
                if self._debug:
                    self.print(f"[FFT] VMA precomputed on full history: "
                               f"len={len(close_full)}, colors green/blue/red = "
                               f"{int((full_colors == 1).sum())}/"
                               f"{int((full_colors == 0).sum())}/"
                               f"{int((full_colors == -1).sum())}")

            # Index lookup: same logic as before — last closed VMA bar with vma[1] semantic.
            vma_idx = int(df_vma.index.searchsorted(current_time, side='right')) - 1
            vma_idx = vma_idx - 1  # vma[1] + lookahead_on emulation
            if 0 <= vma_idx < len(self._vma_color_array):
                raw_color = int(self._vma_color_array[vma_idx])
                if raw_color == 1:
                    self._cached_vma_color = 'green'
                elif raw_color == -1:
                    self._cached_vma_color = 'red'
                else:
                    self._cached_vma_color = 'blue'

        # ---- Update timestamp ------------------------------------------
        self._last_compute_ts = bar_ts
        self._cross_consumed = False  # new compute bar — fresh cross detection allowed

        return self._make_signal_dict(df_fft, idx)

    def _make_signal_dict(self, df_fft: pd.DataFrame, idx: int) -> dict:
        """Build the signal dict from current cached state."""
        # Aroon — using the FFT timeframe df
        length_l = self._aroon_length_long
        length_s = self._aroon_length_short

        need_l = length_l + 1
        need_s = length_s + 1

        if idx + 1 >= need_l:
            h_l = df_fft['high'].iloc[idx - need_l + 1: idx + 1].to_numpy(dtype=np.float64)
            l_l = df_fft['low'].iloc[idx - need_l + 1: idx + 1].to_numpy(dtype=np.float64)
            aroon_lu, aroon_ll = aroon(h_l, l_l, length_l)
        else:
            aroon_lu = aroon_ll = 50.0  # neutral during warmup

        if idx + 1 >= need_s:
            h_s = df_fft['high'].iloc[idx - need_s + 1: idx + 1].to_numpy(dtype=np.float64)
            l_s = df_fft['low'].iloc[idx - need_s + 1: idx + 1].to_numpy(dtype=np.float64)
            aroon_su, aroon_sl = aroon(h_s, l_s, length_s)
        else:
            aroon_su = aroon_sl = 50.0

        return {
            'filtered': self._cached_filtered,
            'prev_filtered': self._prev_filtered,
            'vma_color': self._cached_vma_color,
            'aroon_long_upper': aroon_lu,
            'aroon_long_lower': aroon_ll,
            'aroon_short_upper': aroon_su,
            'aroon_short_lower': aroon_sl,
        }

    # ------------------------------------------------------------------
    # VMA rule checkers
    # ------------------------------------------------------------------

    def _check_vma_rule(self, direction: str, color: str, setting: str) -> bool:
        """
        Return True if the VMA color satisfies the Pine-style *setting* string
        for the given *direction* ('long' | 'short').
        """
        setting = setting.strip()
        if setting == 'Green':
            return color == 'green'
        elif setting == 'Red':
            return color == 'red'
        elif setting == 'Blue':
            return color == 'blue'
        elif setting == 'Green or Blue':
            return color in ('green', 'blue')
        elif setting == 'Blue or Red':
            return color in ('blue', 'red')
        elif setting == 'Red or Green':
            return color in ('red', 'green')
        return False

    # ------------------------------------------------------------------
    # Trailing helpers
    # ------------------------------------------------------------------

    def _reset_trailing(self):
        self._tsl_armed = False
        self._tsl_price = 0.0
        self._ttp_armed = False
        self._ttp_price = 0.0
        self._ttp_active = False

    # ------------------------------------------------------------------
    # Order construction helpers
    # ------------------------------------------------------------------

    def _make_close_long_order(self, current_price: float, position: float,
                                current_time) -> Order:
        """Create a limit sell order to close an existing long position."""
        price = self.client.fit_price(current_price * (1.0 - self.slippage))
        size = self.client.fit_size(abs(position))
        return Order(
            client_id=self.get_client_id(),
            order_side=OrderType.ASK,
            price=price,
            size=size,
            timestamp=current_time,
            order_subtype='limit_taker',  # crosses the spread (price has slippage in the
                                          # direction of the trade) — would pay taker fee on OKX
            is_algo_order=False,
            index=0,
        )

    def _make_close_short_order(self, current_price: float, position: float,
                                 current_time) -> Order:
        """Create a limit buy order to close an existing short position."""
        price = self.client.fit_price(current_price * (1.0 + self.slippage))
        size = self.client.fit_size(abs(position))
        return Order(
            client_id=self.get_client_id(),
            order_side=OrderType.BID,
            price=price,
            size=size,
            timestamp=current_time,
            order_subtype='limit_taker',  # crosses the spread (price has slippage in the
                                          # direction of the trade) — would pay taker fee on OKX
            is_algo_order=False,
            index=0,
        )

    def _make_enter_long_order(self, current_price: float, order_size: float,
                                current_time) -> Order:
        price = self.client.fit_price(current_price * (1.0 + self.slippage))
        size = self.client.fit_size(order_size)
        return Order(
            client_id=self.get_client_id(),
            order_side=OrderType.BID,
            price=price,
            size=size,
            timestamp=current_time,
            order_subtype='limit_taker',  # crosses the spread (price has slippage in the
                                          # direction of the trade) — would pay taker fee on OKX
            is_algo_order=False,
            index=0,
        )

    def _make_sl_trigger(self, side: OrderType, trigger_px: float, size: float,
                         current_time) -> Order:
        """SL trigger: fires when price reaches trigger_px AGAINST the position.

        ASK (close long) — fires when price FALLS to trigger (trigger_above=False)
        BID (close short) — fires when price RISES to trigger (trigger_above=True)
        """
        trigger_above = (side == OrderType.BID)
        if side == OrderType.ASK:                 # close long: trigger when price drops
            order_price = self.client.fit_price(trigger_px * (1.0 - self.slippage))
        else:                                     # close short: trigger when price rises
            order_price = self.client.fit_price(trigger_px * (1.0 + self.slippage))
        return Order(
            client_id=self.get_client_id(),
            order_side=side,
            price=order_price,
            size=self.client.fit_size(size),
            timestamp=current_time,
            trigger_price=self.client.fit_price(trigger_px),
            trigger_above=trigger_above,
            order_subtype='sl_trigger',
            is_algo_order=True,
            index=0,
        )

    def _make_tp_trigger(self, side: OrderType, trigger_px: float, size: float,
                         current_time) -> Order:
        """TP trigger: fires when price reaches trigger_px IN FAVOUR of the position.

        ASK (close long) — fires when price RISES to trigger (trigger_above=True)
        BID (close short) — fires when price FALLS to trigger (trigger_above=False)
        """
        trigger_above = (side == OrderType.ASK)
        if side == OrderType.ASK:                 # close long, trigger above entry
            order_price = self.client.fit_price(trigger_px * (1.0 - self.slippage))
        else:                                     # close short, trigger below entry
            order_price = self.client.fit_price(trigger_px * (1.0 + self.slippage))
        return Order(
            client_id=self.get_client_id(),
            order_side=side,
            price=order_price,
            size=self.client.fit_size(size),
            timestamp=current_time,
            trigger_price=self.client.fit_price(trigger_px),
            trigger_above=trigger_above,
            order_subtype='tp_trigger',
            is_algo_order=True,
            index=0,
        )

    def _make_enter_short_order(self, current_price: float, order_size: float,
                                 current_time) -> Order:
        price = self.client.fit_price(current_price * (1.0 - self.slippage))
        size = self.client.fit_size(order_size)
        return Order(
            client_id=self.get_client_id(),
            order_side=OrderType.ASK,
            price=price,
            size=size,
            timestamp=current_time,
            order_subtype='limit_taker',  # crosses the spread (price has slippage in the
                                          # direction of the trade) — would pay taker fee on OKX
            is_algo_order=False,
            index=0,
        )

    # ------------------------------------------------------------------
    # Main interface
    # ------------------------------------------------------------------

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
                         trend_regime) -> tuple[list[Order], list[Order], bool]:
        """Generate directional orders based on FFT zero-cross signal."""

        bid_orders = []
        ask_orders = []

        # ------------------------------------------------------------------
        # Guard: bad balance
        # ------------------------------------------------------------------
        if balance <= 0 and self.base_balance <= 0:
            if self._debug:
                self.print(f"[FFT] EARLY EXIT: bad balance={balance} base_balance={self.base_balance}")
            return bid_orders, ask_orders, False

        # ------------------------------------------------------------------
        # Avg-entry tracking: reset when position goes flat
        # (entry capture happens at the point where entry orders are emitted)
        # ------------------------------------------------------------------
        if abs(position) <= self.min_size_treshold:
            # Position is flat: reset tracked entry and trailing state
            self._tracked_avg_entry = 0.0
            self._tsl_price = 0.0
            self._ttp_price = 0.0
            self._ttp_active = False
            self._pending_sl_order = None
            self._pending_tp_order = None

        # ------------------------------------------------------------------
        # Compute signal
        # ------------------------------------------------------------------
        sig = self._compute_signal(current_time)
        if sig is None:
            if self._debug:
                self.print(f"[FFT] warmup: not enough bars for FFT window={self._fft_n}")
            return bid_orders, ask_orders, False

        filtered: float = sig['filtered']
        prev_filtered: float | None = sig['prev_filtered']
        vma_color: str = sig['vma_color']
        aroon_lu: float = sig['aroon_long_upper']
        aroon_ll: float = sig['aroon_long_lower']
        aroon_su: float = sig['aroon_short_upper']
        aroon_sl: float = sig['aroon_short_lower']

        # Average entry price tracked by the strategy itself.
        # We update self._tracked_avg_entry on flat→in-position transitions.
        # Fall back to last_executed_order.price ONLY for the very first call
        # (e.g. simulator started with a non-zero start_position and we have no history).
        avg_entry = self._tracked_avg_entry
        if avg_entry == 0.0 and abs(position) > self.min_size_treshold:
            if last_executed_order is not None and hasattr(last_executed_order, 'price'):
                avg_entry = float(last_executed_order.price)
                self._tracked_avg_entry = avg_entry  # latch

        close_reason: str | None = None
        close_bid_order: Order | None = None
        close_ask_order: Order | None = None

        # ------------------------------------------------------------------
        # Position-management checks (only when carrying a position)
        # ------------------------------------------------------------------
        has_long = position > self.min_size_treshold
        has_short = position < -self.min_size_treshold

        if has_long or has_short:
            # ---- Trailing SL update ------------------------------------
            if has_long and self._use_tsl_long:
                stop_val = current_price * (1.0 - self._tsl_long_pct)
                self._tsl_price = max(self._tsl_price, stop_val) if self._tsl_price > 0 else stop_val
                if current_price <= self._tsl_price:
                    close_reason = 'TrailingSL'
                    close_ask_order = self._make_close_long_order(current_price, position, current_time)

            if has_short and self._use_tsl_short and close_reason is None:
                stop_val = current_price * (1.0 + self._tsl_short_pct)
                self._tsl_price = min(self._tsl_price, stop_val) if self._tsl_price > 0 else stop_val
                if current_price >= self._tsl_price:
                    close_reason = 'TrailingSL'
                    close_bid_order = self._make_close_short_order(current_price, position, current_time)

            # ---- Trailing TP update ------------------------------------
            if has_long and self._use_ttp_long and close_reason is None and avg_entry > 0:
                if current_price >= avg_entry * (1.0 + self._ttp_long_min_pct):
                    self._ttp_active = True
                stop_val = current_price * (1.0 - self._ttp_long_pct)
                self._ttp_price = max(self._ttp_price, stop_val) if self._ttp_price > 0 else stop_val
                if self._ttp_active and current_price <= self._ttp_price:
                    close_reason = 'TrailingTP'
                    close_ask_order = self._make_close_long_order(current_price, position, current_time)

            if has_short and self._use_ttp_short and close_reason is None and avg_entry > 0:
                if current_price <= avg_entry * (1.0 - self._ttp_short_min_pct):
                    self._ttp_active = True
                stop_val = current_price * (1.0 + self._ttp_short_pct)
                self._ttp_price = min(self._ttp_price, stop_val) if self._ttp_price > 0 else stop_val
                if self._ttp_active and current_price >= self._ttp_price:
                    close_reason = 'TrailingTP'
                    close_bid_order = self._make_close_short_order(current_price, position, current_time)

            # ---- Aroon cross exit --------------------------------------
            if has_long and self._aroon_use_long and close_reason is None:
                aroon_long_cross = (aroon_lu < self._aroon_upper_long_req and
                                    aroon_ll > self._aroon_lower_long_req)
                if aroon_long_cross:
                    close_reason = 'Aroon'
                    close_ask_order = self._make_close_long_order(current_price, position, current_time)

            if has_short and self._aroon_use_short and close_reason is None:
                aroon_short_cross = (aroon_su > self._aroon_upper_short_req and
                                     aroon_sl < self._aroon_lower_short_req)
                if aroon_short_cross:
                    close_reason = 'Aroon'
                    close_bid_order = self._make_close_short_order(current_price, position, current_time)

            # ---- VMA cancel --------------------------------------------
            if self._vma_use_stop_loss and close_reason is None:
                if has_long and self._allow_long:
                    if self._check_vma_rule('long', vma_color, self._vma_cancel_long):
                        close_reason = 'VMA'
                        close_ask_order = self._make_close_long_order(current_price, position, current_time)
                if has_short and self._allow_short and close_reason is None:
                    if self._check_vma_rule('short', vma_color, self._vma_cancel_short):
                        close_reason = 'VMA'
                        close_bid_order = self._make_close_short_order(current_price, position, current_time)

        # Emit close orders if any protective rule triggered
        if close_reason is not None:
            if close_ask_order is not None:
                ask_orders.append(close_ask_order)
            if close_bid_order is not None:
                bid_orders.append(close_bid_order)
            self._reset_trailing()
            self._pending_sl_order = None
            self._pending_tp_order = None
            if self._debug:
                direction = 'LONG' if close_ask_order else 'SHORT'
                self.print(f"[FFT] CLOSE {direction} by={close_reason} @{current_price:.2f} entry={avg_entry:.2f}")
            self._update_trade_params(current_price)
            self._prev_position = position
            return bid_orders, ask_orders, False

        # ------------------------------------------------------------------
        # Zero-cross detection
        # ------------------------------------------------------------------
        cross_up = False
        cross_down = False

        if prev_filtered is not None:
            cross_up = (prev_filtered <= 0.0 and filtered > 0.0)
            cross_down = (prev_filtered >= 0.0 and filtered < 0.0)

        if self._debug and (cross_up or cross_down):
            self.print(
                f"[FFT] {'CROSS_UP' if cross_up else 'CROSS_DOWN'} "
                f"filtered={filtered:.6f} prev={prev_filtered:.6f} "
                f"vma_color={vma_color} "
                f"aroon_up={aroon_lu:.1f} aroon_dn={aroon_ll:.1f}"
            )

        # ------------------------------------------------------------------
        # Size calculation
        # ------------------------------------------------------------------
        effective_balance = self.base_balance if self.base_balance > 0 else balance
        max_position_value = effective_balance * self.max_leverage
        if current_price > 0:
            order_size = self.client.fit_size(max_position_value / current_price)
        else:
            order_size = 0.0

        # ------------------------------------------------------------------
        # Entry logic on cross_up
        # ------------------------------------------------------------------
        if cross_up and not self._cross_consumed:
            passed_vma = True
            if self._vma_use:
                passed_vma = self._check_vma_rule('long', vma_color, self._vma_allow_long)

            if passed_vma:
                if self._allow_long:
                    # Close any existing short
                    if has_short:
                        close_ord = self._make_close_short_order(current_price, position, current_time)
                        bid_orders.append(close_ord)
                        self._reset_trailing()
                        self._pending_sl_order = None
                        self._pending_tp_order = None
                        self._cross_consumed = True
                        if self._debug:
                            self.print(f"[FFT] CLOSE SHORT (flip to long) @{current_price:.2f}")

                    # Enter long (only if size is sufficient and not already long)
                    if not has_long and order_size >= self.min_size:
                        enter_ord = self._make_enter_long_order(current_price, order_size, current_time)
                        bid_orders.append(enter_ord)
                        # Capture entry price for avg_entry tracking
                        self._tracked_avg_entry = current_price
                        self._cross_consumed = True
                        # Pre-emit algo-trigger SL/TP that fire on any intrabar tick.
                        if self._use_sl_long:
                            sl_px = current_price * (1.0 - self._sl_long_pct)
                            self._pending_sl_order = self._make_sl_trigger(
                                OrderType.ASK, sl_px, order_size, current_time)
                            ask_orders.append(self._pending_sl_order)
                        if self._use_tp_long:
                            tp_px = current_price * (1.0 + self._tp_long_pct)
                            self._pending_tp_order = self._make_tp_trigger(
                                OrderType.ASK, tp_px, order_size, current_time)
                            ask_orders.append(self._pending_tp_order)
                        if self._debug:
                            self.print(f"[FFT] ENTER LONG @{current_price:.2f} size={order_size:.6f} balance={balance:.2f}")
                    elif has_long:
                        self._cross_consumed = True
                else:
                    # allow_long disabled — only close short if open
                    if has_short:
                        close_ord = self._make_close_short_order(current_price, position, current_time)
                        bid_orders.append(close_ord)
                        self._reset_trailing()
                        self._pending_sl_order = None
                        self._pending_tp_order = None
                        if self._debug:
                            self.print(f"[FFT] CLOSE SHORT (vma filter blocked long entry) @{current_price:.2f}")
                    self._cross_consumed = True
            else:
                # VMA filter failed — close short if exists, no new long
                if has_short:
                    close_ord = self._make_close_short_order(current_price, position, current_time)
                    bid_orders.append(close_ord)
                    self._reset_trailing()
                    self._pending_sl_order = None
                    self._pending_tp_order = None
                    if self._debug:
                        self.print(f"[FFT] CLOSE SHORT (vma filter failed) @{current_price:.2f}")
                self._cross_consumed = True

        # ------------------------------------------------------------------
        # Entry logic on cross_down
        # ------------------------------------------------------------------
        elif cross_down and not self._cross_consumed:
            passed_vma = True
            if self._vma_use:
                passed_vma = self._check_vma_rule('short', vma_color, self._vma_allow_short)

            if passed_vma:
                if self._allow_short:
                    # Close any existing long
                    if has_long:
                        close_ord = self._make_close_long_order(current_price, position, current_time)
                        ask_orders.append(close_ord)
                        self._reset_trailing()
                        self._pending_sl_order = None
                        self._pending_tp_order = None
                        self._cross_consumed = True
                        if self._debug:
                            self.print(f"[FFT] CLOSE LONG (flip to short) @{current_price:.2f}")

                    # Enter short (only if size is sufficient and not already short)
                    if not has_short and order_size >= self.min_size:
                        enter_ord = self._make_enter_short_order(current_price, order_size, current_time)
                        ask_orders.append(enter_ord)
                        # Capture entry price for avg_entry tracking
                        self._tracked_avg_entry = current_price
                        self._cross_consumed = True
                        # Pre-emit algo-trigger SL/TP that fire on any intrabar tick.
                        if self._use_sl_short:
                            sl_px = current_price * (1.0 + self._sl_short_pct)
                            self._pending_sl_order = self._make_sl_trigger(
                                OrderType.BID, sl_px, order_size, current_time)
                            bid_orders.append(self._pending_sl_order)
                        if self._use_tp_short:
                            tp_px = current_price * (1.0 - self._tp_short_pct)
                            self._pending_tp_order = self._make_tp_trigger(
                                OrderType.BID, tp_px, order_size, current_time)
                            bid_orders.append(self._pending_tp_order)
                        if self._debug:
                            self.print(f"[FFT] ENTER SHORT @{current_price:.2f} size={order_size:.6f} balance={balance:.2f}")
                    elif has_short:
                        self._cross_consumed = True
                else:
                    if has_long:
                        close_ord = self._make_close_long_order(current_price, position, current_time)
                        ask_orders.append(close_ord)
                        self._reset_trailing()
                        self._pending_sl_order = None
                        self._pending_tp_order = None
                        if self._debug:
                            self.print(f"[FFT] CLOSE LONG (allow_short disabled) @{current_price:.2f}")
                    self._cross_consumed = True
            else:
                if has_long:
                    close_ord = self._make_close_long_order(current_price, position, current_time)
                    ask_orders.append(close_ord)
                    self._reset_trailing()
                    self._pending_sl_order = None
                    self._pending_tp_order = None
                    if self._debug:
                        self.print(f"[FFT] CLOSE LONG (vma filter failed) @{current_price:.2f}")
                self._cross_consumed = True

        # ------------------------------------------------------------------
        # Persist pending SL/TP triggers across every call. The simulator
        # replaces its bid_orders/ask_orders with what we return, so we must
        # include our triggers every time.
        # ------------------------------------------------------------------
        if self._pending_sl_order is not None and abs(position) > self.min_size_treshold:
            if self._pending_sl_order.order_side == OrderType.ASK:
                ask_orders.append(self._pending_sl_order)
            else:
                bid_orders.append(self._pending_sl_order)
        if self._pending_tp_order is not None and abs(position) > self.min_size_treshold:
            if self._pending_tp_order.order_side == OrderType.ASK:
                ask_orders.append(self._pending_tp_order)
            else:
                bid_orders.append(self._pending_tp_order)

        # ------------------------------------------------------------------
        # Populate trade_params and first_bid/ask prices
        # ------------------------------------------------------------------
        self._update_trade_params(current_price)
        if bid_orders:
            self.first_bid_price = bid_orders[0].price
        if ask_orders:
            self.first_ask_price = ask_orders[0].price

        self._prev_position = position

        return bid_orders, ask_orders, False

    # ------------------------------------------------------------------
    # trade_params helper
    # ------------------------------------------------------------------

    def _update_trade_params(self, current_price: float):
        self.trade_params = {
            'bid_spread': 0.0,
            'ask_spread': 0.0,
            'profit_spread': 0.0,
            'base_size': 0.0,
            'trend_strength': self._cached_filtered if self._cached_filtered is not None else 0.0,
            'max_position': 0.0,
            'params_changed': True,
        }
