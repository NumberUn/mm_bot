from pandas.core.generic import bool_t
from prediction_module import PredictionModule, PredictionResult
import inspect
import datetime
from typing import Dict
import pandas as pd
from core.enums import OrderType, Order
from random import randint


class OrderWebCounter:
    
    def __init__(self, 
                 prediction_module: PredictionModule, 
                 settings: dict, 
                 maker_fee: float,
                 taker_fee: float,
                 min_size: float,
                 last_id: int,
                 client):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.prediction_module = prediction_module
            # Base parameters
        self.base_fee = float(settings['BASE_FEE'])
        self.client = client
        self.exchange_fee_maker = maker_fee
        self.exchange_fee_taker = taker_fee
        self.max_leverage = float(settings['LEVERAGE'])
        self.open_web_depth = int(settings['OPEN_ORDER_WEB'])
        self.trend_limit_web_depth = int(settings['TREND_ORDER_WEB_DEPTH'])
        self.mm_web_depth = int(settings['MM_WEB_DEPTH'])
        self.first_bid_price = 0
        self.first_ask_price = 0
            # Market state tracking
        self.bb_upper = 0.0
        self.bb_lower = 0.0
        self.bb_middle = 0.0
        self.bb_position = 0.0
        self.trade_params = {}
        self.timeframe_weights = {
            'short': float(settings['SHORT_TIMEFRAME_WEIGHT']),
            'medium': float(settings['MEDIUM_TIMEFRAME_WEIGHT']),
            'long': float(settings['LONG_TIMEFRAME_WEIGHT']),
            'global': float(settings['GLOBAL_TIMEFRAME_WEIGHT'])
        }
            # Indicator-driven mode configuration
        self.trend_spread_influence = float(settings['TREND_SPREAD_INFLUENCE'])
        self.bb_spread_influence = float(settings['BB_SPREAD_INFLUENCE'])
        self.profit_multiplier = float(settings['PROFIT_MULTIPLIER'])
        self.base_multiplier = float(settings['BASE_MULTIPLIER'])
        self.trend_treshold = float(settings['TREND_TRESHOLD'])
        # Exit-only hysteresis on the trend-regime flip. While ALREADY in trend
        # regime, the regime is held until BOTH |trend| and vol drop below
        # their entry thresholds * TREND_EXIT_FACTOR (<= entry). Entry is
        # unchanged. Cuts in/out chatter around the thresholds in volatile
        # periods -> fewer full grid cancel/rebuilds (placement-module load).
        # Default 1.0 = no hysteresis (entry==exit, legacy behaviour).
        self.trend_exit_factor = float(settings.get('TREND_EXIT_FACTOR', 1.0))
        self.support_resistance_end = float(settings['SUP_RES_END'])
        self.support_resistance_start = float(settings['SUP_RES_START'])
        self.support_resistance_min_step = float(settings['SUP_RES_MIN_STEP'])
        self.support_resistance_max_step = float(settings['SUP_RES_MAX_STEP'])
        self.vol_threshold = float(settings['VOL_THRESHOLD'])
        self.atr_treshold = float(settings['ATR_TRESHOLD'])
        self.volatile_gradient_factor = float(settings['VOLATILE_GRADIENT_FACTOR'])
        self.mm_gradient_factor = float(settings['MM_GRADIENT_FACTOR'])
        self.base_balance = float(settings.get('BASE_BALANCE', 0) or 0)
        self.min_profit_spread = float(settings['MIN_PROFIT_SPREAD'])
        self.min_base_spread = float(settings['MIN_BASE_SPREAD'])
        self.trend_influence_tight_treshold = float(settings['TREND_INFLUENCE_TIGHT_TRESHOLD'])
        self.trend_influence_wide_treshold = float(settings['TREND_INFLUENCE_WIDE_TRESHOLD'])
        self.bb_bias_wide_treshold = float(settings['BB_BIAS_WIDE_TRESHOLD'])
        self.bb_bias_tight_treshold = float(settings['BB_BIAS_TIGHT_TRESHOLD'])
        self.max_pos_treshold = float(settings['MAX_POS_TRESHOLD'])
        self.trend_regime_gain = float(settings['TREND_REGIME_GAIN'])
        self.take_profit_multiplier = float(settings['TAKE_PROFIT_MULTIPLIER'])
        self.threshold_distance = settings['TRESHOLD_DISTANCE']
        self.bb_distance = settings['BB_DISTANCE']
        self.volatility_boost = float(settings['VOLATILITY_BOOST'])
        self.vol_boost_mode = settings.get('VOL_BOOST_MODE', 'SPREAD').upper()
        self.profit_order_web_multiplier = float(settings['PROFIT_ORDER_WEB_MULTIPLIER'])
            # Order management
        self.min_size = min_size
        self.min_size_treshold = self.min_size * float(settings['MIN_SIZE_TRESHOLD'])
        self.slippage = float(settings['SLIPPAGE'])
        self.close_start_treshold = float(settings['CLOSE_START_TRESHOLD'])
        # self.new_web_position_treshold = float(settings['NEW_WEB_POS_TRESHOLD'])
        self.similar_counts_treshold = int(settings['SIMILAR_COUNTS_TRESHOLD'])
        self.bias_close_multiplier = float(settings['BIAS_CLOSE_MULTIPLIER'])
        self.bias_open_multiplier = float(settings['BIAS_OPEN_MULTIPLIER'])
        self.bias_exponent = float(settings['BIAS_EXPONENT'])
            # Spread Model V2
        self.spread_atr_timeframe = settings['SPREAD_ATR_TIMEFRAME'].upper()
        self.trend_skew_timeframe = settings['TREND_SKEW_TIMEFRAME'].upper()
        self.vol_boost_timeframe = settings['VOL_BOOST_TIMEFRAME'].upper()
        self.mean_revert_trend = int(settings['MEAN_REVERT_TREND'])
        # Phase 3 of PLAN_CLASSIC_50PCT.md: regime-aware mean-revert.
        #   MEAN_REVERT_TREND = 0  → legacy: always trend-follow (asymmetric)
        #   MEAN_REVERT_TREND = 1  → legacy: always mean-revert (asymmetric)
        #   MEAN_REVERT_TREND = 2  → NEW: regime-aware
        #     - |trend| < TREND_REGIME_LOW   → mean-revert (=1 behavior)
        #     - |trend| > TREND_REGIME_HIGH  → trend-follow (=0 behavior)
        #     - middle zone                  → no asymmetric skew (symmetric)
        # Hysteresis with two thresholds prevents flapping near the boundary.
        # Rationale: BTC trends often last hours; always-mean-revert catches
        # falling knives in long uptrends and accumulates losing inventory.
        # Trend-follow in trends + mean-revert in ranges = right tool per regime.
        self.trend_regime_low  = float(settings.get('TREND_REGIME_LOW',  0.3))
        self.trend_regime_high = float(settings.get('TREND_REGIME_HIGH', 0.6))
        # Phase 5 of PLAN_CLASSIC_50PCT.md: cancel hysteresis on first_bid/first_ask
        # re-anchor. With SIMILAR_COUNTS_TRESHOLD=0 the strategy currently re-anchors
        # bid/ask on EVERY new prediction tick — burning queue position and adding
        # cancel/replace cost. With CANCEL_HYSTERESIS_BPS > 0, the re-anchor only
        # fires if the new candidate anchor moved by > N × base_fee from the existing
        # anchor. Default 0 = disabled (legacy: always re-anchor).
        # Suggested value: 1.0-2.0 (= 2-4 bps). Below that, queue-position cost
        # dominates the freshness benefit.
        self.cancel_hysteresis_bps = float(settings.get('CANCEL_HYSTERESIS_BPS', 0.0))
        # Phase 4 of PLAN_CLASSIC_50PCT.md: funding-rate inventory bias.
        # Tilts the inventory target proportional to current 8h funding:
        #   funding > +threshold → bias toward short (collect funding payment)
        #   funding < -threshold → bias toward long
        # Combined with Avellaneda-Stoikov inventory skew, this naturally pushes
        # the strategy to hold the side that GETS PAID. On BTC funding swings
        # ~±0.05% per 8h, ~±0.15% per day, ~±55% APR — capturing 30-50% of
        # this drift is realistic free APR.
        # FUNDING_TARGET_BIAS = 0   → disabled (default, backward compatible)
        # FUNDING_TARGET_BIAS = 1.0 → moderate bias (1× of funding magnitude)
        # FUNDING_THRESHOLD = 0.0001 (1 bps) → ignore tiny funding swings
        self.funding_target_bias = float(settings.get('FUNDING_TARGET_BIAS', 0.0))
        self.funding_threshold   = float(settings.get('FUNDING_THRESHOLD', 0.0001))
        # Phase 6 of PLAN_CLASSIC_50PCT.md: POC/VAH/VAL as quote anchors.
        # Volume-Profile levels (already computed in PredictionResult.poc_*,
        # vah_*, val_*) are natural support/resistance anchors. The strategy
        # currently ignores them. Phase 6 wires them as soft constraints:
        #   - bid anchor (first_bid_price) MIN-clamped to val_<TF>
        #     (don't quote bids below value-area-low — likely toxic fills)
        #   - ask anchor (first_ask_price) MAX-clamped to vah_<TF>
        #     (don't quote asks above value-area-high — far from real liquidity)
        # POC_ANCHORS_TIMEFRAME selects which TF's volume profile to use
        # (SHORT/MEDIUM/LONG/GLOBAL). Default disabled.
        self.poc_anchors_enable    = int(settings.get('POC_ANCHORS_ENABLE', 0))
        self.poc_anchors_timeframe = settings.get('POC_ANCHORS_TIMEFRAME', 'MEDIUM').upper()
        # CRITICAL: MM web (the actual market-making logic in create_order_web
        # below the trend-regime branch) was DISABLED by an unconditional
        # `return [], [], False` introduced in commit 1743388 ("simplified
        # trend order web"). For ~years the strategy has been running on
        # trend-prevention only — that's why the baseline shows -3.11% and
        # all Phase 2/5/6 changes had bit-exact same result (the code path
        # was unreachable). The full MM web logic in lines after the trend
        # check is live again when MM_WEB_ENABLE = 1. Default 0 keeps the
        # legacy "trend-only" behaviour for any existing deployment.
        self.mm_web_enable = int(settings.get('MM_WEB_ENABLE', 0))
        # Hysteresis state — once we cross HIGH we stay in trend-follow until
        # we cross LOW; ditto for mean-revert. Initialised to mean-revert
        # mode (matches legacy default behaviour at small trend strength).
        self._trend_follow_active = False
        self.inventory_skew_factor = float(settings['INVENTORY_SKEW_FACTOR'])
        # Phase 2 of PLAN_CLASSIC_50PCT.md: hard cap on inventory ratio. When
        # |position| / max_position exceeds this, the FAR side (the side that
        # would add to inventory) is silently dropped. Prevents the toxic
        # "buy the dip / dip keeps going / accumulate losing inventory" loop
        # observed in current Classic backtest (-3.11% mainly from -$737 per
        # trend_trigger_close on max-loaded positions).
        # Default 1.0 = disabled (legacy behaviour). Set to 0.8 to activate.
        self.max_inventory_ratio = float(settings.get('MAX_INVENTORY_RATIO', 1.0))
        mode = str(settings.get('BASE_ORDER_SIZE_MODE', 'legacy')).strip().lower()
        if mode not in ('legacy', 'cap_normalized'):
            print(f"WARNING: BASE_ORDER_SIZE_MODE='{mode}' invalid, falling back to 'legacy'")
            mode = 'legacy'
        self.base_order_size_mode = mode
        self.min_edge_multiplier = float(settings['MIN_EDGE_MULTIPLIER'])
        self.trend_influence_exponent = float(settings['TREND_INFLUENCE_EXPONENT'])
        self.bb_spread_influence_exponent = float(settings['BB_SPREAD_INFLUENCE_EXPONENT'])
        # self.funding_trend_modifier = float(settings['FUNDING_TREND_MODIFIER'])
        self.last_executed_client_id = None
        self.similar_counts = 0
        self.last_counted_prediction = None
        # Divergence-trace sink (additive). Populated with intermediate calc
        # values only while _div_trace_on is True; inert otherwise. The
        # simulator flips the flag per create_order_web call and drains the
        # dict. See scripts/verify_instrumentation_inert.py.
        self._div_trace_on = False
        self._trace_sink: dict = {}
        # Diag B instrumentation — inventory distribution + Phase 2 fire counters.
        # Sampled 1:10 to keep memory bounded on full 1s sims.
        self._inventory_samples = []
        self._inventory_tick = 0
        self._suppress_fires = 0
        self._suppress_bid_fires = 0
        self._suppress_ask_fires = 0

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(datetime.datetime.now().strftime('%m-%d %H:%M:%S'), self.file_name, line_number, *args, **kwargs)
    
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

    def get_client_id(self) -> int:
        return randint(1, 9999999999999)

    def _get_current_params(self) -> Dict[str, float]:
        """Get current trading parameters"""
        return self.trade_params

    def _get_spread_atr(self, prediction: PredictionResult) -> float:
        """Return ATR from the configured timeframe for spread calculation."""
        if self.spread_atr_timeframe == 'MEDIUM':
            return prediction.atr_medium
        elif self.spread_atr_timeframe == 'LONG':
            return prediction.atr_long
        elif self.spread_atr_timeframe == 'GLOBAL':
            return prediction.atr_global
        return prediction.atr_short

    def _get_signal_by_timeframe(self, prediction: PredictionResult, timeframe: str, signal_type: str) -> float:
        """Return trend_strength or volatility_score for a specific timeframe or weighted."""
        if timeframe == 'WEIGHTED':
            if signal_type == 'trend':
                return self.get_weighted_trend_strength(prediction)
            else:
                return self.get_weighted_volatility_score(prediction)
        tf_map = {'SHORT': 'short', 'MEDIUM': 'medium', 'LONG': 'long', 'GLOBAL': 'global'}
        tf = tf_map.get(timeframe, 'short')
        if signal_type == 'trend':
            return getattr(prediction, f'trend_strength_{tf}')
        return getattr(prediction, f'volatility_score_{tf}')

    def calculate_inventory_adjusted_midprice(self, current_price: float, position: float,
                                               max_position: float, volatility: float,
                                               funding_rate: float = 0.0) -> float:
        """Avellaneda-Stoikov fair price + Phase 4 funding bias.

        Mid is shifted by TWO components:
          1. Inventory skew (A-S):  away from current position direction
          2. Funding bias:          toward the side that GETS PAID by funding

        Funding > 0: longs pay shorts → bias mid UP (encourages SHORT fills, ASK
        gets relatively closer to current price → easier short open / long close)
        Funding < 0: shorts pay longs → bias mid DOWN (encourages LONG fills)

        FUNDING_TARGET_BIAS = 0 disables the funding component (legacy behavior).
        """
        if max_position <= 0:
            return current_price

        # Inventory component (Avellaneda-Stoikov, Phase 2)
        inv_skew = 0.0
        if self.inventory_skew_factor != 0:
            q = position / max_position
            inv_skew = self.inventory_skew_factor * q * volatility

        # Funding component (Phase 4)
        funding_skew = 0.0
        if (self.funding_target_bias > 0 and abs(funding_rate) > self.funding_threshold):
            # Negative skew shifts mid UP (= bias toward short fills);
            # we want UP when funding is positive (longs pay shorts).
            # So skew = -funding_target_bias × funding_rate.
            funding_skew = -self.funding_target_bias * funding_rate

        # Both skews are subtracted (matches existing inv-skew sign convention)
        total_skew = inv_skew + funding_skew
        adjusted_mid = current_price * (1 - total_skew)
        if self._div_trace_on:
            self._trace_sink['inv_q'] = (position / max_position) if max_position else 0.0
            self._trace_sink['inv_skew'] = inv_skew
            self._trace_sink['funding_skew'] = funding_skew
            self._trace_sink['total_skew'] = total_skew
            self._trace_sink['adjusted_mid'] = adjusted_mid
        return adjusted_mid

    def calculate_min_edge_spread(self) -> float:
        """Minimum profit spread to cover round-trip fees with a configurable multiplier."""
        if self.min_edge_multiplier == 0:
            return 0
        round_trip_cost = 2 * self.exchange_fee_maker + self.slippage
        return round_trip_cost * self.min_edge_multiplier

    def calculate_trading_parameters(self, 
            current_price: float, 
            prediction: PredictionResult,
            trend_for_skew: float,
            vol_for_boost: float,
            volatility_score_weighted: float,
            trend_strength_weighted: float,
            position: float,
            balance: float) -> Dict[str, float]:
        """Calculate dynamic trading parameters.
        If self.use_regime is True, use regime-based multipliers.
        Otherwise, derive spreads and sizes directly from indicators with risk management.
        """
        if current_price <= 0:
            return None
        atr_relative = self._get_spread_atr(prediction) / current_price

        # Indicator-driven mode (no regimes)
        base_spread = atr_relative * self.base_multiplier
        profit_spread = atr_relative * self.profit_multiplier
        bid_spread = base_spread
        ask_spread = base_spread
        if self.vol_boost_mode == 'WEB_DEPTH':
            web_depth = int(self.mm_web_depth * (1.0 + vol_for_boost * self.volatility_boost))
        else:
            web_depth = self.mm_web_depth
            vol_spread_factor = 1.0 + vol_for_boost * self.volatility_boost
            bid_spread *= vol_spread_factor
            ask_spread *= vol_spread_factor
            profit_spread *= vol_spread_factor
        # Trend influence on bid/ask spread asymmetry
        # Exponent > 1: exponential curve — weak trends barely affect spreads, strong trends dominate
        abs_trend = min(1, abs(trend_for_skew))
        trend_factor = (abs_trend ** self.trend_influence_exponent) * self.trend_spread_influence
        wide_multiplier = min(self.trend_influence_wide_treshold, trend_factor)
        tight_multiplier = min(self.trend_influence_tight_treshold, trend_factor)

        # Phase 3: determine effective mean_revert direction.
        #   modes 0/1 → legacy (static)
        #   mode  2   → regime-aware with hysteresis (trend strength gates)
        if self.mean_revert_trend == 2:
            # Update hysteresis state based on current |trend|
            if not self._trend_follow_active:
                # Currently in mean-revert (or middle); enter trend-follow if HIGH crossed
                if abs_trend > self.trend_regime_high:
                    self._trend_follow_active = True
            else:
                # Currently in trend-follow; exit if back below LOW
                if abs_trend < self.trend_regime_low:
                    self._trend_follow_active = False
            # Resolve effective mode for this tick:
            #   trend-follow active                         → effective = 0 (trend-follow)
            #   in middle zone (LOW <= |trend| <= HIGH) and not active → no skew at all
            #   below LOW                                   → effective = 1 (mean-revert)
            if self._trend_follow_active:
                effective_mode = 0  # trend-follow
                apply_skew = True
            elif abs_trend < self.trend_regime_low:
                effective_mode = 1  # mean-revert
                apply_skew = True
            else:
                # Middle zone, hysteresis not engaged → symmetric, no skew
                effective_mode = None
                apply_skew = False
        else:
            # Legacy binary mode — always apply skew based on the static flag
            effective_mode = 1 if self.mean_revert_trend else 0
            apply_skew = True

        if not apply_skew:
            # Symmetric — leave bid/ask as computed, no trend asymmetry
            pass
        elif effective_mode == 1:  # mean-revert
            if trend_for_skew >= 0:
                bid_spread *= 1.0 + wide_multiplier
                ask_spread *= 1.0 - tight_multiplier
                # if position > self.min_size_treshold:
                #     profit_spread *= 1 + wide_multiplier
                # elif position < -self.min_size_treshold:
                #     profit_spread *= 1 - tight_multiplier
            else:
                ask_spread *= 1.0 + wide_multiplier
                bid_spread *= 1.0 - tight_multiplier
                # if position > self.min_size_treshold:
                #     profit_spread *= 1 - tight_multiplier
                # elif position < -self.min_size_treshold:
                #     profit_spread *= 1 + tight_multiplier
        else:  # trend-follow (effective_mode == 0)
            if trend_for_skew >= 0:
                bid_spread *= 1.0 - tight_multiplier
                ask_spread *= 1.0 + wide_multiplier
                # if position > self.min_size_treshold:
                #     profit_spread *= 1 + wide_multiplier
                # elif position < -self.min_size_treshold:
                #     profit_spread *= 1 - tight_multiplier
            else:
                ask_spread *= 1.0 - tight_multiplier
                bid_spread *= 1.0 + wide_multiplier
                # if position > self.min_size_treshold:
                #     profit_spread *= 1 - tight_multiplier
                # elif position < -self.min_size_treshold:
                #     profit_spread *= 1 + tight_multiplier

        # Bollinger position influence: near upper band widen asks, near lower widen bids
        bb_bias = (self.bb_position - 0.5) * 2.0  # [-1,1]
        bb_factor = (abs(bb_bias) ** self.bb_spread_influence_exponent) * self.bb_spread_influence
        if bb_bias >= 0:
            bid_spread *= 1.0 + min(self.bb_bias_wide_treshold, bb_factor)
            ask_spread *= 1.0 - min(self.bb_bias_tight_treshold, bb_factor)
        else:
            ask_spread *= 1.0 + min(self.bb_bias_wide_treshold, bb_factor)
            bid_spread *= 1.0 - min(self.bb_bias_tight_treshold, bb_factor)
        # ask_spread *= 1.0 + vol_for_boost * self.volatility_boost
        # bid_spread *= 1.0 + vol_for_boost * self.volatility_boost
        # Ensure take-profit covers round trip fees; scale with volatility for better RR
        # Risk management: cap exposure
        if self.base_balance > 0:
            max_position_value = self.base_balance * self.max_leverage
        else:
            max_position_value = balance * self.max_leverage
        max_position_coin = max_position_value / current_price
        if self.base_order_size_mode == 'cap_normalized':
            # Cap-normalized: web_depth equal levels fitting WITHIN the
            # inventory cap, not across the full max-position window. Without
            # this, MAX_INVENTORY_RATIO × MM_WEB_DEPTH governs how many levels
            # are actually reachable before reduce-only suppression kicks in
            # (e.g. 0.3 × 12 = 3.6 of 12 levels). Production stays on 'legacy'.
            denom_position = max_position_value * self.max_inventory_ratio
            base_order_size = (denom_position / current_price) / web_depth
        else:
            base_order_size = max_position_coin / web_depth
        # Quantize base_size to the exchange lot step. base_size = f(balance,
        # current_price, web_depth); the live bot feeds a fluctuating
        # get_balance()-pnl while the offline sim feeds a static seed, so sub-lot
        # balance differences flipped ~1/3 of per-level sizes by one lot between
        # sim and live (grid size parity in compliance). Rounding base to the lot
        # makes the whole web deterministic w.r.t. sub-lot balance noise. Guard:
        # keep the raw value if rounding would drop below min_size (tiny-balance).
        _bz = self.client.fit_size(base_order_size)
        if _bz >= self.min_size:
            base_order_size = _bz
        current_exposure_value = position * current_price
        exposure_ratio = current_exposure_value / max_position_value  # [-1..1]
        long_bias = max(0, exposure_ratio)
        short_bias = max(0, -exposure_ratio)
        if short_bias > 0:
            scaled_bias = short_bias ** self.bias_exponent
            bid_spread /= 1 + scaled_bias * self.bias_close_multiplier
            ask_spread *= 1 + scaled_bias * self.bias_open_multiplier
        if long_bias > 0:
            scaled_bias = long_bias ** self.bias_exponent
            ask_spread /= 1 + scaled_bias * self.bias_close_multiplier
            bid_spread *= 1 + scaled_bias * self.bias_open_multiplier
        min_edge = self.calculate_min_edge_spread()

        # Phase 2: hard cap on inventory. When |q| > max_inventory_ratio,
        # silently drop the side that would add to position. Communicated to
        # downstream order placement via the *_drop_far_side flags.
        # exposure_ratio is in [-1..1]; abs > max_inventory_ratio means we
        # have built up too much one-way exposure — refuse to add more.
        suppress_bid = (exposure_ratio >= self.max_inventory_ratio)   # too long → no more bids
        suppress_ask = (exposure_ratio <= -self.max_inventory_ratio)  # too short → no more asks
        # Diag B: sample distribution + count fires
        self._inventory_tick += 1
        if self._inventory_tick % 10 == 0:
            self._inventory_samples.append(abs(exposure_ratio))
        if suppress_bid:
            self._suppress_bid_fires += 1
        if suppress_ask:
            self._suppress_ask_fires += 1
        if suppress_bid or suppress_ask:
            self._suppress_fires += 1

        new_params = {
            'bid_spread': max(self.min_base_spread * self.base_fee, bid_spread),
            'ask_spread': max(self.min_base_spread * self.base_fee, ask_spread),
            'profit_spread': max(self.min_profit_spread * self.base_fee, profit_spread, min_edge),
            'base_size': base_order_size,
            'web_depth': web_depth,
            'trend_strength': trend_strength_weighted,
            'volatility_score': volatility_score_weighted,
            'max_position': max_position_coin,
            'suppress_bid_side': suppress_bid,
            'suppress_ask_side': suppress_ask,
            'params_changed': True
        }
        # if self.trade_params:
        #     if not self.compare_params(self.trade_params, new_params):
        #         return
        if self._div_trace_on:
            self._trace_sink['atr_relative'] = atr_relative
            self._trace_sink['max_position_value'] = max_position_value
            self._trace_sink['base_order_size_raw'] = base_order_size
            self._trace_sink['exposure_ratio'] = exposure_ratio
            self._trace_sink['short_bias'] = short_bias
            self._trace_sink['long_bias'] = long_bias
        self.trade_params = new_params
    
    def update_market_indicators(self, candle_index: int = None, current_price: float = None, prediction: PredictionResult = None):
        """Update market indicators for dynamic parameter calculation"""
        if prediction is None:
            return
        # self.print(self.unpack_prediction(prediction))
        # If DB-backed indicators are provided and flagged, skip recomputation
        # if current_price is None:
        #     current_price = df['short']['close'].iloc[candle_index]
        # Get Bollinger Bands
        if self.bb_distance == 'MEDIUM':
            self.bb_upper = prediction.resistance_medium
            self.bb_lower = prediction.support_medium
        elif self.bb_distance == 'LONG':
            self.bb_upper = prediction.resistance_long
            self.bb_lower = prediction.support_long
        elif self.bb_distance == 'SHORT':
            self.bb_upper = prediction.resistance_short
            self.bb_lower = prediction.support_short
        self.bb_middle = (self.bb_upper + self.bb_lower) / 2
        # Get current price
        
        # Calculate BB position (0 = at lower band, 1 = at upper band)
        if (self.bb_upper - self.bb_lower) > 0:
            self.bb_position = (current_price - self.bb_lower) / (self.bb_upper - self.bb_lower)
    
    def compare_params(self, last_params: Dict[str, float], new_params: Dict[str, float]) -> bool:
        """Compare trading parameters"""
        params_change = self._calculate_param_change(last_params, new_params)
        if params_change > 0:
            return True
        return False
    
    def _calculate_param_change(self, last_params: Dict[str, float], new_params: Dict[str, float]) -> float:
        """Calculate total parameter change"""
        if not last_params or not new_params:
            return 1.0
        return sum([abs(last_params[k] - new_params[k]) / abs(last_params[k]) for k in last_params if last_params[k] != 0])

    def calculate_gradient_order_size(self, base_size, gradient_step, i, web_depth, gradient_factor) -> float:
        if gradient_factor == 2:
            order_size = 2 * base_size - ((web_depth - i-1) * gradient_step)
        elif gradient_factor == 0:
            order_size = gradient_step + ((web_depth - i-1) * gradient_step)
            # self.print(f"{web_depth=} {i=} {gradient_step=} {order_size=} {base_size=}")
        else:
            order_size = base_size
        return order_size

    def create_trend_regime_order(self, type, order_size, i, total_size, web_top_px, spread_abs, current_time):
        if order_size >= self.min_size and total_size > 0:
            size = self.client.fit_size(order_size)
            if size >= total_size or i+1 == self.trend_limit_web_depth:
                # A-fix: remainder rung floored to lot step like every other
                # rung — the exchange floors at placement anyway, so the sim
                # placed sub-lot sizes live can never have (compliance
                # A-criterion failures). Sub-min remainder -> no rung.
                size = self.client.fit_size(total_size)
                if size < self.min_size:
                    return None, total_size
            if type == OrderType.ASK:
                order_price = web_top_px - (self.trend_limit_web_depth - i) * spread_abs
            else:
                order_price = web_top_px + (self.trend_limit_web_depth - i) * spread_abs
            order = Order(
                client_id=self.get_client_id(),
                order_side=type,
                price=order_price,
                size=size,
                timestamp=current_time,
                # OKX algo order fields
                order_subtype="trigger_limit",
                is_algo_order=False
            )
        
            return order, total_size - size
        return None, total_size

    def create_open_order(self, type, order_size, i, total_size, open_price, spread_abs, current_time, ref_last_px: float):
        if order_size >= self.min_size and total_size > 0:
            size = self.client.fit_size(order_size)
            if size >= total_size or i+1 == self.open_web_depth:
                # A-fix: see create_trend_regime_order — floor remainder rung,
                # skip sub-min remainder.
                size = self.client.fit_size(total_size)
                if size < self.min_size:
                    return None, total_size
            if type == OrderType.ASK:
                # Sell entry (downtrend breakdown): rungs sit BELOW the anchor.
                # Anchor = min(sup,current) - min_treshold < current, so the whole
                # ladder is below current price on the post-breakdown down-path and
                # fires as price FALLS through each level (fire-on-fall).
                # WAS `+`: that ascended ABOVE the anchor, straddling/above current —
                # sell triggers above current can't fire on a fall (wrong side).
                order_price = open_price - (self.open_web_depth - i) * spread_abs
            else:
                # Buy entry (uptrend breakout): rungs sit ABOVE the anchor.
                # Anchor = max(res,current) + min_treshold > current, so the whole
                # ladder is above current price on the post-breakout up-path and
                # fires as price RISES through each level (fire-on-rise).
                # WAS `-`: that descended BELOW the anchor, driving rungs through
                # current (live bug: price 64520, buy triggers down to 64020) — buy
                # triggers under current never fire on a rise (wrong side).
                order_price = open_price + (self.open_web_depth - i) * spread_abs
            order = Order(
                client_id=self.get_client_id(),
                order_side=type,
                price=order_price,
                trigger_price=order_price,
                trigger_ref_last_px=float(ref_last_px),
                size=size,
                timestamp=current_time,
                # OKX algo order fields
                order_subtype="trigger_open",
                is_algo_order=True
            )
        
            return order, total_size - size
        return None, total_size

    def get_takeprofit_trend_web_price(self, prediction: PredictionResult, current_price: float):
        takeprofit = prediction.atr_global / current_price * self.profit_order_web_multiplier
        return takeprofit

    def create_trend_prevention_web(self, 
                                    current_price: float, 
                                    current_time: pd.Timestamp, 
                                    prediction: PredictionResult, 
                                    trend_strength: float, 
                                    position: float = 0.0,
                                    last_price: float = None):
        current_price = last_price if last_price is not None else current_price
        params = self.trade_params
        asks = []
        bids = []
        self.first_bid_price = 0
        self.first_ask_price = 0
        close_base_size = params['max_position'] / self.trend_limit_web_depth
        close_gradient_step = max(self.min_size, 2 * close_base_size / self.trend_limit_web_depth)

        open_base_size = params['max_position'] / self.open_web_depth
        open_gradient_step = max(self.min_size, 2 * open_base_size / self.open_web_depth)
        
        spread_treshold = current_price * self.base_fee
        min_treshold = self.support_resistance_min_step * spread_treshold
        # max_treshold = self.support_resistance_max_step * spread_treshold
        total_size = close_web_size = params['max_position'] * self.trend_regime_gain
        pos_treshold = total_size * self.max_pos_treshold
        if trend_strength > 0:  # Strong uptrend
            if self.threshold_distance == 'MEDIUM':
                res = prediction.resistance_medium
            elif self.threshold_distance == 'LONG':
                res = prediction.resistance_long
            elif self.threshold_distance == 'SHORT':
                res = prediction.resistance_short
            start_price = max(res, current_price) + min_treshold  # close-web (TP ladder) anchor, unchanged
            # Entry ladder (fire-on-rise breakout). SUP_RES_START / SUP_RES_END place
            # the grid relative to the current->resistance gap (dist), floored to
            # min_treshold so the band stays valid even after price breaks res:
            #   SUP_RES_START == 1 -> grid starts AT resistance
            #   SUP_RES_START  > 1 -> grid starts BEYOND resistance (past the line)
            #   SUP_RES_START  < 1 -> grid starts BETWEEN current and resistance
            #   SUP_RES_END        -> far (upper) edge of the grid.
            # HARD invariant: every BID entry rung > current. Lowest rung == entry_start
            # = current + dist*START > current for START>0; the upward build keeps the
            # whole ladder above current. Raise (not silently place a wrong-side grid)
            # if a bad SUP_RES_START would violate it.
            _dist = max(res - current_price, min_treshold)
            entry_start = current_price + _dist * self.support_resistance_start
            entry_finish = current_price + _dist * self.support_resistance_end
            if entry_start <= current_price or entry_finish <= current_price:
                raise ValueError(f"uptrend entry grid touches/crosses current: "
                                 f"start={entry_start} finish={entry_finish} current={current_price} "
                                 f"(SUP_RES_START/END must both be > 0)")
            if position <= -self.min_size_treshold:
                close_order = Order(
                    client_id=self.get_client_id(),
                    order_side=OrderType.BID,
                    price=current_price,  # Market buy to close short
                    size=abs(position),
                    timestamp=current_time,
                    trigger_price=current_price,
                    trigger_ref_last_px=float(current_price),
                    order_subtype="trigger_close",
                    is_algo_order=True
                )
                bids.append(close_order)
            
            if position < pos_treshold:
                spread_open = (entry_finish - entry_start) / max(1, self.open_web_depth - 1)
                if position > 0:
                    total_size -= position
                for i in range(self.open_web_depth):
                    order_size = self.calculate_gradient_order_size(open_base_size, open_gradient_step, i, self.open_web_depth, self.volatile_gradient_factor)
                    if order_size > 0:
                        order, total_size = self.create_open_order(OrderType.BID,
                                                                    order_size,
                                                                    i,
                                                                    total_size,
                                                                    entry_start - spread_open,  # anchor: lowest rung (i=depth-1) == entry_start
                                                                    spread_open,
                                                                    current_time,
                                                                    current_price)
                        if order:
                            bids.append(order)
            else:
                close_web_size = abs(position)
            takeprofit = self.get_takeprofit_trend_web_price(prediction, current_price)
            web_top_px = start_price * (1 + takeprofit)
            spread_abs = (web_top_px - start_price) / self.trend_limit_web_depth * self.close_start_treshold
            for i in range(self.trend_limit_web_depth):
                order_size = self.calculate_gradient_order_size(close_base_size, close_gradient_step, i, self.trend_limit_web_depth, self.volatile_gradient_factor)
                if order_size > 0:
                    order, close_web_size = self.create_trend_regime_order(OrderType.ASK, 
                                                                    order_size, 
                                                                    i, 
                                                                    close_web_size, 
                                                                    web_top_px, 
                                                                    spread_abs, 
                                                                    current_time)

                    if order:
                        asks.append(order)
            return bids, asks, True
        elif trend_strength < 0:  # Strong downtrend
            if self.threshold_distance == 'MEDIUM':
                sup = prediction.support_medium
            elif self.threshold_distance == 'LONG':
                sup = prediction.support_long
            elif self.threshold_distance == 'SHORT':
                sup = prediction.support_short
            start_price = min(sup, current_price) - min_treshold
            # Entry ladder (fire-on-fall breakdown), symmetric to the uptrend branch.
            # SUP_RES_START / SUP_RES_END place the grid relative to the
            # current->support gap (dist, floored to min_treshold):
            #   SUP_RES_START == 1 -> grid starts AT support
            #   SUP_RES_START  > 1 -> grid starts BEYOND support (past the line)
            #   SUP_RES_START  < 1 -> grid starts BETWEEN current and support
            # HARD invariant: every ASK entry rung < current (entry_start =
            # current - dist*START < current for START>0; downward build keeps it below).
            _dist = max(current_price - sup, min_treshold)
            entry_start = current_price - _dist * self.support_resistance_start
            entry_finish = current_price - _dist * self.support_resistance_end
            if entry_start >= current_price or entry_finish >= current_price:
                raise ValueError(f"downtrend entry grid touches/crosses current: "
                                 f"start={entry_start} finish={entry_finish} current={current_price} "
                                 f"(SUP_RES_START/END must both be > 0)")
            if position >= self.min_size_treshold:
                close_order = Order(
                    client_id=self.get_client_id(),
                    order_side=OrderType.ASK,
                    price=current_price,  # Market sell to close long
                    size=abs(position),
                    timestamp=current_time,
                    trigger_price=current_price,
                    trigger_ref_last_px=float(current_price),
                    order_subtype="trigger_close",
                    is_algo_order=True
                )
                asks.append(close_order)
            
            if position > -pos_treshold:
                if position < 0:
                    total_size += position
                spread_open = (entry_start - entry_finish) / max(1, self.open_web_depth - 1)
                for i in range(self.open_web_depth):
                    order_size = self.calculate_gradient_order_size(open_base_size, open_gradient_step, i, self.open_web_depth, self.volatile_gradient_factor)
                    if order_size > 0:
                        order, total_size = self.create_open_order(OrderType.ASK,
                                                                    order_size,
                                                                    i,
                                                                    total_size,
                                                                    entry_start + spread_open,  # anchor: highest rung (i=depth-1) == entry_start
                                                                    spread_open,
                                                                    current_time,
                                                                    current_price)
                        if order:
                            asks.append(order)
            else:
                close_web_size = abs(position)
            takeprofit = self.get_takeprofit_trend_web_price(prediction, current_price)
            web_top_px = start_price * (1 - takeprofit)
            spread_abs = (start_price - web_top_px) / self.trend_limit_web_depth * self.close_start_treshold
            for i in range(self.trend_limit_web_depth):
                order_size = self.calculate_gradient_order_size(close_base_size, close_gradient_step, i, self.trend_limit_web_depth, self.volatile_gradient_factor)
                if order_size > 0:
                    order, close_web_size = self.create_trend_regime_order(OrderType.BID, 
                                                                    order_size, 
                                                                    i, 
                                                                    close_web_size, 
                                                                    web_top_px, 
                                                                    spread_abs, 
                                                                    current_time)
                    if order:
                        bids.append(order)
            return bids, asks, True
        return bids, asks, True

    def get_weighted_trend_strength(self, prediction: PredictionResult) -> float:
        # Normalize by Σweights so the TF weights are a RATIO, not an absolute
        # scale: the tuner can mutate them independently without the sum drifting
        # and rescaling trend_strength against TREND_TRESHOLD (the old freeze
        # reason). Backward-compatible — current configs sum to 1.0 so /1.0 is a
        # no-op. _wsum > 0 guaranteed by the schema floor (each weight >= 0.05).
        _wsum = (self.timeframe_weights['short'] + self.timeframe_weights['medium'] +
                 self.timeframe_weights['long'] + self.timeframe_weights['global'])
        trend_strength = (prediction.trend_strength_short * self.timeframe_weights['short'] +
                          prediction.trend_strength_medium * self.timeframe_weights['medium'] +
                          prediction.trend_strength_long * self.timeframe_weights['long'] +
                          prediction.trend_strength_global * self.timeframe_weights['global']) / _wsum
        return trend_strength

    def get_weighted_volatility_score(self, prediction: PredictionResult) -> float:
        # Same Σweights normalization as get_weighted_trend_strength (see note there).
        _wsum = (self.timeframe_weights['short'] + self.timeframe_weights['medium'] +
                 self.timeframe_weights['long'] + self.timeframe_weights['global'])
        volatility_score = (prediction.volatility_score_short * self.timeframe_weights['short'] +
                            prediction.volatility_score_medium * self.timeframe_weights['medium'] +
                            prediction.volatility_score_long * self.timeframe_weights['long'] +
                            prediction.volatility_score_global * self.timeframe_weights['global']) / _wsum
        return volatility_score

    def create_order_web(self, 
                        candle_index: int,
                         current_price: float, 
                         current_time: pd.Timestamp, 
                         last_executed_order: Order,
                         position: float,
                         balance: float,
                         prediction: PredictionResult,
                         bid_orders: list[Order],
                         ask_orders: list[Order],
                         trend_regime: bool,
                         last_price: float = None):
        """Create a new order web around the current price"""
        self.update_market_indicators(candle_index=candle_index, current_price=current_price, prediction=prediction)
        trend_for_skew = self._get_signal_by_timeframe(prediction, self.trend_skew_timeframe, 'trend')
        vol_for_boost = self._get_signal_by_timeframe(prediction, self.vol_boost_timeframe, 'volatility')
        trend_strength_weighted = self.get_weighted_trend_strength(prediction)
        volatility_score_weighted = self.get_weighted_volatility_score(prediction)
        # self.print(f"Funding score: {prediction.funding_score=}\n Funding: {prediction.funding_rate=}")
        # self.print(f"Before funding: {trend_for_skew=}\n{trend_strength_weighted=}")
        # if self.funding_trend_modifier != 0 and getattr(prediction, 'funding_score', None) is not None:
        #     fs = prediction.funding_score
        #     sign_t = 1.0 if trend_for_skew >= 0 else -1.0
        #     trend_for_skew *= (1.0 + self.funding_trend_modifier * fs * sign_t)
        #     sign_w = 1.0 if trend_strength_weighted >= 0 else -1.0
        #     trend_strength_weighted *= (1.0 + self.funding_trend_modifier * fs * sign_w)
        # self.print(f"After funding: {trend_for_skew=}\n{trend_strength_weighted=}\n")
        if self._div_trace_on:
            self._trace_sink['trend_for_skew'] = trend_for_skew
            self._trace_sink['vol_for_boost'] = vol_for_boost
            self._trace_sink['trend_strength_weighted'] = trend_strength_weighted
            self._trace_sink['volatility_score_weighted'] = volatility_score_weighted
            self._trace_sink['bb_position'] = self.bb_position
        self.calculate_trading_parameters(current_price,
                                          prediction,
                                          trend_for_skew,
                                          vol_for_boost,
                                          volatility_score_weighted,
                                          trend_strength_weighted,
                                          position,
                                          balance)
        # Exit-only hysteresis: while already in trend regime use the lower
        # exit thresholds (BOTH trend and vol axes) so a brief dip below the
        # entry thresholds doesn't flip us back to MM (and trigger a full grid
        # cancel/rebuild). Entry thresholds are unchanged.
        # TREND_EXIT_FACTOR=1.0 -> entry==exit (legacy).
        _hyst = self.trend_exit_factor if trend_regime else 1.0
        _trend_thr = self.trend_treshold * _hyst
        _vol_thr = self.vol_threshold * _hyst
        if abs(trend_strength_weighted) >= _trend_thr:
            if volatility_score_weighted >= _vol_thr:
                # if (prediction.resistance_long - prediction.support_long) / current_price > self.atr_treshold:
                    # Only return existing orders if we already have orders in trend regime
                if trend_regime and (len(bid_orders) > 0 or len(ask_orders) > 0):
                    return bid_orders, ask_orders, True
                else:
                    return self.create_trend_prevention_web(current_price, current_time, prediction, trend_strength_weighted, position, last_price)
        # Below trend regime threshold → MM web logic. Disabled-by-default flag
        # MM_WEB_ENABLE preserves legacy behaviour (trend-only) for existing
        # configs that don't set it. Phase 2-6 of PLAN_CLASSIC_50PCT.md only
        # take effect when MM web runs, so this flag must be 1 for those phases.
        if not self.mm_web_enable:
            return [], [], False
        # Only skip order creation if params unchanged AND we already have orders
        # When orders are empty (e.g., after position close), we must create new orders
        # if not self.trade_params['params_changed'] and len(bid_orders) > 0 and len(ask_orders) > 0:
        #     if trend_regime:
        #         return bid_orders, ask_orders, True
        #     else:
        #         return bid_orders, ask_orders, False
        # self.trade_params['params_changed'] = False
        params = self.trade_params
        web_depth = self.trade_params['web_depth']
        gradient_step = max(self.min_size, 2 * params['base_size'] / params['web_depth'])
        if last_executed_order != None and int(last_executed_order.client_id) != self.last_executed_client_id:
            self.last_executed_client_id = int(last_executed_order.client_id)
            if abs(position) > self.min_size_treshold:
                if last_executed_order.order_side == OrderType.BID:
                    self.first_bid_price = last_executed_order.price * (1 - params['bid_spread'])
                    self.first_ask_price = last_executed_order.price * (1 + params['profit_spread'])
                elif last_executed_order.order_side == OrderType.ASK:
                    self.first_bid_price = last_executed_order.price * (1 - params['profit_spread'])
                    self.first_ask_price = last_executed_order.price * (1 + params['ask_spread'])
                self.similar_counts = 0
                if self._div_trace_on:
                    self._trace_sink['anchor_branch'] = 'fill_repin'
                    self._trace_sink['fill_anchor_from'] = last_executed_order.price
        if self.last_counted_prediction != prediction.timestamp:
            self.similar_counts += 1
            self.last_counted_prediction = prediction.timestamp
        if self.first_bid_price == 0 and self.first_ask_price == 0 or self.similar_counts > self.similar_counts_treshold:
            atr_relative = self._get_spread_atr(prediction) / current_price
            # Phase 4: pull funding rate from prediction. Defaults to 0 if
            # field missing (older PredictionResult instances) or if data
            # source didn't populate it (backtest without funding CSV).
            # STRICT: funding_rate only consulted when FUNDING_TARGET_BIAS>0.
            # If the feature is active, the field MUST be present and finite —
            # silently treating None/NaN as 0.0 hides a broken funding feed.
            if self.funding_target_bias > 0:
                _fr = getattr(prediction, 'current_funding_rate', None)
                if _fr is None:
                    raise ValueError("OWC: FUNDING_TARGET_BIAS active but prediction.current_funding_rate is None")
                import math as _math
                _fr = float(_fr)
                if _math.isnan(_fr) or _math.isinf(_fr):
                    raise ValueError(f"OWC: prediction.current_funding_rate={_fr} (NaN/Inf)")
                funding_rate = _fr
            else:
                funding_rate = 0.0  # feature disabled — value irrelevant
            adjusted_mid = self.calculate_inventory_adjusted_midprice(
                current_price, position, params['max_position'], atr_relative,
                funding_rate=funding_rate)
            # Compute candidate new anchors
            cand_bid = adjusted_mid * (1 - params['bid_spread'] / 2)
            cand_ask = adjusted_mid * (1 + params['ask_spread'] / 2)
            # Phase 6: clamp bid/ask anchors by Volume Profile levels.
            # bid >= val (don't quote BELOW value area low — toxic fills)
            # ask <= vah (don't quote ABOVE value area high — too far from liquidity)
            # POC_ANCHORS_ENABLE=0 disables (default, backward compatible).
            if self.poc_anchors_enable:
                tf = self.poc_anchors_timeframe.lower()
                val = getattr(prediction, f'val_{tf}', None)
                vah = getattr(prediction, f'vah_{tf}', None)
                if val is not None and val > 0 and val < current_price:
                    # only clamp UP (toward val) when val is below current_price;
                    # if val is above current price the level is stale, skip
                    cand_bid = max(cand_bid, val)
                if vah is not None and vah > 0 and vah > current_price:
                    cand_ask = min(cand_ask, vah)
            # Phase 5: cancel hysteresis. If existing anchors are within
            # tolerance of the new candidates, KEEP existing (preserves queue
            # position, avoids cancel/replace cost). Initial anchor (when
            # first_bid_price == 0) always sets fresh.
            hyst_threshold = self.cancel_hysteresis_bps * self.base_fee
            already_anchored = (self.first_bid_price > 0 and self.first_ask_price > 0)
            if (hyst_threshold > 0 and already_anchored and
                abs(cand_bid - self.first_bid_price) / self.first_bid_price < hyst_threshold and
                abs(cand_ask - self.first_ask_price) / self.first_ask_price < hyst_threshold):
                # Within hysteresis band — preserve existing anchors
                if self._div_trace_on:
                    self._trace_sink['anchor_branch'] = 'mid_hyst_kept'
                pass
            else:
                if self._div_trace_on:
                    self._trace_sink['anchor_branch'] = 'mid_updated'
                self.first_bid_price = cand_bid
                self.first_ask_price = cand_ask
            if self._div_trace_on:
                self._trace_sink['cand_bid'] = cand_bid
                self._trace_sink['cand_ask'] = cand_ask
                self._trace_sink['already_anchored'] = already_anchored
                self._trace_sink['hyst_threshold'] = hyst_threshold
            self.similar_counts = 0
        if self.first_bid_price >= current_price * (1 - self.base_fee):
            if len(bid_orders) > 0 and len(ask_orders) > 0:
                return bid_orders, ask_orders, False
            # self.first_bid_price = current_price * (1 - self.base_fee)
        if self.first_ask_price <= current_price * (1 + self.base_fee):
            if len(bid_orders) > 0 and len(ask_orders) > 0:
                return bid_orders, ask_orders, False
            # self.first_ask_price = current_price * (1 + self.base_fee)
        new_bid_orders = []
        new_ask_orders = []
        tot_size = abs(position)
        # self.print(f"{gradient_step=}\n{params['base_size']=}\n")
        if position < -self.min_size_treshold:
            #CLOSE SHORT POSITION
            sizes = []
            for i in range(web_depth):
                bid_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i, params['web_depth'], self.mm_gradient_factor)
                size = min(bid_size, tot_size, 2 * params['base_size'])
                if size >= tot_size and sizes and sizes[0] > 1.5 * size:
                    sizes[0] += size
                    break
                else:
                    sizes.insert(0, size)
                tot_size -= size
                if tot_size <= 0:
                    break
            bid_price = None
            for i in range(len(sizes)):
                bid_price = self.get_order_price(OrderType.BID, i, params, bid_price)
                order = self.prepare_order(bid_price, sizes[i], bid_orders, params, i, OrderType.BID)
                new_bid_orders.append(order)
            # OPEN REGULAR BID WEB FOR FULL SIZE
            for i in range(len(sizes), web_depth + len(sizes)):
                bid_price = bid_price * (1 - params['bid_spread'])
                bid_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i - len(sizes), params['web_depth'], self.mm_gradient_factor)
                order = self.prepare_order(bid_price, bid_size, bid_orders, params, i, OrderType.BID)
                new_bid_orders.append(order)
            # OPEN REGULAR ASK WEB FOR LAST PLACES
            ask_price = None
            for i in range(max(web_depth - len(sizes), 0)):
                ask_price = self.get_order_price(OrderType.ASK, i, params, ask_price)
                ask_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i + len(sizes), web_depth, self.mm_gradient_factor)
                order = self.prepare_order(ask_price, ask_size, ask_orders, params, i, OrderType.ASK)
                new_ask_orders.append(order)
            # Phase 2: suppress side that would add to inventory beyond cap
            if params.get('suppress_bid_side'):
                new_bid_orders = []
            if params.get('suppress_ask_side'):
                new_ask_orders = []
            return new_bid_orders, new_ask_orders, False
        elif position > self.min_size_treshold:
            #CLOSE LONG POSITION
            sizes = []
            for i in range(web_depth):
                ask_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i, params['web_depth'], self.mm_gradient_factor)
                size = min(ask_size, tot_size, 2 * params['base_size'])
                if size >= tot_size and sizes and sizes[0] > 1.5 * size:
                    sizes[0] += size
                    break
                else:
                    sizes.insert(0, size)
                tot_size -= size
                if tot_size <= 0:
                    break
            ask_price = None
            for i in range(len(sizes)):
                ask_price = self.get_order_price(OrderType.ASK, i, params, ask_price)
                order = self.prepare_order(ask_price, sizes[i], ask_orders, params, i, OrderType.ASK)
                new_ask_orders.append(order)
            # OPEN REGULAR ASK WEB FOR FULL SIZE
            for i in range(len(sizes), web_depth + len(sizes)):
                ask_price = ask_price * (1 + params['ask_spread'])
                ask_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i - len(sizes), web_depth, self.mm_gradient_factor)
                order = self.prepare_order(ask_price, ask_size, ask_orders, params, i, OrderType.ASK)
                new_ask_orders.append(order)
            # OPEN REGULAR BID WEB FOR LAST PLACES
            bid_price = None
            for i in range(max(web_depth - len(sizes), 0)):
                bid_price = self.get_order_price(OrderType.BID, i, params, bid_price)
                bid_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i + len(sizes), web_depth, self.mm_gradient_factor)
                order = self.prepare_order(bid_price, bid_size, bid_orders, params, i, OrderType.BID)
                new_bid_orders.append(order)
            # Phase 2: suppress side that would add to inventory beyond cap
            if params.get('suppress_bid_side'):
                new_bid_orders = []
            if params.get('suppress_ask_side'):
                new_ask_orders = []
            return new_bid_orders, new_ask_orders, False
        else:
            #FLAT POSITION
            bid_price = None
            for i in range(web_depth):
                bid_price = self.get_order_price(OrderType.BID, i, params, bid_price)
                bid_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i, web_depth, self.mm_gradient_factor)
                order = self.prepare_order(bid_price, bid_size, bid_orders, params, i, OrderType.BID)
                new_bid_orders.append(order)
            ask_price = None
            for i in range(web_depth):
                ask_price = self.get_order_price(OrderType.ASK, i, params, ask_price)
                ask_size = self.calculate_gradient_order_size(params['base_size'], gradient_step, i, web_depth, self.mm_gradient_factor)
                order = self.prepare_order(ask_price, ask_size, ask_orders, params, i, OrderType.ASK)
                new_ask_orders.append(order)
        # Phase 2: suppress side that would add to inventory beyond cap
        if params.get('suppress_bid_side'):
            new_bid_orders = []
        if params.get('suppress_ask_side'):
            new_ask_orders = []
        return new_bid_orders, new_ask_orders, False
    
    def get_order_price(self, order_side: OrderType, index: int, params: dict[str, float], last_price: float = None):
        if index == 0:
            if order_side == OrderType.BID:
                return self.first_bid_price
            else:
                return self.first_ask_price
        else:
            if order_side == OrderType.BID:
                return last_price * (1 - params['bid_spread'])
            else:
                return last_price * (1 + params['ask_spread'])
        
    def prepare_order(self, price: float,
                            size: float,
                            orders_list: list[Order],
                            params: dict[str, float],
                            index: int,
                            order_side: OrderType):
        fit_size = min(size, 2 * params['base_size'])
        fit_price = self.client.fit_price(price)
        fit_size = self.client.fit_size(fit_size)
        to_change = False
        if index < len(orders_list):
            if orders_list[index].client_id == self.last_executed_client_id:
                placed = False
                client_id = self.get_client_id()
            else:
                if orders_list[index].price != price or orders_list[index].size != size:
                    to_change = True
                client_id = orders_list[index].client_id
                placed = orders_list[index].placed
        else:
            placed = False
            client_id = self.get_client_id()
        return Order(
            client_id=client_id,
            order_side=order_side,
            price=fit_price,
            size=fit_size,
            placed=placed,
            order_subtype="limit",
            index=index,
            to_change=to_change)

    def expand_web_side(self,
                        side: OrderType,
                        order_size: float,
                        order_price: float, 
                        current_time: pd.Timestamp, 
                        position: float,
                        bid_orders: list[Order],
                        ask_orders: list[Order]):
        """Add new orders to expand the web on the specified side"""
        params = self._get_current_params()
        web_depth = int((len(ask_orders) + len(bid_orders)) / 2) + 1
        if web_depth == 0:
            return bid_orders, ask_orders
        gradient_step = max(self.min_size, 2 * params['base_size'] / web_depth)
        if side == OrderType.BID:
            new_ask_price = order_price * (1 + params['profit_spread'])
            index = int(web_depth - len(ask_orders)) 
            # self.print(f"index: {index} web_depth: {web_depth} len(ask_orders): {len(ask_orders)} len(bid_orders): {len(bid_orders)}")            
            size = self.calculate_gradient_order_size(params['base_size'], gradient_step, abs(abs(index) - 1), web_depth, self.mm_gradient_factor)
            size = max(size, gradient_step)
            for o in ask_orders:
                o.index += 1
            ask_orders.insert(0, Order(
                client_id=self.get_client_id(),
                order_side=OrderType.ASK,
                price=self.client.fit_price(new_ask_price),
                size=self.client.fit_size(min(size, 2 * params['base_size'])),
                timestamp=current_time,
                index=0
            ))
        
            for o in bid_orders:
                o.index -= 1
            # self.print(f"Added new ask order: {new_ask_price:.2f}, size: {size:.4f} pos:{position:.4f}")
        elif side == OrderType.ASK:
            new_bid_price = order_price * (1 - params['profit_spread'])
            index = int(web_depth - len(bid_orders))
            # self.print(f"index: {index} web_depth: {web_depth} len(ask_orders): {len(ask_orders)} len(bid_orders): {len(bid_orders)}")            
            size = self.calculate_gradient_order_size(params['base_size'], gradient_step, abs(abs(index) - 1), web_depth, self.mm_gradient_factor)
            size = max(size, gradient_step)
            for o in bid_orders:
                o.index += 1
            bid_orders.insert(0, Order(
                client_id=self.get_client_id(),
                order_side=OrderType.BID,
                price=self.client.fit_price(new_bid_price),
                size=self.client.fit_size(min(size, 2 * params['base_size'])),
                timestamp=current_time,
                index=0
            ))
        
            for o in ask_orders:
                o.index -= 1
            # self.print(f"Added new bid order: {new_bid_price:.2f}, size: {size:.4f} pos:{position:.4f}")
        return bid_orders, ask_orders
    