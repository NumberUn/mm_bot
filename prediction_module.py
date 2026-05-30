from multiprocessing.reduction import DupFd
import numpy as np
import pandas as pd
from typing import List, Dict
import configparser
import sys
from core.enums import PredictionResult, indicators_windows, Candle, macd_weights, rsi_weights
from core.enums import volatility_score_weights, indicator_weights, macd_signal_ratio
import datetime
import inspect
import math
from core.telegram import Telegram, TG_Groups

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']

telegram = Telegram()


class InsufficientHistoryError(RuntimeError):
    """Raised when an indicator cannot be computed because the input series
    is too short. Per the no-silent-fallbacks policy, this MUST propagate —
    upstream (typically MMBot) decides to delay readiness or stop trading.
    """


class DegenerateMarketError(RuntimeError):
    """Raised when an indicator's inputs are mathematically degenerate
    (e.g. flat window for RSI) and there is no meaningful value to return.
    Same propagation policy as InsufficientHistoryError.
    """


class PredictionModule:
 
    def __init__(self, compute_data_df: dict[str, pd.DataFrame], tests: bool = False, extremes_calculator=None):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.debug = False
        self.timeframe = int(settings['SHORT_TIMEFRAME'])
        self.coin = settings['COIN']
        # Timeframe minutes per frame — used in _predict_single_candle to exclude
        # partially-built higher-timeframe candles from backtest slices (lookahead guard).
        self.frame_timeframes: dict[str, int] = {
            'short': int(settings['SHORT_TIMEFRAME']),
            'medium': int(settings['MEDIUM_TIMEFRAME']),
            'long': int(settings['LONG_TIMEFRAME']),
            'global': int(settings['GLOBAL_TIMEFRAME']),
        }
        self.indicators_windows = indicators_windows.copy()
        self.macd_weights = macd_weights
        self.rsi_weights = rsi_weights
        self.lookback_size = self.get_lookback_size_candles()
        self.extremes_calculator = extremes_calculator
        if tests:
            self.compute_data_df = compute_data_df
        else:
            self.compute_data_df = self.get_start_dataframe(compute_data_df, tests)
            if self.extremes_calculator:
                self.extremes = self._initialize_extremes()
        self.last_prediction = None
        self.prediction_history = []
        self.evaluation_history = []  # Store evaluation results
        self.volatility_thresholds = None  # Will be calculated from real data
        # Track last candle timestamp per frame (short/medium/long/global) for incremental updates.
        # Using a single shared last_index breaks multi-timeframe streaming updates.
        self.last_index_by_frame: dict[str, pd.Timestamp | None] = {}
        self.indicator_weights = indicator_weights
        self.volatility_score_weights = volatility_score_weights
        self.updates_num = 0
        # Diagnostic instrumentation (off by default — zero overhead unless enabled).
        # When True, calculate_volatility_score / calculate_trend_strength /
        # _calculate_macd_trend / _calculate_rsi_trend write per-frame pre-weight
        # component values into self.last_components for the most recent prediction.
        # Used by scripts/measure_components.py to analyze scale distributions.
        self.collect_components: bool = False
        self.last_components: dict = {}
        # Volume should usually act as *confirmation* (strength), not direction.
        # We implement it as a multiplier on the directional momentum core:
        #   momentum_with_volume = momentum_core * (1 + alpha * tanh(volume_activity))
        # Where volume_activity ~ (volume_ratio - 1) normalized to ~[-1, 1].
        self.volume_confirmation_alpha = float(settings['VOLUME_CONFIRMATION_ALPHA'])

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2026-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    @staticmethod
    def get_lookback_size_candles() -> int:
        windows = indicators_windows.copy()
        global_w = windows['global']
        global_timeframe = int(config['SETTINGS']['GLOBAL_TIMEFRAME'])
        short_timeframe = int(config['SETTINGS']['SHORT_TIMEFRAME'])
        lookback_size = (global_w * 5) * global_timeframe / short_timeframe
        return int(lookback_size)

    def get_start_dataframe(self, dataframe: dict[str, pd.DataFrame], tests: bool = False) -> dict[str, pd.DataFrame]:
        """Get candles and convert to pandas DataFrame with technical indicators"""

        if tests or dataframe == {}:
            return dataframe
        if self.debug:
            self.print(f"get_start_candles_dataframe: received {len(dataframe['short'])} candles")
        
        # Remove duplicates BEFORE filtering invalid timestamps
        # This ensures we don't have duplicate timestamps in the dataframe
        duplicates_before = dataframe['short'].index.duplicated().sum()
        if duplicates_before > 0:
            if self.debug:
                self.print(f"WARNING: Found {duplicates_before} duplicate timestamps, removing (keeping last)")
            dataframe['short'] = dataframe['short'][~dataframe['short'].index.duplicated(keep='last')]
        
        # Filter out invalid timestamps (NaT, 1970-01-01, or future dates)
        now = pd.Timestamp.now()
        min_valid_date = pd.Timestamp('2020-01-01')
        valid_mask = (
            dataframe['short'].index.notna() & 
            (dataframe['short'].index >= min_valid_date) & 
            (dataframe['short'].index <= now)
        )
        invalid_count = (~valid_mask).sum()
        if invalid_count > 0:
            if self.debug:
                self.print(f"WARNING: Filtering out {invalid_count} rows with invalid timestamps")
                invalid_samples = dataframe['short'][~valid_mask].head(5)
                self.print(f"  Sample invalid timestamps: {invalid_samples.index.tolist()}")
            dataframe['short'] = dataframe['short'][valid_mask]
        
        # Sort by timestamp to ensure oldest-first order (newest at the end)
        dataframe['short'] = dataframe['short'].sort_index()
        
        if self.debug:
            self.print(f"get_start_candles_dataframe: after filtering and sorting: {len(dataframe)} rows")
            if len(dataframe['short']) > 0:
                self.print(f"  First timestamp: {dataframe['short'].index[0]}, Last timestamp: {dataframe['short'].index[-1]}")
        
        # Add technical indicators
        for frame in dataframe.keys():
            self._add_technical_indicators(dataframe[frame], frame)
        
        if self.debug:
            self.print(f"get_start_candles_dataframe: after adding indicators: {len(dataframe)} rows")
        
        return dataframe
    
    def _add_technical_indicators(self, df: pd.DataFrame, dataframe_type: str = 'short'):
        """Add various technical indicators to the DataFrame"""
        window_size = self.indicators_windows[dataframe_type]
        window_short = window_size * 0.4
        # macd_signal_window is now derived from this frame's own window so the
        # signal-line responsiveness stays proportional across timeframes.
        macd_signal_window = max(2, int(round(window_size * macd_signal_ratio)))
        
        # Simple moving averages
        df['sma'] = df['close'].rolling(window=window_size).mean()
        # Exponential moving averages (use adjust=False for consistency with incremental updates)
        df['ema'] = df['close'].ewm(span=window_size, adjust=False).mean()
        df['ema_short'] = df['close'].ewm(span=window_short, adjust=False).mean()
        
        # MACD (using short/long EMAs) (Moving Average Convergence Divergence)
        df['macd'] = df['ema_short'] - df['ema']
        df['macd_signal'] = df['macd'].ewm(span=macd_signal_window, adjust=False).mean()
        df['macd_histogram'] = df['macd'] - df['macd_signal']
        
        # RSI (try both 10 and 20) - with better error handling
        delta = df['close'].diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=window_size).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=window_size).mean()
        rs = gain / loss  # Avoid division by zero
        df['rsi'] = 100 - (100 / (1 + rs))
        
        # Bollinger Bands
        # B5 fix: explicit min_periods=window_size + ddof=1 to match incremental
        # tail().std(ddof=0 if len<=1 else 1) at the edge-case where window has
        # fewer non-NaN observations. With min_periods=window_size, rolling
        # returns NaN until the window is full — identical to incremental
        # tail(<full window>).std(ddof=1).
        df['bb_middle'] = df['close'].rolling(window=window_size, min_periods=window_size).mean()
        bb_std = df['close'].rolling(window=window_size, min_periods=window_size).std(ddof=1)
        df['bb_upper'] = df['bb_middle'] + (bb_std * 2)
        df['bb_lower'] = df['bb_middle'] - (bb_std * 2)
        df['bb_width'] = (df['bb_upper'] - df['bb_lower']) / df['bb_middle']
        
        # ATR (window 30) - Fixed for oldest-first data
        high_low = df['high'] - df['low']
        # For oldest-first data, previous close is at index -1
        high_close = np.abs(df['high'] - df['close'].shift(1))  # Use shift(1) for oldest-first
        low_close = np.abs(df['low'] - df['close'].shift(1))    # Use shift(1) for oldest-first
        true_range = np.maximum(high_low, np.maximum(high_close, low_close))
        df['atr'] = true_range.rolling(window=window_size).mean()

        # Price volatility: rolling std of pct_change. Pre-computed here so that
        # calculate_volatility_score can take a current/avg ratio (mirroring
        # atr_ratio) instead of mixing a ~1.0-scale ATR ratio with a ~1e-4-scale
        # raw std. See component_analysis_2026-05-28.txt for the measured 100×–
        # 1000× scale imbalance the previous formula created.
        df['price_volatility'] = df['close'].pct_change().rolling(window=window_size).std()
        
        # Volume simple moving averages
        df['volume_sma'] = df['volume_usd'].rolling(window=window_size).mean()

        # Volume ratio (volume / sma)
        df['volume_ratio'] = df['volume_usd'] / df['volume_sma']

        # Price momentum - Fixed for oldest-first data
        # For oldest-first data, we need to get past price using shift(window)
        df['momentum'] = df['close'] - df['close'].shift(window_size)  # Use shift(window) for oldest-first
        df['roc'] = (df['close'] - df['close'].shift(window_size)) / df['close'].shift(window_size)
        
        # Support and Resistance levels (use 20 for short-term context)
        df['support'] = df['low'].rolling(window=window_size).min()
        df['resistance'] = df['high'].rolling(window=window_size).max()

        # ---- Parkinson volatility (high-low range estimator) ----
        log_hl = np.log(df['high'] / df['low'])
        df['parkinson_vol'] = np.sqrt(
            (1.0 / (4.0 * window_size * np.log(2))) *
            (log_hl ** 2).rolling(window=window_size).sum()
        )

        # ---- Yang-Zhang volatility (OHLC estimator) ----
        log_oc = np.log(df['open'] / df['close'].shift(1))   # overnight return
        log_co = np.log(df['close'] / df['open'])             # open-to-close
        log_ho = np.log(df['high'] / df['open'])
        log_lo = np.log(df['low'] / df['open'])
        log_hc = np.log(df['high'] / df['close'])
        log_lc = np.log(df['low'] / df['close'])

        sigma_overnight = log_oc.rolling(window=window_size).var()
        sigma_close = log_co.rolling(window=window_size).var()
        rogers_satchell = (log_ho * log_hc + log_lo * log_lc).rolling(window=window_size).mean()
        k_yz = 0.34 / (1.34 + (window_size + 1) / max(window_size - 1, 1))
        df['yang_zhang_vol'] = np.sqrt(
            sigma_overnight + k_yz * sigma_close + (1.0 - k_yz) * rogers_satchell
        )

        # ---- Wiener process noise (random walk benchmark) ----
        # Deterministically zero. Originally a random-walk benchmark with
        # seed=42 in batch and seed=42+len(df) in incremental, plus a
        # rolling-sum vs single-draw structural difference. Audit (2026-05-21
        # compliance) found wiener_noise is NEVER consumed by any strategy —
        # only declared in core/enums.PredictionResult and computed here.
        # Zeroing it removes a known non-comparable field from local-vs-live
        # diffs without changing any trading behavior.
        df['wiener_noise'] = 0.0

        # ---- POC / VAH / VAL (Volume Profile) ----
        num_bins = 50
        poc_arr = np.full(len(df), np.nan)
        vah_arr = np.full(len(df), np.nan)
        val_arr = np.full(len(df), np.nan)
        value_area_pct = 0.70

        # B1 fix: include current bar to match incremental (line ~495).
        # Was: range(window_size, len(df)) + iloc[i - window_size:i]  -> exclusive
        # Now: range(window_size - 1, len(df)) + iloc[i - window_size + 1:i + 1]  -> inclusive
        for i in range(window_size - 1, len(df)):
            sl = df.iloc[i - window_size + 1:i + 1]
            price_min = float(sl['low'].min())
            price_max = float(sl['high'].max())
            if price_min >= price_max:
                poc_arr[i] = (price_min + price_max) / 2.0
                vah_arr[i] = price_max
                val_arr[i] = price_min
                continue
            bin_edges = np.linspace(price_min, price_max, num_bins + 1)
            typical = (sl['high'].values + sl['low'].values + sl['close'].values) / 3.0
            # Use volume_usd (quote-currency volume) instead of volume_coin.
            # 2026-05-24 experiment 2 (scripts/experiment2_volume_diff.py)
            # confirmed:
            #   - volume_usd is identical across all three data sources
            #     (prod rolling CSV, master OKX fetch, REST history-candles).
            #   - volume_coin is split-format: 80.7% of master CSV is in
            #     contracts (raw row[5] from REST), 19.3% in BTC (sz/ctVal
            #     normalised). Building POC on volume_coin therefore drifts
            #     between live and local sim whenever the source mixture
            #     differs. volume_usd is structurally invariant to that.
            # POC/VAH/VAL on USD-weighted volume profile is also more
            # economically meaningful (notional liquidity at price level).
            vols = sl['volume_usd'].values.astype(float)
            bin_idx = np.clip(np.digitize(typical, bin_edges) - 1, 0, num_bins - 1)
            profile = np.zeros(num_bins)
            np.add.at(profile, bin_idx, vols)
            total_vol = profile.sum()
            if total_vol == 0:
                poc_arr[i] = (price_min + price_max) / 2.0
                vah_arr[i] = price_max
                val_arr[i] = price_min
                continue
            poc_bin = int(np.argmax(profile))
            poc_arr[i] = (bin_edges[poc_bin] + bin_edges[poc_bin + 1]) / 2.0
            # Value Area expansion
            target_vol = total_vol * value_area_pct
            va_vol = profile[poc_bin]
            upper_i, lower_i = poc_bin, poc_bin
            while va_vol < target_vol:
                up_avail = profile[upper_i + 1] if upper_i + 1 < num_bins else 0.0
                lo_avail = profile[lower_i - 1] if lower_i - 1 >= 0 else 0.0
                if up_avail >= lo_avail and upper_i + 1 < num_bins:
                    upper_i += 1
                    va_vol += profile[upper_i]
                elif lower_i - 1 >= 0:
                    lower_i -= 1
                    va_vol += profile[lower_i]
                else:
                    break
            vah_arr[i] = bin_edges[upper_i + 1]
            val_arr[i] = bin_edges[lower_i]

        df['poc'] = poc_arr
        df['vah'] = vah_arr
        df['val'] = val_arr

        # ---- CHoCH (Change of Character) ----
        # B4 fix: unify with incremental semantics (line ~539). Incremental
        # at each call uses ONLY past data:
        #   recent_h = df['high'].iloc[-(2*swing_len+1):]
        #   choch=1 if current_close > recent_h.max() else (-1 if < recent_l.min() else 0)
        # Previous batch implementation used `rolling(center=True)` which
        # peeks into future bars by swing_len — true lookahead bias and a
        # source of cache/live mismatch.
        swing_len = max(2, window_size // 4)
        full_swing_window = 2 * swing_len + 1
        high_vals = df['high'].values
        low_vals = df['low'].values
        close_vals = df['close'].values
        choch_arr = np.zeros(len(df))
        for i in range(full_swing_window - 1, len(df)):
            j0 = i - full_swing_window + 1
            sh_val = float(np.max(high_vals[j0:i + 1]))
            sl_val = float(np.min(low_vals[j0:i + 1]))
            cc = float(close_vals[i])
            if cc > sh_val:
                choch_arr[i] = 1.0
            elif cc < sl_val:
                choch_arr[i] = -1.0
        df['choch'] = choch_arr

        # ---- Support / Resistance Touches ----
        atr_series = df['atr']
        tolerance = atr_series * 0.3
        support_series = df['support']
        resistance_series = df['resistance']

        # B2 fix: unify touches algorithm with incremental (line ~557).
        # Incremental counts: how many bars in last `window_size` had their low
        # within `tol` of the CURRENT scalar support (sup_val=indicators['support']).
        # Batch previously did per-row support vs per-row low — semantically
        # different. Now we vectorize the incremental semantics:
        # at each row i, count bars in [i-window+1, i] where |low_j - support_i|
        # <= tolerance_i.
        low_vals = df['low'].values
        high_vals = df['high'].values
        sup_vals = support_series.values
        res_vals = resistance_series.values
        tol_vals = tolerance.values
        n = len(df)
        sup_touches_arr = np.full(n, np.nan)
        res_touches_arr = np.full(n, np.nan)
        for i in range(window_size - 1, n):
            sup_i = sup_vals[i]
            res_i = res_vals[i]
            tol_i = tol_vals[i]
            if np.isnan(sup_i) or np.isnan(res_i) or np.isnan(tol_i):
                continue
            j0 = i - window_size + 1
            sl_low = low_vals[j0:i + 1]
            sl_high = high_vals[j0:i + 1]
            sup_touches_arr[i] = float(np.sum(np.abs(sl_low - sup_i) <= tol_i))
            res_touches_arr[i] = float(np.sum(np.abs(sl_high - res_i) <= tol_i))
        df['support_touches'] = sup_touches_arr
        df['resistance_touches'] = res_touches_arr

        # df = df.dropna()
        self.print(f"All indicators added to dataframe")
        return df
    
    def _update_indicators_for_last_row(self, dataframe_type: str = 'short'):
        """Update technical indicators only for the latest candle"""
        # compute_data_df is a dict-of-dataframes in live/backtest mode.
        df = self.compute_data_df[dataframe_type]
        if df is None or df.empty:
            self.print(f"DataFrame {dataframe_type} is empty")
            return
        last_idx = df.index[-1]

        window_size = self.indicators_windows[dataframe_type]
        short_window = window_size * 0.4
        macd_signal_window = max(2, int(round(window_size * macd_signal_ratio)))

        close_series = df['close']
        high_series = df['high']
        low_series = df['low']
        volume_usd_series = df['volume_usd']

        def tail(series: pd.Series, window: int) -> pd.Series:
            window = min(window, len(series))
            return series.iloc[-window:]

        def compute_sma(window: int) -> float:
            return tail(close_series, window).mean()

        def compute_rsi(window: int) -> float:
            # STRICT: refuse to fabricate RSI when input is degenerate.
            # Past silent fallbacks (50.0 on empty deltas, 100/50/0 on
            # avg_loss==0 / avg_gain==0) gave the appearance of a finite
            # RSI even when the data was insufficient or flat — masking
            # upstream warmup bugs. See memory: feedback_no_silent_fallbacks.
            if len(close_series) < window + 1:
                raise InsufficientHistoryError(
                    f"compute_rsi: need {window + 1} close samples, got {len(close_series)}"
                )
            recent_prices = close_series.iloc[-(window + 1):]
            deltas = recent_prices.diff().dropna()
            if deltas.empty:
                raise InsufficientHistoryError(
                    f"compute_rsi: empty deltas after diff (recent_prices={recent_prices.tolist()})"
                )
            gains = deltas.clip(lower=0)
            losses = -deltas.clip(upper=0)
            avg_gain = gains.tail(window).mean()
            avg_loss = losses.tail(window).mean()
            if avg_loss == 0 and avg_gain == 0:
                # Truly flat window — no directional information. Refuse
                # to invent an RSI value; callers must decide if this bar
                # is tradeable.
                raise DegenerateMarketError(
                    f"compute_rsi: flat window — avg_gain=avg_loss=0 over {window} bars"
                )
            if avg_loss == 0:
                # All-positive movement → RSI definitionally 100. This is
                # the legitimate definition, NOT a fallback.
                return 100.0
            rs = avg_gain / avg_loss
            return 100 - (100 / (1 + rs))

        def compute_bb(window: int):
            # STRICT: BB requires a full window. Returning NaN width or
            # partial bands silently lets downstream consume garbage.
            if len(close_series) < window:
                raise InsufficientHistoryError(
                    f"compute_bb: need {window} close samples, got {len(close_series)}"
                )
            window_series = close_series.iloc[-window:]
            middle = window_series.mean()
            std = window_series.std(ddof=1)
            upper = middle + (std * 2)
            lower = middle - (std * 2)
            if not (pd.notna(middle) and middle != 0):
                raise DegenerateMarketError(
                    f"compute_bb: degenerate middle={middle} over {window} bars"
                )
            width = (upper - lower) / middle
            return middle, upper, lower, width

        def compute_atr(window: int) -> float:
            if len(df) < window + 1:
                raise InsufficientHistoryError(
                    f"compute_atr: need {window + 1} rows for ATR{window}, got {len(df)}"
                )
            recent = df[['high', 'low', 'close']].iloc[-(window + 1):]
            high_low = recent['high'] - recent['low']
            prev_close = recent['close'].shift(1)
            high_close = (recent['high'] - prev_close).abs()
            low_close = (recent['low'] - prev_close).abs()
            true_range = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
            return true_range.tail(window).mean()

        def compute_volume_sma(window: int) -> float:
            if len(volume_usd_series) < window:
                raise InsufficientHistoryError(
                    f"compute_volume_sma: need {window} samples, got {len(volume_usd_series)}"
                )
            return volume_usd_series.iloc[-window:].mean()

        def compute_momentum(window: int):
            if len(close_series) <= window:
                raise InsufficientHistoryError(
                    f"compute_momentum: need > {window} samples, got {len(close_series)}"
                )
            past_price = close_series.iloc[-(window + 1)]
            if pd.isna(past_price):
                raise InsufficientHistoryError(
                    f"compute_momentum: past_price at -{window+1} is NaN — upstream gap"
                )
            if past_price == 0:
                raise DegenerateMarketError(
                    "compute_momentum: past_price is zero — cannot compute ROC"
                )
            momentum = close_series.iloc[-1] - past_price
            roc = momentum / past_price
            return momentum, roc

        indicators = {}

        # Simple moving averages
        indicators['sma'] = compute_sma(window_size)
        # Exponential moving averages - using manual recursive method to maintain infinite history
        # This avoids "resetting" the EMA when the dataframe is trimmed (truncating early history)
        
        # Get previous EMA values (from the second to last row, which was the last row before this update)
        # If dataframe was trimmed, this row still exists as long as max_rows >= 2
        # STRICT: previous EMA values MUST be finite. If they are NaN, the
        # batch warmup (_add_technical_indicators) didn't run or was
        # corrupted — that's a fatal upstream bug, not something to paper
        # over by reseeding from ewm() and pretending nothing happened.
        # The silent ewm() fallback was the exact mechanism that produced
        # 27 NULL trend_strength_short rows in prod pred_cache (broken
        # MACD signal cascaded into trend_strength).
        if len(df) <= 1:
            raise InsufficientHistoryError(
                "_update_indicators_for_last_row: need at least 2 rows for recursive EMA; "
                "warmup via _add_technical_indicators must run first"
            )
        prev_row = df.iloc[-2]
        prev_ema = prev_row.get('ema', np.nan)
        prev_ema_short = prev_row.get('ema_short', np.nan)
        prev_macd_signal = prev_row.get('macd_signal', np.nan)
        if pd.isna(prev_ema) or pd.isna(prev_ema_short) or pd.isna(prev_macd_signal):
            raise InsufficientHistoryError(
                f"_update_indicators_for_last_row: prev EMA state contains NaN "
                f"(prev_ema={prev_ema}, prev_ema_short={prev_ema_short}, "
                f"prev_macd_signal={prev_macd_signal}) — batch warmup did not complete"
            )

        current_price = close_series.iloc[-1]

        def calculate_recursive_ema(current_val, prev_ema_val, span):
            # prev_ema_val is guaranteed finite by the upstream check above;
            # if you reach here with NaN, that's a logic bug, not a runtime
            # condition to absorb.
            alpha = 2.0 / (span + 1.0)
            return (current_val * alpha) + (prev_ema_val * (1.0 - alpha))

        indicators['ema_short'] = calculate_recursive_ema(current_price, prev_ema_short, short_window)
        indicators['ema'] = calculate_recursive_ema(current_price, prev_ema, window_size)
        # MACD and signal
        macd_value = indicators['ema_short'] - indicators['ema']
        indicators['macd'] = macd_value
        # Calculate MACD signal recursively
        # Note: MACD signal is EMA of MACD line.
        indicators['macd_signal'] = calculate_recursive_ema(macd_value, prev_macd_signal, macd_signal_window)
        indicators['macd_histogram'] = macd_value - indicators['macd_signal']
        # RSI values
        indicators['rsi'] = compute_rsi(window_size)
        # Bollinger Bands
        bb_middle, bb_upper, bb_lower, bb_width = compute_bb(window_size)
        indicators.update({
            'bb_middle': bb_middle,
            'bb_upper': bb_upper,
            'bb_lower': bb_lower,
            'bb_width': bb_width,
        })
        # ATR values
        indicators['atr'] = compute_atr(window_size)
        # Rolling std of pct_change (mirrors batch path's df['price_volatility']).
        # Strict: need window_size+1 closes to get `window_size` non-NaN returns.
        # No silent fallback — calculate_volatility_score will use this for
        # current/avg ratio against the rolling-mean baseline.
        if len(close_series) < window_size + 1:
            raise InsufficientHistoryError(
                f"price_volatility: need {window_size + 1} closes, got {len(close_series)}"
            )
        recent_returns = close_series.iloc[-(window_size + 1):].pct_change().dropna()
        indicators['price_volatility'] = float(recent_returns.std(ddof=1))
        # Volume averages and ratios
        volume_sma = compute_volume_sma(window_size)
        indicators['volume_sma'] = volume_sma
        if volume_usd_series.empty:
            raise InsufficientHistoryError("volume_usd_series is empty")
        latest_volume = volume_usd_series.iloc[-1]
        if not (pd.notna(volume_sma) and volume_sma != 0):
            raise DegenerateMarketError(
                f"volume_ratio: volume_sma={volume_sma} — cannot compute ratio"
            )
        indicators['volume_ratio'] = latest_volume / volume_sma
        # Momentum and rate of change
        momentum, roc = compute_momentum(window_size)
        indicators['momentum'] = momentum
        indicators['roc'] = roc
        # Support and resistance
        if len(low_series) < window_size or len(high_series) < window_size:
            raise InsufficientHistoryError(
                f"support/resistance: need {window_size} bars, "
                f"got low={len(low_series)} high={len(high_series)}"
            )
        indicators['support'] = low_series.iloc[-window_size:].min()
        indicators['resistance'] = high_series.iloc[-window_size:].max()

        # ---- Parkinson volatility (high-low range estimator) ----
        if len(df) < window_size:
            raise InsufficientHistoryError(
                f"parkinson_vol: need {window_size} bars, got {len(df)}"
            )
        recent = df.iloc[-window_size:]
        log_hl = np.log(recent['high'] / recent['low'])
        indicators['parkinson_vol'] = float(np.sqrt(
            (1.0 / (4.0 * window_size * np.log(2))) * (log_hl ** 2).sum()
        ))

        # ---- Yang-Zhang volatility (OHLC estimator) ----
        if len(df) < window_size + 1:
            raise InsufficientHistoryError(
                f"yang_zhang_vol: need {window_size + 1} bars, got {len(df)}"
            )
        recent = df.iloc[-(window_size + 1):]
        log_oc = np.log(recent['open'].iloc[1:] / recent['close'].iloc[:-1].values)
        log_co = np.log(recent['close'].iloc[1:] / recent['open'].iloc[1:].values)
        log_ho = np.log(recent['high'].iloc[1:] / recent['open'].iloc[1:].values)
        log_lo = np.log(recent['low'].iloc[1:] / recent['open'].iloc[1:].values)
        log_hc = np.log(recent['high'].iloc[1:] / recent['close'].iloc[1:].values)
        log_lc = np.log(recent['low'].iloc[1:] / recent['close'].iloc[1:].values)
        sigma_overnight = float(log_oc.var())
        sigma_close_val = float(log_co.var())
        rogers_satchell = float((log_ho * log_hc + log_lo * log_lc).mean())
        k_yz = 0.34 / (1.34 + (window_size + 1) / max(window_size - 1, 1))
        yz_val = sigma_overnight + k_yz * sigma_close_val + (1.0 - k_yz) * rogers_satchell
        indicators['yang_zhang_vol'] = float(np.sqrt(max(yz_val, 0.0)))

        # ---- Wiener process noise (random walk benchmark) ----
        # Deterministically zero — matches batch (line ~213) after 2026-05-21
        # compliance audit. wiener_noise is never consumed by any strategy
        # (verified via grep across the repo); making it deterministic 0
        # eliminates the last known batch-vs-incremental non-comparable field.
        indicators['wiener_noise'] = 0.0

        # ---- POC / VAH / VAL (Volume Profile) ----
        if len(df) >= window_size:
            sl = df.iloc[-window_size:]
            price_min = float(sl['low'].min())
            price_max = float(sl['high'].max())
            num_bins = 50
            if price_min < price_max:
                bin_edges = np.linspace(price_min, price_max, num_bins + 1)
                typical = (sl['high'].values + sl['low'].values + sl['close'].values) / 3.0
                # Use volume_usd — see batch path above for rationale
                # (experiment 2 confirmed volume_coin is split-format
                # between sources, volume_usd is invariant).
                vols = sl['volume_usd'].values.astype(float)
                bin_idx = np.clip(np.digitize(typical, bin_edges) - 1, 0, num_bins - 1)
                profile = np.zeros(num_bins)
                np.add.at(profile, bin_idx, vols)
                total_vol = profile.sum()
                if total_vol > 0:
                    poc_bin = int(np.argmax(profile))
                    indicators['poc'] = float((bin_edges[poc_bin] + bin_edges[poc_bin + 1]) / 2.0)
                    target_vol = total_vol * 0.70
                    va_vol = profile[poc_bin]
                    upper_i, lower_i = poc_bin, poc_bin
                    while va_vol < target_vol:
                        up_avail = profile[upper_i + 1] if upper_i + 1 < num_bins else 0.0
                        lo_avail = profile[lower_i - 1] if lower_i - 1 >= 0 else 0.0
                        if up_avail >= lo_avail and upper_i + 1 < num_bins:
                            upper_i += 1
                            va_vol += profile[upper_i]
                        elif lower_i - 1 >= 0:
                            lower_i -= 1
                            va_vol += profile[lower_i]
                        else:
                            break
                    indicators['vah'] = float(bin_edges[upper_i + 1])
                    indicators['val'] = float(bin_edges[lower_i])
                else:
                    indicators['poc'] = (price_min + price_max) / 2.0
                    indicators['vah'] = price_max
                    indicators['val'] = price_min
            else:
                indicators['poc'] = price_min
                indicators['vah'] = price_max
                indicators['val'] = price_min
        else:
            indicators['poc'] = np.nan
            indicators['vah'] = np.nan
            indicators['val'] = np.nan

        # ---- CHoCH (Change of Character) ----
        swing_len = max(2, window_size // 4)
        if len(df) >= 2 * swing_len + 1:
            recent_h = df['high'].iloc[-(2 * swing_len + 1):]
            recent_l = df['low'].iloc[-(2 * swing_len + 1):]
            swing_high_val = recent_h.max()
            swing_low_val = recent_l.min()
            current_close = float(close_series.iloc[-1])
            if current_close > swing_high_val:
                indicators['choch'] = 1.0
            elif current_close < swing_low_val:
                indicators['choch'] = -1.0
            else:
                indicators['choch'] = 0.0
        else:
            indicators['choch'] = 0.0

        # ---- Support / Resistance Touches ----
        if len(df) >= window_size and 'atr' in df.columns:
            recent_df = df.iloc[-window_size:]
            atr_val = indicators.get('atr', float(recent_df['atr'].iloc[-1]) if 'atr' in recent_df.columns else np.nan)
            if pd.notna(atr_val):
                tol = atr_val * 0.3
                sup_val = indicators['support']
                res_val = indicators['resistance']
                support_touch_count = float((np.abs(recent_df['low'] - sup_val) <= tol).sum())
                resistance_touch_count = float((np.abs(recent_df['high'] - res_val) <= tol).sum())
                indicators['support_touches'] = support_touch_count
                indicators['resistance_touches'] = resistance_touch_count
            else:
                indicators['support_touches'] = np.nan
                indicators['resistance_touches'] = np.nan
        else:
            indicators['support_touches'] = np.nan
            indicators['resistance_touches'] = np.nan

        for column, value in indicators.items():
            df.at[last_idx, column] = value

    def _initialize_extremes(self):
        """Initialize market extremes for normalization"""
        # Check if extremes are already set (e.g., passed from parent process)
        if self.extremes_calculator.extremes:
            self.print(f"Loaded existing extremes from calculator ({len(self.extremes_calculator.extremes)} groups)")
            return
        # Anchor the extremes window at 00:00 of the last full day, matching the
        # local cache precompute (compute_predictions masks `index <= first_day_ts`
        # at each day boundary — trade_simulator.py:2679). Prod previously computed
        # extremes over compute_data_df up to the restart MOMENT, so today's
        # partial-day candles entered the per-TF extremes window and shifted the
        # percentile baselines that normalize trend_strength relative to the local
        # cache. Excluding today aligns the per-TF window (e.g. global = exactly
        # 45d ending at 00:00) with the local precompute.
        _day_anchor = pd.Timestamp.now(tz='UTC').tz_localize(None).normalize()
        _extremes_input = {
            frame: df[df.index <= _day_anchor]
            for frame, df in self.compute_data_df.items()
        }
        extremes = self.extremes_calculator.fetch_and_calculate_extremes(_extremes_input)
        # === Optional diagnostic: dump extremes to JSON. Toggle via env
        # EXTREMES_DUMP_PATH=<path>. Used to compare prod vs local-compliance
        # initialisation snapshots when investigating trend_strength_global
        # constant bias hypothesis (extremes computed on different init-time
        # snapshots of compute_data_df). Safe by design — only writes when
        # env var is set, never raises into the bot. Remove this block once
        # the investigation is closed.
        try:
            import os, json
            _dump_path = os.environ.get('EXTREMES_DUMP_PATH')
            if _dump_path and extremes is not None:
                _dir = os.path.dirname(_dump_path)
                if _dir:
                    os.makedirs(_dir, exist_ok=True)
                with open(_dump_path, 'w') as _f:
                    json.dump(extremes, _f, indent=2, default=float)
                self.print(f"[EXTREMES_DUMP] wrote {len(extremes)} groups to {_dump_path}")
        except Exception as _e:
            self.print(f"[EXTREMES_DUMP] failed: {_e!r}")
        return extremes

    def _normalize_timestamp(self, timestamp) -> pd.Timestamp:
        if isinstance(timestamp, (pd.Timestamp, datetime.datetime)):
            return pd.to_datetime(timestamp, errors='coerce')
        else:
            ts_num = pd.to_numeric(timestamp, errors='coerce')
            probe = float(ts_num.iloc[0]) if hasattr(ts_num, 'iloc') else float(ts_num)
            # Infer unit by magnitude: ns ~1e18, ms ~1e12, s ~1e9
            if probe > 1e16:
                unit = 'ns'
            elif probe > 1e11:
                unit = 'ms'
            else:
                unit = 's'
            return pd.to_datetime(ts_num, unit=unit, errors='coerce')

    def extend_dataframe_with_candle(self, new_candle: Candle, frame: str = 'short',
                                       bot=None, **kwargs) -> pd.DataFrame:
        """Extend the DataFrame with a new candle and calculate indicators efficiently.

        Note: `bot` is accepted for caller compatibility (clients/okx.py passes
        `bot=self.bot` since commit 1bdf0695) but is currently unused in the
        function body. `**kwargs` is a defensive catch for any future caller-
        added kwargs that drift ahead of this signature — keeps live trading
        unblocked even if callers and this function get out of sync again.
        """
        # Convert new candle to DataFrame row
        new_row = pd.DataFrame([{
            'timestamp': self._normalize_timestamp(new_candle.timestamp),
            'open': float(new_candle.open),
            'high': float(new_candle.high),
            'low': float(new_candle.low),
            'close': float(new_candle.close),
            'volume_coin': float(new_candle.volume_coin),
            'volume_usd': float(new_candle.volume_usd)
        }])
        if pd.isna(new_row['timestamp'].iloc[0]):
            # STRICT: invalid candle timestamp = upstream WS bug, do NOT
            # silently keep stale dataframe and pretend nothing happened.
            message = (
                f"FATAL: candle with invalid/NaT timestamp on frame={frame!r}: "
                f"{new_candle.timestamp!r}. OHLC=({new_candle.open}/{new_candle.high}/"
                f"{new_candle.low}/{new_candle.close}), vol_coin={new_candle.volume_coin}, "
                f"vol_usd={new_candle.volume_usd}"
            )
            self.print(message)
            try:
                telegram.send_message(message, TG_Groups.Alerts)
            except Exception:
                pass
            raise ValueError(message)
        
        new_row.set_index('timestamp', inplace=True)

        # Expected interval is based on the frame's timeframe (in minutes). For seconds-frame, use 1s.
        def _expected_interval_seconds(frame_name: str) -> int:
            if frame_name == 'second':
                return 1
            key = f"{frame_name.upper()}_TIMEFRAME"
            try:
                minutes = int(settings[key])
            except Exception:
                minutes = int(settings['SHORT_TIMEFRAME'])
            return int(minutes * 60)

        expected_seconds = _expected_interval_seconds(frame)
        last_index = self.last_index_by_frame.get(frame)
        
        if self.compute_data_df[frame].empty:
            self.compute_data_df[frame] = pd.concat([self.compute_data_df[frame], new_row], copy=False)
        else:
            new_index = new_row.index[0]
            # Normalize both sides to tz-naive UTC to avoid silent equality failures caused
            # by tz-aware (historical load) vs tz-naive (live WebSocket) timestamp mismatches.
            new_index_naive = new_index.tz_localize(None) if hasattr(new_index, 'tz') and new_index.tz is not None else new_index
            if last_index is None:
                last_index = self.compute_data_df[frame].index[-1]
            last_index_naive = last_index.tz_localize(None) if hasattr(last_index, 'tz') and last_index.tz is not None else last_index

            delta_seconds = (new_index_naive - last_index_naive).total_seconds()

            if delta_seconds == 0:
                # Same-timestamp update (e.g. OKX live candle refinement before close)
                self.compute_data_df[frame].loc[last_index, new_row.columns] = new_row.iloc[0]
            elif delta_seconds == -expected_seconds and new_index_naive in self.compute_data_df[frame].index:
                # OKX late revision: final confirmed close for the candle one step behind current
                # (arrives after the next candle was already appended). Apply OHLC in-place, then
                # refresh the current last row's derived indicators so they pick up the corrected close.
                self.compute_data_df[frame].loc[new_index, new_row.columns] = new_row.iloc[0]
                self._update_indicators_for_last_row(frame)
                return self.compute_data_df[frame]
            elif delta_seconds != expected_seconds:
                # STRICT: non-monotonic / gap timestamp = upstream WS gap.
                # Silently skipping the candle leaves indicators stale and
                # downstream predictions wrong; raise so reconnect logic /
                # bot supervisor can react.
                msg = (
                    f"FATAL: non-monotonic candle timestamp {new_index} "
                    f"(last index {last_index}, expected step {expected_seconds}s) "
                    f"for frame='{frame}'"
                )
                self.print(msg)
                try:
                    telegram.send_message(msg, TG_Groups.Alerts)
                except Exception:
                    pass
                raise ValueError(msg)
            else:
                # Append new candle
                self.compute_data_df[frame] = pd.concat([self.compute_data_df[frame], new_row], copy=False)
            last_index = new_index
        self.compute_data_df[frame] = self.compute_data_df[frame][~self.compute_data_df[frame].index.duplicated(keep='last')]
        self.compute_data_df[frame] = self.compute_data_df[frame].sort_index()
        last_index = self.compute_data_df[frame].index[-1]
        self.last_index_by_frame[frame] = last_index
        self._update_indicators_for_last_row(frame)
        return self.compute_data_df[frame]
    
    def predict(self, candle: Candle = None) -> PredictionResult:
        """
        Main prediction method with two modes:
        1. "latest" - makes prediction only for the last candle (efficient for real-time)
        2. "backtest" - makes predictions for each row (useful for backtesting)
        """
        # Use current DataFrame if no new candles provided
        if candle:
            result = self._predict_single_candle(len(self.compute_data_df['short']) - 1)
            return result
        else:
            # Mode 2: Predict for each row (for backtesting)
            return self._predict_all_candles(self.compute_data_df)
  
    def _predict_all_candles(self, df: dict[str, pd.DataFrame]) -> List[PredictionResult]:
        """Make predictions for each historical candle (for backtesting)"""
        predictions = []
        min_candles_needed = self.lookback_size  # 360 candles (includes acceleration calculation)
        
        # First, calculate indicators for the entire DataFrame
        for frame in df.keys():
            self._add_technical_indicators(df[frame], frame)
        
        # Then iterate through each candle and make predictions
        # Start from min_candles_needed to have enough data for indicators
        # End at len(df)-1 to avoid predicting the last candle (which would use future data)
        if len(df) < min_candles_needed:
            if self.debug:
                self.print(f"Not enough data for predictions: {len(df)} < {min_candles_needed}")
            return predictions
            
        if self.debug:
            self.print(f"Making predictions from candle {min_candles_needed} to {len(df)-1} (skipping first {min_candles_needed} candles)")
            
        for i in range(min_candles_needed, len(df)):
            # Make prediction for this candle using data up to this point
            prediction = self._predict_single_candle(i)
            predictions.append(prediction)
                
        return predictions
    
    def _predict_single_candle(self, candle_index: int) -> PredictionResult:
        """Make prediction for a specific candle using historical data up to that point"""
        if candle_index >= len(self.compute_data_df['short']):
            raise ValueError(f"Invalid candle_index: {candle_index} >= {len(self.compute_data_df)}")
        
        if candle_index < self.lookback_size:
            raise ValueError(f"Not enough historical data: candle_index {candle_index} < required {self.lookback_size}")
        
        # Calculate the slice to get the correct historical window
        # We need lookback_size candles of history + 1 current candle = lookback_size + 1 total
        # Use timestamp-based slicing to ensure we get the correct time window even if candles are missing
        current_timestamp = self.compute_data_df['short'].index[candle_index]
        expected_interval = pd.Timedelta(minutes=self.timeframe)
        # Calculate the start timestamp based on the expected time window
        start_timestamp = current_timestamp - (expected_interval * self.lookback_size)
        
        # Find the index range that covers this time window.
        # For higher-timeframe frames (medium/long/global), a candle with open time T
        # covers the window [T, T + frame_tf). Its LAST constituent short candle has
        # open time T + frame_tf - short_tf.  We must not include a higher-tf candle
        # until all its short candles have been processed, i.e. until:
        #   T + frame_tf - short_tf <= current_timestamp
        #   => T <= current_timestamp - (frame_tf - short_tf)
        # This prevents lookahead bias: a pre-built 15-min candle constructed from
        # short candles 18:00–18:12 must NOT appear at prediction time 18:06, because
        # 18:09 and 18:12 are still in the future at that point.
        df = {}
        for frame in list(self.compute_data_df.keys()):
            frame_tf = self.frame_timeframes.get(frame, self.timeframe)
            # upper_bound is inclusive; for short frame this equals current_timestamp.
            upper_bound = current_timestamp - pd.Timedelta(minutes=(frame_tf - self.timeframe))
            # MULTI-THREAD SAFETY: OKXClient spawns 5 threads
            # (clients/okx.py:1831-1865 — private / candles / trades x2 /
            # trigger / orders) sharing self.compute_data_df. The candles
            # thread runs extend_dataframe_with_candle which replaces
            # self.compute_data_df[frame] with a new object via
            # pd.concat(..., copy=False) (line ~702). If we read
            # self.compute_data_df[frame] twice — once for .index when
            # building the mask, once for [mask] when slicing — the two
            # reads can land on different DataFrame objects and pandas
            # raises "Item wrong length N-1 instead of N".
            # Snapshot the reference once so both reads see the same
            # object; pd.concat returns a new DataFrame and does NOT mutate
            # the old one, so a concurrent extend can't desync this slice.
            frame_df = self.compute_data_df[frame]
            mask = (frame_df.index >= start_timestamp) & (frame_df.index <= upper_bound)
            df[frame] = frame_df[mask].copy()

        relative_candle_index = len(df['short']) - 1  # Current candle is always the last in the slice
        volatility_scores = self.calculate_volatility_score(df, relative_candle_index)
        trend_strengths = self.calculate_trend_strength(df, relative_candle_index)
        price_targets = self.calculate_price_targets(df, relative_candle_index)
        
        # Get timestamp for this candle
        current_timestamp = df['short'].index[relative_candle_index]
        result = PredictionResult(
            timestamp=current_timestamp,
            current_price=df['short']['close'].iloc[-1],
            volatility_score_long=volatility_scores['long'],
            volatility_score_short=volatility_scores['short'],
            volatility_score_medium=volatility_scores['medium'],
            volatility_score_global=volatility_scores['global'],
            trend_strength_long=trend_strengths['long'],
            trend_strength_short=trend_strengths['short'],
            trend_strength_medium=trend_strengths['medium'],
            trend_strength_global=trend_strengths['global'],
            resistance_global=price_targets['global']['resistance'],
            resistance_short=price_targets['short']['resistance'],
            resistance_medium=price_targets['medium']['resistance'],
            resistance_long=price_targets['long']['resistance'],
            support_global=price_targets['global']['support'],
            support_short=price_targets['short']['support'],
            support_medium=price_targets['medium']['support'],
            support_long=price_targets['long']['support'],
            atr_global=df['global']['atr'].iloc[-1],
            atr_long=df['long']['atr'].iloc[-1],
            atr_short=df['short']['atr'].iloc[-1],
            atr_medium=df['medium']['atr'].iloc[-1],
            bb_upper_global=df['global']['bb_upper'].iloc[-1],
            bb_upper_short=df['short']['bb_upper'].iloc[-1],
            bb_upper_medium=df['medium']['bb_upper'].iloc[-1],
            bb_upper_long=df['long']['bb_upper'].iloc[-1],
            bb_lower_global=df['global']['bb_lower'].iloc[-1],
            bb_lower_short=df['short']['bb_lower'].iloc[-1],
            bb_lower_medium=df['medium']['bb_lower'].iloc[-1],
            bb_lower_long=df['long']['bb_lower'].iloc[-1],
            # Parkinson volatility
            parkinson_vol_short=df['short']['parkinson_vol'].iloc[-1] if 'parkinson_vol' in df['short'].columns else None,
            parkinson_vol_medium=df['medium']['parkinson_vol'].iloc[-1] if 'parkinson_vol' in df['medium'].columns else None,
            parkinson_vol_long=df['long']['parkinson_vol'].iloc[-1] if 'parkinson_vol' in df['long'].columns else None,
            parkinson_vol_global=df['global']['parkinson_vol'].iloc[-1] if 'parkinson_vol' in df['global'].columns else None,
            # Yang-Zhang volatility
            yang_zhang_vol_short=df['short']['yang_zhang_vol'].iloc[-1] if 'yang_zhang_vol' in df['short'].columns else None,
            yang_zhang_vol_medium=df['medium']['yang_zhang_vol'].iloc[-1] if 'yang_zhang_vol' in df['medium'].columns else None,
            yang_zhang_vol_long=df['long']['yang_zhang_vol'].iloc[-1] if 'yang_zhang_vol' in df['long'].columns else None,
            yang_zhang_vol_global=df['global']['yang_zhang_vol'].iloc[-1] if 'yang_zhang_vol' in df['global'].columns else None,
            # Wiener noise
            wiener_noise_short=df['short']['wiener_noise'].iloc[-1] if 'wiener_noise' in df['short'].columns else None,
            wiener_noise_medium=df['medium']['wiener_noise'].iloc[-1] if 'wiener_noise' in df['medium'].columns else None,
            wiener_noise_long=df['long']['wiener_noise'].iloc[-1] if 'wiener_noise' in df['long'].columns else None,
            wiener_noise_global=df['global']['wiener_noise'].iloc[-1] if 'wiener_noise' in df['global'].columns else None,
            # Volume Profile: POC
            poc_short=df['short']['poc'].iloc[-1] if 'poc' in df['short'].columns else None,
            poc_medium=df['medium']['poc'].iloc[-1] if 'poc' in df['medium'].columns else None,
            poc_long=df['long']['poc'].iloc[-1] if 'poc' in df['long'].columns else None,
            poc_global=df['global']['poc'].iloc[-1] if 'poc' in df['global'].columns else None,
            # Volume Profile: VAH
            vah_short=df['short']['vah'].iloc[-1] if 'vah' in df['short'].columns else None,
            vah_medium=df['medium']['vah'].iloc[-1] if 'vah' in df['medium'].columns else None,
            vah_long=df['long']['vah'].iloc[-1] if 'vah' in df['long'].columns else None,
            vah_global=df['global']['vah'].iloc[-1] if 'vah' in df['global'].columns else None,
            # Volume Profile: VAL
            val_short=df['short']['val'].iloc[-1] if 'val' in df['short'].columns else None,
            val_medium=df['medium']['val'].iloc[-1] if 'val' in df['medium'].columns else None,
            val_long=df['long']['val'].iloc[-1] if 'val' in df['long'].columns else None,
            val_global=df['global']['val'].iloc[-1] if 'val' in df['global'].columns else None,
            # CHoCH
            choch_short=df['short']['choch'].iloc[-1] if 'choch' in df['short'].columns else None,
            choch_medium=df['medium']['choch'].iloc[-1] if 'choch' in df['medium'].columns else None,
            choch_long=df['long']['choch'].iloc[-1] if 'choch' in df['long'].columns else None,
            choch_global=df['global']['choch'].iloc[-1] if 'choch' in df['global'].columns else None,
            # Support touches
            support_touches_short=df['short']['support_touches'].iloc[-1] if 'support_touches' in df['short'].columns else None,
            support_touches_medium=df['medium']['support_touches'].iloc[-1] if 'support_touches' in df['medium'].columns else None,
            support_touches_long=df['long']['support_touches'].iloc[-1] if 'support_touches' in df['long'].columns else None,
            support_touches_global=df['global']['support_touches'].iloc[-1] if 'support_touches' in df['global'].columns else None,
            # Resistance touches
            resistance_touches_short=df['short']['resistance_touches'].iloc[-1] if 'resistance_touches' in df['short'].columns else None,
            resistance_touches_medium=df['medium']['resistance_touches'].iloc[-1] if 'resistance_touches' in df['medium'].columns else None,
            resistance_touches_long=df['long']['resistance_touches'].iloc[-1] if 'resistance_touches' in df['long'].columns else None,
            resistance_touches_global=df['global']['resistance_touches'].iloc[-1] if 'resistance_touches' in df['global'].columns else None,
        )
        return result
    
    def predict_latest(self) -> PredictionResult:
        """Get prediction using the current DataFrame (for real-time updates)"""
        return self.predict()  # No candle parameter = latest prediction

    
    def get_latest_candle(self) -> pd.Series:
        """Get the most recent candle as a pandas Series"""
        short_df = self.compute_data_df['short']
        return short_df.iloc[-1]  # For oldest-first data, last candle is the latest
    
    def get_recent_candles(self, num_candles: int = 100) -> pd.DataFrame:
        """Get the most recent N candles"""
        short_df = self.compute_data_df.get('short')
        return short_df.tail(num_candles)  # For oldest-first data, use tail() instead of head()
    
    @staticmethod
    def _frame_index_at_or_before(frame_df: pd.DataFrame, timestamp: pd.Timestamp) -> int | None:
        pos = int(frame_df.index.searchsorted(timestamp, side='right') - 1)
        return pos

    def calculate_volatility_score(self, df: dict[str, pd.DataFrame], candle_index: int = 0) -> float:
        """
        Calculate volatility score per timeframe group.

        If `df` is a dict-like mapping: {'short': df_short, 'medium': df_medium, 'long': df_long, 'global': df_global},
        then `candle_index` is interpreted as an index into the SHORT dataframe, and the other frames are aligned
        by timestamp (latest candle <= short_timestamp).
        """

        # Normalize input into a frame-map
        timestamp = df['short'].index[candle_index]

        volatility: Dict[str, float] = {}
        for frame_name in df.keys():
            frame_df = df[frame_name]
            # self.print(f"{frame_name=} {frame_df.columns=}")

            frame_candle_index = candle_index if frame_name == 'short' else self._frame_index_at_or_before(frame_df, timestamp)
            window = self.indicators_windows[frame_name]

            current_atr = float(frame_df['atr'].iloc[frame_candle_index])
            avg_atr = float(frame_df['atr'].rolling(window=window).mean().iloc[frame_candle_index])
            atr_ratio = current_atr / avg_atr if avg_atr > 1e-12 else 1.0

            # Mirror the atr_ratio pattern: dimensionless current/avg of the
            # pre-computed rolling-std series. Previously this was the raw
            # std of returns (~1e-4 on 1m) summed with atr_ratio (~1.0) —
            # see component_analysis_2026-05-28.txt for the 100×–1000× scale
            # imbalance that made price_volatility contribute <1% across all frames.
            current_pv = float(frame_df['price_volatility'].iloc[frame_candle_index])
            avg_pv = float(frame_df['price_volatility'].rolling(window=window).mean().iloc[frame_candle_index])
            pv_ratio = current_pv / avg_pv if avg_pv > 1e-12 else 1.0

            volatility_score = (
                atr_ratio * float(self.volatility_score_weights['atr']) +
                pv_ratio * float(self.volatility_score_weights['price_volatility'])
            )
            volatility[frame_name] = volatility_score

            if self.collect_components:
                self.last_components.setdefault('volatility', {})[frame_name] = {
                    'atr_ratio': float(atr_ratio),
                    'pv_ratio': float(pv_ratio),
                    'volatility_score': float(volatility_score),
                }

        return volatility

    def calculate_trend_strength(self, df: dict[str, pd.DataFrame], candle_index: int = 0) -> float:
        """
        Calculate trend strength per timeframe group.

        If `df` is a dict-like mapping: {'short': df_short, 'medium': df_medium, 'long': df_long, 'global': df_global},
        then `candle_index` is interpreted as an index into the SHORT dataframe, and the other frames are aligned
        by timestamp (latest candle <= short_timestamp).
        """
        # Normalize input into a frame-map
        timestamp = df['short'].index[candle_index]
        current_price_short = df['short']['close'].iloc[candle_index]

        trends: Dict[str, float] = {}
        for frame_name in df.keys():
            frame_df = df[frame_name]

            frame_candle_index = candle_index if frame_name == 'short' else self._frame_index_at_or_before(frame_df, timestamp)

            window = self.indicators_windows[frame_name]

            sma_value = frame_df['sma'].iloc[frame_candle_index]
            price_vs_sma = (current_price_short - sma_value) / sma_value if sma_value > 1e-12 else 0.0

            # Price slope trend on this frame
            slope_trend = self._calculate_trend(frame_df, frame_candle_index, window)

            # Momentum / MACD / RSI trends computed on this frame's candles
            momentum_trend = self._calculate_momentum_trend(frame_df, frame_name, frame_candle_index, window)
            macd_trend = self._calculate_macd_trend(frame_df, frame_name, frame_candle_index)
            rsi_trend = self._calculate_rsi_trend(frame_df, frame_name,frame_candle_index)

            # 6. Normalize MA component
            ma_trend = self.extremes_calculator.normalize_value(price_vs_sma, 'price_vs_sma', frame_name, 'directional')

            # 7. Combine trend strengths
            trend_strength = (
                slope_trend * self.indicator_weights['slope_trend'] +
                momentum_trend * self.indicator_weights['momentum'] +
                ma_trend * self.indicator_weights['moving_averages'] +
                macd_trend * self.indicator_weights['macd'] +
                rsi_trend * self.indicator_weights['rsi']
            )
            if self.collect_components:
                self.last_components.setdefault('trend', {})[frame_name] = {
                    'slope_trend': float(slope_trend),
                    'momentum_trend': float(momentum_trend),
                    'ma_trend': float(ma_trend),
                    'macd_trend': float(macd_trend),
                    'rsi_trend': float(rsi_trend),
                    'trend_strength': float(trend_strength),
                }
            if self.debug:
                self.print(f"{frame_name}")
                self.print(f"Slope Trend (normalized -1:1): {slope_trend}")
                self.print(f"Momentum Trend (normalized -1:1): {momentum_trend}")
                self.print(f"MA Trend (normalized -1:1): {ma_trend}")
                self.print(f"MACD Trend (normalized -1:1): {macd_trend}")
                self.print(f"RSI Trend (normalized -1:1): {rsi_trend}")
                self.print(f"Trend Strength: {trend_strength}")
                print()
            trends[frame_name] = trend_strength

        return trends

    def _calculate_trend(self, df: pd.DataFrame, candle_index: int, lookback_window: int) -> float:
        # STRICT (feedback_no_silent_fallbacks): refuse to fabricate slope=0
        # when input is degenerate. The downstream trend_strength_short bug
        # had multiple sub-components that returned 0 on edge cases, making
        # the final number look "reasonable" while the actual signal was
        # corrupted. Force callers to know when the bar is non-evaluable.
        start_idx = max(0, candle_index - lookback_window)
        recent_prices = df['close'].iloc[start_idx:candle_index + 1]

        if len(recent_prices) <= 1:
            raise InsufficientHistoryError(
                f"_calculate_trend: need >1 prices, got {len(recent_prices)}"
            )

        x = np.arange(len(recent_prices))
        y = recent_prices.values
        slope = np.polyfit(x, y, 1)[0]

        price_range = recent_prices.max() - recent_prices.min()
        if price_range <= 1e-12:
            raise DegenerateMarketError(
                f"_calculate_trend: flat window of {len(recent_prices)} bars "
                f"(price_range={price_range})"
            )
        denom = price_range / len(recent_prices)  # > 0 by the check above
        normalized_slope = slope / denom
        if not np.isfinite(normalized_slope):
            raise ValueError(
                f"_calculate_trend: non-finite normalized_slope={normalized_slope} "
                f"(slope={slope}, denom={denom})"
            )
        return float(normalized_slope)
    
    def _calculate_momentum_trend(self, df: pd.DataFrame, frame_name: str, candle_index: int, window: int) -> float:
        """Calculate momentum-based trend using multiple indicators.

        Note: volume is used as a *confirmation multiplier* (strong volume amplifies the existing directional
        momentum; weak volume dampens it). This avoids incorrectly treating volume itself as bullish/bearish.
        """
        momentum_factors: list[float] = []

        # 1. Rate of Change (ROC) using all 3 timeframes
        roc_trend = df['roc'].iloc[candle_index]
        roc_trend = self.extremes_calculator.normalize_value(roc_trend, 'roc', frame_name, 'directional')
        momentum_factors.append(roc_trend)
        
        # 2. Momentum indicator using all 3 timeframes
        momentum = df['momentum'].iloc[candle_index]
        momentum = self.extremes_calculator.normalize_value(momentum, 'momentum', frame_name, 'directional')
        momentum_factors.append(momentum)
        
        # 3. Price acceleration
        start_idx = max(0, candle_index - (window * 3 + 1))
        recent_prices = df['close'].iloc[start_idx:candle_index+1]
        acceleration = 0.0
        if len(recent_prices) >= 3:
            x = np.arange(len(recent_prices))
            y = recent_prices.values
            acceleration = np.polyfit(x, y, 2)[0] * 2
        acceleration = self.extremes_calculator.normalize_value(acceleration, 'acceleration', frame_name, 'directional')
        momentum_factors.append(acceleration)
        
        # 4. Combine directional momentum factors
        momentum_core = float(np.mean(momentum_factors))

        # 5. Volume confirmation multiplier (activity above/below typical)
        volume_ratio = df['volume_ratio'].iloc[candle_index] if 'volume_ratio' in df.columns else np.nan
        volume_activity = (float(volume_ratio) - 1.0) if pd.notna(volume_ratio) else 0.0

        volume_activity = self.extremes_calculator.normalize_value(
                volume_activity, 'volume_factor', frame_name, 'directional'
            )
        # Smooth and bound impact so a single massive print doesn't explode the score
        volume_mult = 1.0 + float(self.volume_confirmation_alpha) * math.tanh(volume_activity)
        if self.debug:
            self.print(f"Acceleration (normalized -1:1): {acceleration}")
            self.print(f"Momentum (normalized -1:1): {momentum}")
            self.print(f"ROC Trend (normalized -1:1): {roc_trend}")
            self.print(f"Volume Activity (normalized ~-1:1): {volume_activity}")
            self.print(f"Volume Multiplier: {volume_mult}")
            print()
        return momentum_core * volume_mult
                
    def _calculate_macd_trend(self, df: pd.DataFrame, frame_name: str, candle_index: int) -> float:
        """Calculate enhanced MACD trend"""
        macd_current = df['macd'].iloc[candle_index]
        macd_signal = df['macd_signal'].iloc[candle_index]
        
        # MACD line vs signal line
        macd_cross = 1.0 if macd_current > macd_signal else -1.0

        # Per-frame MACD windows derived from this frame's own indicator window
        # (was a flat 20 across all frames — see core/enums.py macd_signal_ratio note).
        frame_window = self.indicators_windows[frame_name]
        macd_hist_window = max(2, int(round(frame_window * macd_signal_ratio)))
        macd_momentum_window = macd_hist_window * 2

        # MACD histogram trend (recent slope of histogram)
        start_idx = max(0, candle_index - macd_hist_window + 1)
        hist_series = df['macd_histogram'].iloc[start_idx:candle_index+1]
        hist_diff = hist_series.diff().dropna()  # Drop NaN from first diff
        hist_trend = hist_diff.mean() if len(hist_diff) > 0 else 0.0  # Get data up to this candle

        # MACD momentum (change over time)
        if candle_index >= macd_momentum_window:
            macd_shifted = df['macd'].iloc[candle_index - macd_momentum_window]
            macd_momentum = 0.0 if abs(macd_shifted) <= 1e-12 else (macd_current - macd_shifted) / abs(macd_shifted)
        else:
            macd_momentum = 0.0
        
        # Normalize using long-term market extremes if available.
        # macd_momentum: directional (p5/p95) normalization PLUS a hard clip to ±3.
        # Rationale (measurement on 500 1m predictions, component_analysis_2026-05-28*.txt):
        # - Raw directional output had std=3.07 with max|x|=63.1 on the short frame
        #   (single-candle outliers dominating macd_trend, 86% effective contribution).
        # - tanh_scaled with extremes['std']*2 divisor over-compressed because std was
        #   itself inflated by the outliers (std fell 75× on short → component became
        #   2.6% contribution, effectively turned off).
        # - Clipping the directional output preserves the linear magnitude in the
        #   bulk of the distribution (everything inside [p5, p95] maps to [-1, +1],
        #   so |·|<=3 keeps tail values up to ~2σ beyond p95) and cuts off only the
        #   extreme spikes that would otherwise dominate the weighted sum.
        hist_trend = self.extremes_calculator.normalize_value(hist_trend, 'macd_hist_trend', frame_name, 'directional')
        macd_momentum = self.extremes_calculator.normalize_value(macd_momentum, 'macd_momentum', frame_name, 'directional')
        macd_momentum = float(np.clip(macd_momentum, -3.0, 3.0))
        if self.debug:
            self.print(f"MACD Cross: {macd_cross}")
            self.print(f"MACD Histogram Trend (normalized -1:1): {hist_trend}")
            self.print(f"MACD Momentum (normalized -1:1): {macd_momentum}")
            print()
        # Combine MACD factors
        macd_trend = (macd_cross * self.macd_weights['macd_cross'] +
                      hist_trend * self.macd_weights['hist_trend'] +
                      macd_momentum * self.macd_weights['macd_momentum'])
        if self.collect_components:
            self.last_components.setdefault('macd', {})[frame_name] = {
                'macd_cross': float(macd_cross),
                'hist_trend': float(hist_trend),
                'macd_momentum': float(macd_momentum),
                'macd_trend': float(macd_trend),
            }
        return macd_trend
    
    def _calculate_rsi_trend(self, df: pd.DataFrame, frame_name: str, candle_index: int) -> float:
        """Calculate enhanced RSI trend using all 3 timeframes - no clipping to preserve full information"""
        rsi_current = df['rsi'].iloc[candle_index]
        rsi_level = (rsi_current - 50)  # Keep full range, don't divide by 50
        # Normalize RSI level using long-term market extremes if available
        if self.extremes_calculator and hasattr(self.extremes_calculator, 'extremes'):
            rsi_level = self.extremes_calculator.normalize_value(rsi_level, 'rsi_level', frame_name, 'directional')
            if self.debug:
                self.print(f"RSI Level (normalized -1:1): {rsi_level}")
        else:
            if self.debug:
                self.print(f"RSI Level (raw): {rsi_level}")
        
        # RSI momentum (change over time) using long-term RSI for stability
        window = self.indicators_windows[frame_name]
        if candle_index >= window:
            rsi_momentum = rsi_current - df['rsi'].iloc[candle_index - window]
        else:
            rsi_momentum = 0
        # Normalize via extremes (matches rsi_level treatment). Without this,
        # rsi_momentum lives on a [-100, 100] RSI-delta scale while rsi_level
        # and rsi_divergence are roughly [-1, 1] — measurement on 500 1m
        # predictions (component_analysis_2026-05-28.txt) showed 10–40× scale
        # imbalance that made rsi_weights effectively meaningless.
        rsi_momentum = self.extremes_calculator.normalize_value(
            rsi_momentum, 'rsi_momentum', frame_name, 'directional'
        )
        
        # RSI divergence detection (volatility-aware, no hardcoded magic thresholds)
        rsi_divergence_window = window * 2
        if candle_index >= rsi_divergence_window:
            start_idx = candle_index - rsi_divergence_window + 1
            recent_prices = df['close'].iloc[start_idx:candle_index + 1]
            recent_rsi_values = df['rsi'].iloc[start_idx:candle_index + 1]

            recent_price_high = recent_prices.max()
            recent_price_low = recent_prices.min()
            recent_price_range = float(recent_price_high - recent_price_low)

            recent_rsi_high = recent_rsi_values.max()
            recent_rsi_low = recent_rsi_values.min()
            recent_rsi_range = float(recent_rsi_high - recent_rsi_low)

            current_price = float(df['close'].iloc[candle_index])
            current_atr = float(df['atr'].iloc[candle_index]) if 'atr' in df.columns else 0.0

            eps = 1e-12

            # "Near extreme" thresholds: use whichever is larger (ATR-scaled or range-scaled),
            # so it adapts to both low-vol chop and high-vol trend regimes.
            price_distance_threshold = float(
                max(
                    current_atr * 0.75,              # 0.75 ATR from the extreme counts as "near"
                    recent_price_range * 0.10         # or 10% of the recent window range
                )
            )
            rsi_distance_threshold = float(max(recent_rsi_range * 0.25, 2.0))  # at least 2 RSI points

            # Continuous divergence strengths (0..1): 1 means strong divergence signal.
            price_near_high_strength = max(
                0, 1.0 - (recent_price_high - current_price) / (price_distance_threshold + eps))
            price_near_low_strength = max(
                0, 1.0 - (current_price - recent_price_low) / (price_distance_threshold + eps))
            rsi_below_recent_high_strength = max(
                0, (recent_rsi_high - rsi_current) / (rsi_distance_threshold + eps))
            rsi_above_recent_low_strength = max(
                0, (rsi_current - recent_rsi_low) / (rsi_distance_threshold + eps))
            bearish_divergence_strength = min(1.0, price_near_high_strength) * min(1.0, rsi_below_recent_high_strength)
            bullish_divergence_strength = min(1.0, price_near_low_strength) * min(1.0, rsi_above_recent_low_strength)
            # Final divergence factor in [-1, 1]: + => bullish divergence, - => bearish divergence.
            divergence_factor = float(bullish_divergence_strength - bearish_divergence_strength)
        else:
            divergence_factor = 0
        # Combine RSI factors - no clipping to preserve full information
        rsi_trend = (rsi_level * self.rsi_weights['rsi_level'] +
                    rsi_momentum * self.rsi_weights['rsi_momentum'] +
                    divergence_factor * self.rsi_weights['rsi_divergence'])
        if self.collect_components:
            self.last_components.setdefault('rsi', {})[frame_name] = {
                'rsi_level': float(rsi_level),
                'rsi_momentum': float(rsi_momentum),
                'divergence_factor': float(divergence_factor),
                'rsi_trend': float(rsi_trend),
            }
        return rsi_trend

    def calculate_price_targets(self, df: pd.DataFrame, candle_index: int = 0) -> Dict[str, float]:
        """Calculate support and resistance levels"""
        price_targets = {}
        timestamp = df['short'].index[candle_index]

        for frame in ['short', 'medium', 'long', 'global']:
            valid_df = df[frame]
            frame_candle_index = candle_index if frame == 'short' else self._frame_index_at_or_before(valid_df, timestamp)

            # Get values for the specific candle
            current_price = valid_df['close'].iloc[frame_candle_index]
            # Support and resistance levels - look back from frame_candle_index
            start_idx = max(0, frame_candle_index - self.indicators_windows[frame])  # Look back up to 50 candles
            recent_support = valid_df['support'].iloc[start_idx:frame_candle_index+1].min()
            recent_resistance = valid_df['resistance'].iloc[start_idx:frame_candle_index+1].max()
            
            # Bollinger Bands
            bb_upper = valid_df['bb_upper'].iloc[frame_candle_index]
            bb_lower = valid_df['bb_lower'].iloc[frame_candle_index]
            
            # ATR-based targets
            atr = valid_df['atr'].iloc[frame_candle_index]
            atr_upper = current_price + (atr * 2)
            atr_lower = current_price - (atr * 2)
            price_targets[frame] = {
                'support': recent_support,
                'resistance': recent_resistance,
                'bb_upper': bb_upper,
                'bb_lower': bb_lower,
                'atr_upper': atr_upper,
                'atr_lower': atr_lower
            }
            if self.debug:
                self.print(f"{frame}")
                self.print(f"Support: {recent_support}")
                self.print(f"Resistance: {recent_resistance}")
                self.print(f"BB Upper: {bb_upper}")
                self.print(f"BB Lower: {bb_lower}")
                self.print(f"ATR Upper: {atr_upper}")
                self.print(f"ATR Lower: {atr_lower}")
                self.print(f"ATR: {atr}")
        return price_targets

    def get_prediction_summary(self) -> str:
        """Get a summary of the latest prediction"""
        if not self.last_prediction:
            return "No prediction available"
        
        return f"""
        Prediction Summary:
        - Volatility Score: {self.last_prediction.volatility_score:.4f}
        - Trend Strength: {self.last_prediction.trend_strength:.4f}
        - Confidence: {self.last_prediction.confidence:.4f}
        - Recommended Action: {self.last_prediction.recommended_action}
        - Timestamp: {self.last_prediction.timestamp}
        """.strip()
