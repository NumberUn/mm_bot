from enum import Enum
from dataclasses import dataclass
from typing import Dict, Optional, List
import pandas as pd

# Timeframes for fetching historical data
timeframes = {
    0: '1s',
    1: '1m',
    3: '3m',
    5: '5m',
    15: '15m', 
    30: '30m',
    60: '1H',
    120: '2H',
    240: '4H',
    480: '8H',
    720: '12H',
    1440: '1D'}

data_timespan = {'1s': 5,
                '1m': 7,
                '3m': 14,
                '5m': 14,
                '15m': 21,
                '30m': 21,
                '1H': 30,
                '2H': 30,
                '4H': 45,
                '8H': 45,
                '12H': 60,
                '1D': 150}

# Indicators windows for predcalculations (stable over time).
# `macd_signal` was previously a flat 20 across all frames — that meant the
# signal-line EMA, hist-trend lookback, and macd_momentum window all stayed
# the same number of bars regardless of timeframe. On global (4H) 20 bars
# is 80 hours of MACD history, while on short (1m) it's only 20 minutes —
# the relative responsiveness was incoherent. Now derived per-frame as
# round(indicators_windows[frame] * macd_signal_ratio); see prediction_module
# _add_technical_indicators / _calculate_macd_trend and
# market_extremes_calculator._calculate_all_extremes.
indicators_windows = {
    'short': 60,
    'medium': 48,
    'long': 48,
    'global': 30,
}
# Classical MACD: signal=9, slow=26 → 9/26 ≈ 0.346. Keeps the per-frame MACD
# response proportional to its own analysis window. Tunable in [0.3, 0.7].
macd_signal_ratio = 0.35

# Weights below were re-balanced from arbitrary equal splits to values
# derived from measured component contribution on 10000 consecutive 1m BTC
# predictions (component_dump_10000.csv / component_analysis_2026-05-28_10k.txt).
# Re-balancing followed scale fixes in prediction_module + market_extremes_calc:
#   - rsi_momentum normalized via extremes (was raw ±30 vs level/divergence ~[-1,1])
#   - macd_momentum normalized + clip ±3 (was unclipped, max|x|=63 on short)
#   - price_volatility now a current/avg ratio (was raw std ~1e-4 vs atr_ratio ~1.0)
#   - macd_signal window now per-frame via macd_signal_ratio (was flat 20)
# Without those fixes, the weights below would not produce balanced contributions.

rsi_weights = {
    'rsi_level': 0.40,        # most stable continuous signal
    'rsi_momentum': 0.35,
    'rsi_divergence': 0.25,   # fires rarely, but high signal when it does
}

indicator_weights = {
    'slope_trend': 0.18,      # ↓ overlaps with moving_averages (corr ~0.7-0.9)
    'momentum': 0.20,
    'moving_averages': 0.17,  # ↓ same reason
    'macd': 0.22,             # ↑ only orthogonal component on short
    'rsi': 0.23,              # ↑ only contra-trend component
}

volatility_score_weights = {
    'atr': 0.50,
    'price_volatility': 0.50,
}

macd_weights = {
    'macd_cross': 0.30,       # ↓ slightly: dominant on long even after fixes
    'hist_trend': 0.35,
    'macd_momentum': 0.35,
}

prediction_fields = [
    'timestamp',
    'current_price',
    'volatility_score_long',
    'volatility_score_short',
    'volatility_score_medium',
    'volatility_score_global',
    'trend_strength_long',
    'trend_strength_short',
    'trend_strength_medium',
    'trend_strength_global',
    'atr_long',
    'atr_short',
    'atr_medium',
    'atr_global',
    'resistance_short',
    'resistance_medium',
    'resistance_long',
    'resistance_global',
    'support_short',
    'support_medium',
    'support_long',
    'support_global',
    'bb_upper_short',
    'bb_upper_medium',
    'bb_upper_long',
    'bb_upper_global',
    'bb_lower_short',
    'bb_lower_medium',
    'bb_lower_long',
    'bb_lower_global',
    'parkinson_vol_short',
    'parkinson_vol_medium',
    'parkinson_vol_long',
    'parkinson_vol_global',
    'yang_zhang_vol_short',
    'yang_zhang_vol_medium',
    'yang_zhang_vol_long',
    'yang_zhang_vol_global',
    'wiener_noise_short',
    'wiener_noise_medium',
    'wiener_noise_long',
    'wiener_noise_global',
    'poc_short',
    'poc_medium',
    'poc_long',
    'poc_global',
    'vah_short',
    'vah_medium',
    'vah_long',
    'vah_global',
    'val_short',
    'val_medium',
    'val_long',
    'val_global',
    'choch_short',
    'choch_medium',
    'choch_long',
    'choch_global',
    'support_touches_short',
    'support_touches_medium',
    'support_touches_long',
    'support_touches_global',
    'resistance_touches_short',
    'resistance_touches_medium',
    'resistance_touches_long',
    'resistance_touches_global']

