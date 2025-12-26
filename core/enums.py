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

timeframe_weights = {
    'short': 0.17,
    'medium': 0.26,
    'long': 0.41,
    'global': 0.16
}

indicators_params = {
    'short': 40,
    'medium': 120,
    'long': 480,
    'macd_signal': 210
}

indicator_weights = {
    'multi_timeframe': 0.165,
    'momentum': 0.165,
    'moving_averages': 0.165,
    'macd': 0.165,
    'rsi': 0.165,
    'global_trend': 0.165
}

volatility_score_weights = {
    'atr': 0.5,
    'price_volatility': 0.5
}

@dataclass
class PredictionResult:
    volatility_score: float  # 0-1, higher = more volatile
    trend_strength: float    # -1 to 1, negative = bearish, positive = bullish
    timestamp: Optional[pd.Timestamp] = None  # When this prediction was made
    resistance: Optional[float] = None
    support: Optional[float] = None
    bb_upper: Optional[float] = None
    bb_lower: Optional[float] = None
    atr_upper: Optional[float] = None
    atr_lower: Optional[float] = None
    bb_upper_long: Optional[float] = None
    bb_lower_long: Optional[float] = None
    atr_long: Optional[float] = None
    extreme_high: Optional[float] = None
    extreme_low: Optional[float] = None
    bb_upper_long: Optional[float] = None
    bb_lower_long: Optional[float] = None
    atr_long: Optional[float] = None
    start_price: Optional[float] = None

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
        self.volume = data[5]
        self.volume_coin = data[6]
        self.volume_usd = data[7]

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