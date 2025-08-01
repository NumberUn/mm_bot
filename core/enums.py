from enum import Enum
from dataclasses import dataclass
from typing import Dict, Optional
import pandas as pd


class MarketRegime(Enum):
    FLAT = "flat"
    TRENDING_UP = "trending_up"
    TRENDING_DOWN = "trending_down"
    VOLATILE = "volatile"
    BREAKOUT = "breakout"

@dataclass
class PredictionResult:
    regime: MarketRegime
    volatility_score: float  # 0-1, higher = more volatile
    trend_strength: float    # -1 to 1, negative = bearish, positive = bullish
    confidence: float        # 0-1, how confident we are in the prediction
    recommended_action: str  # "continue_mm", "reduce_spread", "close_positions", "wait"
    price_targets: Dict[str, float]  # Support/resistance levels
    timestamp: Optional[pd.Timestamp] = None  # When this prediction was made

@dataclass
class PredictionEvaluation:
    prediction: PredictionResult
    actual_price_change: float  # Actual price change over the evaluation period
    actual_volatility: float    # Actual volatility over the evaluation period
    regime_accuracy: float      # 0-1, how well we predicted the regime
    trend_accuracy: float       # 0-1, how well we predicted the trend direction
    price_target_accuracy: float  # 0-1, how well our support/resistance levels held
    overall_accuracy: float     # 0-1, weighted average of all accuracies
    evaluation_period: int = 20  # Number of candles to look ahead for evaluation

class OrderStatus:
    NEW = 'New'
    PROCESSING = 'Processing'
    NOT_PLACED = 'Not Placed'
    NOT_EXECUTED = 'Not Executed'
    PARTIALLY_EXECUTED = 'Partially Executed'
    FULLY_EXECUTED = 'Fully Executed'
    CANCELLED = 'Cancelled'

class OrderSide:
    BUY = 'buy'
    SELL = 'sell'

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