order_types = {
    'trigger_open': 'placed after price passing support/resistance to ride the trend wave',
    'trigger_limit': 'limit orders to take profit from trend wave riding. Placed instantly on trend regime entering',
    'trigger_close': 'taker order to close existing position if its not alligned with current trend',
    'limit':  'base market making order',
    'stop_loss': 'stop loss order to close position if price breaks below stop loss price',
    'take_profit': 'take profit order to close position if unrealized PNL is greater than threshold',
}

@dataclass
class PredictionResult:
    timestamp: Optional[pd.Timestamp] = None  # When this prediction was made
    current_price: Optional[float] = None
    volatility_score_long: Optional[float] = None  # 0-1, higher = more volatile
    volatility_score_short: Optional[float] = None
    volatility_score_medium: Optional[float] = None
    volatility_score_global: Optional[float] = None
    trend_strength_long: Optional[float] = None    # -1 to 1, negative = bearish, positive = bullish
    trend_strength_short: Optional[float] = None
    trend_strength_medium: Optional[float] = None
    trend_strength_global: Optional[float] = None
    atr_long: Optional[float] = None
    atr_short: Optional[float] = None
    atr_medium: Optional[float] = None
    atr_global: Optional[float] = None
    resistance_short: Optional[float] = None
    resistance_medium: Optional[float] = None
    resistance_long: Optional[float] = None
    resistance_global: Optional[float] = None
    support_short: Optional[float] = None
    support_medium: Optional[float] = None
    support_long: Optional[float] = None
    support_global: Optional[float] = None
    bb_upper_short: Optional[float] = None
    bb_upper_medium: Optional[float] = None
    bb_upper_long: Optional[float] = None
    bb_upper_global: Optional[float] = None
    bb_lower_short: Optional[float] = None
    bb_lower_medium: Optional[float] = None
    bb_lower_long: Optional[float] = None
    bb_lower_global: Optional[float] = None
    # Parkinson volatility (high-low range estimator) per timeframe
    parkinson_vol_short: Optional[float] = None
    parkinson_vol_medium: Optional[float] = None
    parkinson_vol_long: Optional[float] = None
    parkinson_vol_global: Optional[float] = None
    # Yang-Zhang volatility (most efficient OHLC estimator) per timeframe
    yang_zhang_vol_short: Optional[float] = None
    yang_zhang_vol_medium: Optional[float] = None
    yang_zhang_vol_long: Optional[float] = None
    yang_zhang_vol_global: Optional[float] = None
    # Wiener process noise (random walk benchmark) per timeframe
    wiener_noise_short: Optional[float] = None
    wiener_noise_medium: Optional[float] = None
    wiener_noise_long: Optional[float] = None
    wiener_noise_global: Optional[float] = None
    # Volume Profile: Point of Control per timeframe
    poc_short: Optional[float] = None
    poc_medium: Optional[float] = None
    poc_long: Optional[float] = None
    poc_global: Optional[float] = None
    # Volume Profile: Value Area High per timeframe
    vah_short: Optional[float] = None
    vah_medium: Optional[float] = None
    vah_long: Optional[float] = None
    vah_global: Optional[float] = None
    # Volume Profile: Value Area Low per timeframe
    val_short: Optional[float] = None
    val_medium: Optional[float] = None
    val_long: Optional[float] = None
    val_global: Optional[float] = None
    # Change of Character (Smart Money structural shift) per timeframe
    choch_short: Optional[float] = None
    choch_medium: Optional[float] = None
    choch_long: Optional[float] = None
    choch_global: Optional[float] = None
    # Support level touch count per timeframe
    support_touches_short: Optional[float] = None
    support_touches_medium: Optional[float] = None
    support_touches_long: Optional[float] = None
    support_touches_global: Optional[float] = None
    # Resistance level touch count per timeframe
    resistance_touches_short: Optional[float] = None
    resistance_touches_medium: Optional[float] = None
    resistance_touches_long: Optional[float] = None
    resistance_touches_global: Optional[float] = None
    # Phase 4 of PLAN_CLASSIC_50PCT.md: current 8h funding rate as a fraction.
    # Positive = longs pay shorts (you get paid for being short); negative
    # = shorts pay longs (you get paid for being long). Used by Classic MM
    # to bias inventory target — see order_web_counter.calculate_inventory_adjusted_midprice
    # when FUNDING_TARGET_BIAS > 0.
    # Live: populated from OKX /api/v5/public/funding-rate every 8h cycle.
    # Backtest: populated from historical funding CSV (load via prediction_module).
    # Default 0.0 = no funding effect (backward compatible).
    current_funding_rate: Optional[float] = 0.0

