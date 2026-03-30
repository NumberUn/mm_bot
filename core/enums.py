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

# Indicators windows for predcalculations (stable over time)
# NOTE: changing these values invalidates the prediction cache.
# SHORT:  60 × 3min  =  3h lookback  — intraday micro-trend
# MEDIUM: 48 × 15min = 12h lookback  — session trend
# LONG:   48 × 60min = 48h lookback  — multi-day trend
# GLOBAL: 30 × 1440min = 30d lookback — macro trend
# MACD signal: 20 candles (consistent fraction of each window ~33-67%)
indicators_windows = {
    'short': 60,
    'medium': 48,
    'long': 48,
    'global': 42,
    'macd_signal': 20
}

# RSI sub-factor weights (sum to 1.0):
#   rsi_level:     RSI−50 normalized — primary oscillator, most reliable
#   rsi_momentum:  ΔRSI over `window` periods — slow but confirms sustained shift
#   rsi_divergence: price vs RSI divergence with ATR-aware thresholds — the most
#                   LEADING and unique signal in RSI; detects reversals before
#                   they happen. Well-implemented → deserves highest weight.
rsi_weights = {
    'rsi_level': 0.38,
    'rsi_momentum': 0.20,
    'rsi_divergence': 0.42
}

# Top-level indicator combination weights (sum to 1.0):
#   slope_trend:     Linear regression slope/normalized — purest geometric trend signal,
#                    low noise, no duplication. Increase.
#   momentum:        ROC + price_change + acceleration × volume_mult.
#                    ROC and price_change are nearly identical (corr≈0.99), so this
#                    component is effectively (2×ROC + acceleration)/3. Partial overlap
#                    with slope_trend. Keep moderate.
#   moving_averages: (price − SMA)/SMA normalized — measures current deviation from mean.
#                    Highly correlated with slope_trend (both say "price is above average").
#                    Unique value: exact level relative to SMA, not rate of change.
#                    Downweight to reduce redundancy.
#   macd:            EMA(0.4×window) − EMA(window), signal=EMA(20). Structurally
#                    different from above — exponential weighting captures recency bias.
#                    hist_trend is a LEADING indicator. Increase.
#   rsi:             Only ratio-based indicator (gains/losses ratio). Structurally
#                    independent from all price-level indicators. Divergence is unique
#                    leading signal. Increase slightly.
indicator_weights = {
    'slope_trend': 0.28,
    'momentum': 0.18,
    'moving_averages': 0.10,
    'macd': 0.28,
    'rsi': 0.16
}

# Volatility score weights (sum to 1.0):
#   atr:             True Range = max(H-L, |H-PrevC|, |L-PrevC|) — captures intraday
#                    wicks, gaps, and full candle range. Most comprehensive for crypto.
#                    ATR ratio (current/rolling_mean) detects volatility spikes.
#   price_volatility: std of close-to-close pct returns. Misses intraday range but
#                    smoothly captures directional close volatility. Good complement.
#                    On crypto, wicks dominate → ATR should lead.
volatility_score_weights = {
    'atr': 0.65,
    'price_volatility': 0.35
}

# MACD sub-factor weights (sum to 1.0):
#   macd_cross:    Binary ±1 (MACD > signal or not). Severe information loss —
#                  a cross by $0.001 gives the same score as a cross by $100.
#                  With macd_signal=20 (smoother signal), crosses are fewer but
#                  still binary. Significantly downweight.
#   hist_trend:    Mean Δ(MACD histogram) over macd_signal periods. The histogram
#                  peaks and troughs BEFORE the MACD line crosses — this is the most
#                  LEADING component, capturing momentum of momentum.
#                  Give highest weight.
#   macd_momentum: (MACD_now − MACD_2N_ago) / |MACD_2N_ago|. Medium-term trend in
#                  MACD itself. Continuous and normalized. Good complement to hist_trend.
macd_weights = {
    'macd_cross': 0.15,
    'hist_trend': 0.55,
    'macd_momentum': 0.30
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
    'bb_lower_global'
    ]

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
    funding_rate: Optional[float] = None
    funding_score: Optional[float] = None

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
    # Algo order fields for OKX
    trigger_price: Optional[float] = None
    # Last traded price at algo placement (OKX trigger direction vs triggerPx)
    trigger_ref_last_px: Optional[float] = None
    order_subtype: str = "limit"  # "limit", "trigger", "stop_loss", "take_profit"
    is_algo_order: bool = False  # True for algo orders (trigger, TP/SL)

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
    trailing_stops: Dict[str, float] = None


def calculate_stoploss(prediction: 'PredictionResult', multiplier: float) -> float:
    if prediction.current_price <= 0:
        return 0
    atr = prediction.atr_global / prediction.current_price
    return atr * multiplier


def calculate_takeprofit(prediction: 'PredictionResult', multiplier: float) -> float:
    if prediction.current_price <= 0:
        return 0
    atr = prediction.atr_global / prediction.current_price
    return atr * multiplier