class OrderStatus:
    NEW = 'New'
    PROCESSING = 'Processing'
    NOT_PLACED = 'Not Placed'
    NOT_EXECUTED = 'Not Executed'
    PARTIALLY_EXECUTED = 'Partially Executed'
    FULLY_EXECUTED = 'Fully Executed'
    CANCELLED = 'Cancelled'

class OrderType(Enum):
    BID = "bid"
    ASK = "ask"
    NONE = "none"

class Candle:
    def __init__(self, data):
        self.timestamp = data[0]
        self.open = data[1]
        self.high = data[2]
        self.low = data[3]
        self.close = data[4]
        self.volume_coin = data[5]
        self.volume_usd = data[6]

@dataclass
class Order:
    """Represents a single order"""
    client_id: int = 0
    order_id: str = ""
    order_side: OrderType = OrderType.NONE
    price: float = 0.0
    size: float = 0.0
    timestamp: pd.Timestamp = pd.Timestamp.now()
    executed: bool = False
    execution_price: Optional[float] = None
    execution_timestamp: Optional[pd.Timestamp] = None
    placed: bool = False
    to_delete: bool = False
    index: int = 99
    to_change: bool = False
    # Algo-order placement retry counter (live). Incremented on each failed
    # place; after a cap the order is dropped from the web to stop a storm.
    place_attempts: int = 0
    # A6 (sim realism): set by should_order_execute when a resting limit is
    # marketable at the bar-open sample — such a fill crosses the book and
    # pays TAKER in live (compliance 2026-06-11: execType=T on all minute-
    # boundary 'limit closing' fills). execute_order charges taker when set.
    taker_fill: bool = False
    # Algo order fields for OKX
    trigger_price: Optional[float] = None
    order_subtype: str = "limit"  # "limit", "trigger", "stop_loss", "take_profit"
    is_algo_order: bool = False  # True for algo orders (trigger, TP/SL)
    # Direction-aware trigger flag, used only by direction-aware strategies (FFT).
    # - None  → legacy side-based behavior (BID fires on rise, ASK fires on fall;
    #           used by OrderWebCounter trend triggers, ClassicStrategy, etc.).
    # - True  → fires when current_price >= trigger_price (price rises to trigger).
    # - False → fires when current_price <= trigger_price (price falls to trigger).
    trigger_above: Optional[bool] = None
    # Reference price at the moment an algo trigger was created. OKX uses this
    # to disambiguate which side of `trigger_price` to fire from when the
    # current price could have crossed in either direction. ClassicStrategy's
    # OrderWebCounter populates it via order_web_counter.py:387,444,505 — the
    # field was added there before the dataclass was extended, causing
    # cache_build (and any backtest run with trigger_open/trigger_limit/
    # trigger_close orders) to crash with TypeError. Backtest doesn't read
    # this field; it is consumed only by clients/okx.py for live order
    # placement.
    trigger_ref_last_px: Optional[float] = None

class PositionType(Enum):
    LONG = "long"
    SHORT = "short"

@dataclass
class TradingResult:
    """Final trading results"""
    total_pnl: float
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate: float
    avg_win: float
    avg_loss: float
    max_drawdown: float
    sharpe_ratio: float
    final_balance: float
    equity_curve: List[float]
    stop_losses: Dict[str, float]
    take_profits: Dict[str, float]
    timeout_closes: Dict[str, float] = None