import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
from datetime import datetime, timedelta
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
import json
import os

# Import MarketRegime enum directly to avoid uvloop dependency
from enum import Enum

class MarketRegime(Enum):
    FLAT = "flat"
    TRENDING_UP = "trending_up"
    TRENDING_DOWN = "trending_down"
    VOLATILE = "volatile"
    BREAKOUT = "breakout"

@dataclass
class MarketMakingConfig:
    """Configuration for market making bot - Only balance and leverage are fixed"""
    start_balance: float = 50000.0  # Starting balance in USDT
    leverage: float = 3.0           # Leverage multiplier
    order_lifetime: int = 5          # Order lifetime in candles
    rebalance_threshold: float = 0.95  # Rebalance when position exceeds 95% of max (allow larger positions)
    stop_loss_threshold: float = 0.03  # Stop loss at 3.0% loss (much wider!)
    take_profit_threshold: float = 0.04  # Take profit at 4.0% gain (much wider!)
    
    def get_effective_balance(self) -> float:
        """Get effective balance with leverage"""
        return self.start_balance * self.leverage
    
    def get_max_position_value(self) -> float:
        """Get maximum position value in USDT (use full effective balance)"""
        return self.get_effective_balance()

@dataclass
class Order:
    """Represents a market making order"""
    id: str
    side: str  # 'buy' or 'sell'
    price: float
    size: float
    timestamp: pd.Timestamp
    filled: bool = False
    fill_price: Optional[float] = None
    fill_timestamp: Optional[pd.Timestamp] = None

@dataclass
class Position:
    """Represents current position"""
    size: float = 0.0  # Positive = long, negative = short
    avg_price: float = 0.0
    unrealized_pnl: float = 0.0
    realized_pnl: float = 0.0

@dataclass
class Trade:
    """Represents a completed trade"""
    timestamp: pd.Timestamp
    side: str
    price: float
    size: float
    pnl: float
    fee: float  # Trading fee
    order_id: str

class MarketMakingBacktest:
    def __init__(self, config: MarketMakingConfig):
        self.config = config
        self.balance = config.start_balance
        self.position = Position()
        self.orders: Dict[str, Order] = {}
        self.trades: List[Trade] = []
        self.order_counter = 0
        self.current_candle = None
        self.prediction_module = None
        
        # Performance tracking
        self.balance_history = []
        self.position_history = []
        self.pnl_history = []
        self.spread_history = []
        self.order_count_history = []
        self.price_history = []  # Track price history for support/resistance calculation
        
    def set_prediction_module(self, prediction_module):
        """Set the prediction module for dynamic parameter adjustment"""
        self.prediction_module = prediction_module
    
    def generate_order_id(self) -> str:
        """Generate unique order ID"""
        self.order_counter += 1
        return f"order_{self.order_counter:06d}"
    
    def calculate_dynamic_parameters(self, prediction, current_price: float) -> Dict[str, float]:
        """Calculate ALL parameters dynamically based on market conditions and full effective balance"""
        params = {}
        
        # Get current effective balance and max position value
        effective_balance = self.config.get_effective_balance()
        max_position_value = self.config.get_max_position_value()
        
        # Calculate current position value
        current_position_value = abs(self.position.size * current_price) if self.position.size != 0 else 0
        available_balance = effective_balance - current_position_value
        
        # DYNAMIC SPREAD CALCULATION
        if not prediction:
            # Default spread: 0.3% (30 basis points) - much wider for BTC
            params['spread'] = 0.003
        else:
            # REGIME-BASED SPREAD ADJUSTMENT
            if prediction.regime == MarketRegime.BREAKOUT:
                params['spread'] = 0.008  # 0.8% - very wide
            elif prediction.regime == MarketRegime.VOLATILE:
                params['spread'] = 0.005  # 0.5% - wide
            elif prediction.regime == MarketRegime.TRENDING_UP:
                params['spread'] = 0.004  # 0.4% - medium-wide
            elif prediction.regime == MarketRegime.TRENDING_DOWN:
                params['spread'] = 0.004  # 0.4% - medium-wide
            else:  # FLAT
                params['spread'] = 0.003  # 0.3% - tight
            
            # VOLATILITY FINE-TUNING
            volatility_factor = 1.0 + (prediction.volatility_score - 0.5) * 2.0  # 0.0 to 2.0
            params['spread'] *= volatility_factor
            
            # CONFIDENCE ADJUSTMENT
            if prediction.confidence > 0.7:
                params['spread'] *= 0.8  # Tighter spreads when confident
            elif prediction.confidence < 0.4:
                params['spread'] *= 1.3  # Wider spreads when uncertain
        
        # DYNAMIC ORDER SIZE CALCULATION - Based on TOTAL EFFECTIVE BALANCE (not available balance!)
        if not prediction:
            # Default: use 20% of TOTAL effective balance per order (much larger!)
            params['order_size_usdt'] = effective_balance * 0.20
        else:
            # Calculate optimal order size based on TOTAL effective balance
            base_order_size = self._calculate_optimal_order_size(prediction, effective_balance, current_price)
            params['order_size_usdt'] = base_order_size
        
        # Convert USDT order size to BTC
        params['order_size'] = params['order_size_usdt'] / current_price
        
        # DYNAMIC MAX ORDERS CALCULATION - MAXIMUM CAPITAL UTILIZATION
        if not prediction:
            params['max_orders'] = 16  # More orders by default (33% increase!)
        else:
            # Calculate optimal number of orders based on volatility and confidence
            base_orders = 16  # Start with more orders (33% increase for maximum opportunities!)
            
            # Reduce orders in high volatility, but not too much
            if prediction.volatility_score > 0.8:
                base_orders = 8  # Still good (33% increase!)
            elif prediction.volatility_score > 0.6:
                base_orders = 10  # Still good (25% increase!)
            
            # Reduce orders in low confidence, but not too much
            if prediction.confidence < 0.3:
                base_orders = max(6, base_orders - 2)  # Minimum 6 orders (50% increase!)
            
            # Reduce orders in strong trends, but not too much
            if abs(prediction.trend_strength) > 0.7:
                base_orders = max(6, base_orders - 2)  # Minimum 6 orders (50% increase!)
            
            params['max_orders'] = base_orders
        
        # SAFETY CHECKS - MAXIMUM CAPITAL UTILIZATION
        max_order_size_usdt = max_position_value * 0.80  # Max 80% of total balance per order (much larger!)
        params['order_size_usdt'] = min(params['order_size_usdt'], max_order_size_usdt)
        params['order_size'] = params['order_size_usdt'] / current_price
        
        # Ensure minimum order size (much larger for maximum capital utilization)
        min_order_size_usdt = 500.0
        if params['order_size_usdt'] < min_order_size_usdt:
            params['order_size_usdt'] = min_order_size_usdt
            params['order_size'] = min_order_size_usdt / current_price
        
        # Additional safety: ensure total position won't exceed limits
        current_position_value = abs(self.position.size * current_price) if self.position.size != 0 else 0
        remaining_position_capacity = max_position_value - current_position_value
        
        # If we're close to position limit, reduce order size
        if remaining_position_capacity < max_position_value * 0.2:  # Less than 20% capacity left
            safety_factor = remaining_position_capacity / (max_position_value * 0.2)
            params['order_size_usdt'] *= safety_factor
            params['order_size'] = params['order_size_usdt'] / current_price
        
        # Ensure minimum spread for profitability (no upper limit)
        params['spread'] = max(params['spread'], 0.0005)  # Only minimum: 0.05% (no upper limit!)
        
        # Mode flags
        params['aggressive_mode'] = prediction and prediction.regime in [MarketRegime.TRENDING_UP, MarketRegime.TRENDING_DOWN]
        params['defensive_mode'] = prediction and prediction.regime in [MarketRegime.BREAKOUT, MarketRegime.VOLATILE]
        
        return params
    
    def calculate_adaptive_spread(self, current_price: float, candle: pd.Series, prediction=None) -> Dict[str, float]:
        """Calculate fully algorithmic spreads based on support/resistance levels with minimum 4x fee rate"""
        
        # Input validation
        if current_price <= 0:
            return self._get_minimum_spreads()
        
        if candle is None or candle.empty:
            return self._get_minimum_spreads()
        
        # FEE RATE: OKX futures fee
        FEE_RATE = 0.0002  # 0.02%
        MIN_SPREAD_MULTIPLIER = 4.0  # Minimum 4x fee rate for profitability
        
        # Calculate minimum profitable spread
        min_spread = FEE_RATE * MIN_SPREAD_MULTIPLIER  # 0.08% minimum
        
        # 1. SUPPORT/RESISTANCE-BASED SPREAD CALCULATION
        support_resistance_spread = self._calculate_sr_based_spread(current_price, candle)
        
        # 2. VOLATILITY-BASED ADJUSTMENT
        volatility_adjustment = self._calculate_volatility_adjustment(candle)
        
        # 3. POSITION-BASED ADJUSTMENT
        position_adjustment = self._calculate_position_adjustment(current_price)
        
        # 4. VOLUME-BASED ADJUSTMENT
        volume_adjustment = self._calculate_volume_adjustment(candle)
        
        # Combine all adjustments
        adjustment_factor = volatility_adjustment * position_adjustment * volume_adjustment
        
        # TWO-TIER SPREAD SYSTEM: WIDE spreads for profitability and safety
        # Bid-Ask Spread: WIDE for profitability (0.2% to UNLIMITED)
        bid_ask_spread = max(min_spread, support_resistance_spread * 0.8 * adjustment_factor)  # Much wider!
        bid_ask_spread = max(bid_ask_spread, 0.002)  # Only minimum limit: 0.2% (no upper limit!)
        
        # Web Spacing: VERY WIDE for safety (0.5% to UNLIMITED)
        web_spacing = max(min_spread * 4.0, support_resistance_spread * 2.0 * adjustment_factor)  # Much wider!
        web_spacing = max(web_spacing, 0.005)  # Only minimum limit: 0.5% (no upper limit!)
        
        # Debug: Print spread adjustments for last 100 candles
        candle_index = len(self.balance_history) + 1
        if candle_index > 14900:
            print(f"SPREAD CALCULATION:")
            print(f"  Min Spread: {min_spread:.4f} ({min_spread*100:.2f}%)")
            print(f"  SR-Based Spread: {support_resistance_spread:.4f} ({support_resistance_spread*100:.2f}%)")
            print(f"  Adjustment Factor: {adjustment_factor:.2f}")
            print(f"  Final Bid-Ask: {bid_ask_spread:.4f} ({bid_ask_spread*100:.2f}%)")
            print(f"  Final Web Spacing: {web_spacing:.4f} ({web_spacing*100:.2f}%)")
        elif hasattr(self, 'debug_counter'):
            self.debug_counter += 1
        else:
            self.debug_counter = 0
            
        if self.debug_counter % 1000 == 0:  # Every 1000 candles
            print(f"Bid-Ask: {bid_ask_spread:.4f} | Web: {web_spacing:.4f} | "
                  f"SR-Based: {support_resistance_spread:.4f} | Adj: {adjustment_factor:.2f}")
        
        return {'bid_ask_spread': bid_ask_spread, 'web_spacing': web_spacing}
    
    def _get_minimum_spreads(self) -> Dict[str, float]:
        """Get minimum spreads based on fee rate"""
        FEE_RATE = 0.0002
        MIN_SPREAD_MULTIPLIER = 4.0
        min_spread = FEE_RATE * MIN_SPREAD_MULTIPLIER
        return {'bid_ask_spread': min_spread, 'web_spacing': min_spread * 2.5}
    
    def _calculate_sr_based_spread(self, current_price: float, candle: pd.Series) -> float:
        """Calculate spread based purely on support/resistance levels"""
        try:
            # Get recent price action for support/resistance calculation
            if hasattr(self, 'price_history') and len(self.price_history) >= 20:
                recent_prices = self.price_history[-20:]
            else:
                # Use current candle data if no history
                recent_prices = [candle['open'], candle['high'], candle['low'], candle['close']]
            
            # Calculate support and resistance levels
            support_level = min(recent_prices)
            resistance_level = max(recent_prices)
            
            # Calculate distance to support and resistance
            distance_to_support = (current_price - support_level) / current_price
            distance_to_resistance = (resistance_level - current_price) / current_price
            
            # Find the closer level (support or resistance)
            min_distance = min(distance_to_support, distance_to_resistance)
            
            # Base spread calculation: MUCH WIDER for profitability and realistic execution
            if min_distance < 0.001:  # Very close to S/R (within 0.1%)
                base_spread = 0.050  # 5.0% spread (MUCH WIDER!)
            elif min_distance < 0.005:  # Close to S/R (within 0.5%)
                base_spread = 0.030  # 3.0% spread (MUCH WIDER!)
            elif min_distance < 0.01:  # Moderate distance (within 1%)
                base_spread = 0.020  # 2.0% spread (MUCH WIDER!)
            else:  # Far from S/R
                base_spread = 0.015  # 1.5% spread (MUCH WIDER!)
            
            # Adjust based on price range volatility
            price_range = (resistance_level - support_level) / current_price
            if price_range > 0.03:  # High volatility
                base_spread *= 2.0  # Double the spread in high volatility
            elif price_range < 0.01:  # Low volatility
                base_spread *= 1.5  # Increase spread in low volatility too
            
            return base_spread
            
        except Exception as e:
            # Fallback to minimum spread
            FEE_RATE = 0.0002
            MIN_SPREAD_MULTIPLIER = 4.0
            return FEE_RATE * MIN_SPREAD_MULTIPLIER
    
    def _get_base_spread_from_prediction(self, prediction) -> float:
        """Calculate optimal spread based on market conditions and volatility"""
        if not prediction:
            return 0.003  # Default fallback
        
        # Calculate optimal spread based on volatility and regime
        base_volatility = prediction.volatility_score
        
        # Dynamic spread calculation based on volatility - MUCH WIDER FOR PROFITABILITY
        if base_volatility > 0.8:  # High volatility
            optimal_spread = 0.050 + (base_volatility - 0.8) * 0.10  # 5.0% to 7.0%
        elif base_volatility > 0.6:  # Medium-high volatility
            optimal_spread = 0.030 + (base_volatility - 0.6) * 0.05  # 3.0% to 4.0%
        elif base_volatility > 0.4:  # Medium volatility
            optimal_spread = 0.020 + (base_volatility - 0.4) * 0.05  # 2.0% to 3.0%
        else:  # Low volatility
            optimal_spread = 0.015 + base_volatility * 0.02  # 1.5% to 2.5%
        
        # Adjust based on trend strength (stronger trends need wider spreads)
        trend_adjustment = 1.0 + abs(prediction.trend_strength) * 0.8  # 1.0x to 1.8x
        optimal_spread *= trend_adjustment
        
        # Adjust based on confidence (lower confidence = wider spreads)
        confidence_adjustment = 1.0 + (0.5 - prediction.confidence) * 1.0  # 0.5x to 1.5x
        optimal_spread *= confidence_adjustment
        
        return max(optimal_spread, 0.005)  # Only minimum: 0.5% (no upper limit!)
    
    def _calculate_optimal_order_size(self, prediction, effective_balance: float, current_price: float) -> float:
        """Calculate optimal order size based on market conditions"""
        
        # Base order size as percentage of TOTAL effective balance - AGGRESSIVE FOR CAPITAL UTILIZATION
        base_percentage = 0.20  # 20% of TOTAL effective balance (much larger for ±1.0 BTC positions!)
        
        # Adjust based on volatility (higher volatility = smaller orders, but not too small)
        volatility_factor = 1.0 - prediction.volatility_score * 0.3  # 0.7x to 1.0x (less reduction)
        base_percentage *= volatility_factor
        
        # Adjust based on confidence (higher confidence = larger orders)
        confidence_factor = 0.7 + prediction.confidence * 0.6  # 0.7x to 1.3x (more aggressive)
        base_percentage *= confidence_factor
        
        # Adjust based on trend strength (stronger trends = smaller orders for safety)
        trend_factor = 1.0 - abs(prediction.trend_strength) * 0.2  # 0.8x to 1.0x (less reduction)
        base_percentage *= trend_factor
        
        # Adjust based on regime - less aggressive reductions
        regime_factor = 1.0
        if prediction.regime == MarketRegime.BREAKOUT:
            regime_factor = 0.7  # Still smaller in breakouts, but not tiny
        elif prediction.regime == MarketRegime.VOLATILE:
            regime_factor = 0.8  # Smaller in volatile markets, but reasonable
        elif prediction.regime == MarketRegime.FLAT:
            regime_factor = 1.3  # Larger in flat markets
        
        base_percentage *= regime_factor
        
        # Calculate final order size
        optimal_order_size = effective_balance * base_percentage
        
        # Ensure reasonable bounds (10% to 40% of TOTAL effective balance) - MUCH LARGER!
        optimal_order_size = np.clip(optimal_order_size, effective_balance * 0.10, effective_balance * 0.40)
        
        return optimal_order_size
    
    def _calculate_optimal_risk_parameters(self, current_price: float) -> Dict[str, float]:
        """Calculate optimal stop-loss and take-profit based on market conditions"""
        
        if not hasattr(self, 'current_candle') or self.current_candle is None:
            return {
                'stop_loss': self.config.stop_loss_threshold,
                'take_profit': self.config.take_profit_threshold
            }
        
        # Calculate current volatility
        high_low_range = (self.current_candle['high'] - self.current_candle['low']) / current_price
        
        # Base risk parameters - Asymmetric approach (favor profits)
        base_stop_loss = 0.01  # 1%
        base_take_profit = 0.02  # 2%
        
        # Adjust based on volatility
        if high_low_range > 0.03:  # Very high volatility
            stop_loss = base_stop_loss * 2.0  # 2%
            take_profit = base_take_profit * 1.5  # 3%
        elif high_low_range > 0.02:  # High volatility
            stop_loss = base_stop_loss * 1.5  # 1.5%
            take_profit = base_take_profit * 1.3  # 2.6%
        elif high_low_range > 0.01:  # Medium volatility
            stop_loss = base_stop_loss * 1.2  # 1.2%
            take_profit = base_take_profit * 1.1  # 2.2%
        elif high_low_range > 0.005:  # Low volatility
            stop_loss = base_stop_loss * 0.8  # 0.8%
            take_profit = base_take_profit * 0.9  # 1.8%
        else:  # Very low volatility
            stop_loss = base_stop_loss * 0.6  # 0.6%
            take_profit = base_take_profit * 0.8  # 1.6%
        
        # Adjust based on prediction if available
        if hasattr(self, 'last_prediction') and self.last_prediction:
            prediction = self.last_prediction
            
            # Confidence adjustment (higher confidence = tighter stops)
            confidence_factor = 0.8 + prediction.confidence * 0.4  # 0.8x to 1.2x
            stop_loss *= confidence_factor
            take_profit *= confidence_factor
            
            # Trend strength adjustment (stronger trends = wider stops)
            trend_factor = 1.0 + abs(prediction.trend_strength) * 0.3  # 1.0x to 1.3x
            stop_loss *= trend_factor
            take_profit *= trend_factor
        
        return {
            'stop_loss': np.clip(stop_loss, 0.005, 0.03),  # 0.5% to 3%
            'take_profit': np.clip(take_profit, 0.01, 0.05)  # 1% to 5%
        }
    
    def _calculate_volatility_adjustment(self, candle: pd.Series) -> float:
        """Calculate spread adjustment based on price volatility"""
        try:
            # Calculate recent volatility (last 20 candles)
            high_low_range = (candle['high'] - candle['low']) / candle['close']
            
            # Normalize to typical BTC volatility (0.5% to 5%)
            if high_low_range < 0.005:  # Low volatility
                return 0.8  # Tighter spreads
            elif high_low_range > 0.03:  # High volatility
                return 1.5  # Wider spreads
            else:
                return 1.0  # Normal spreads
        except:
            return 1.0
    
    def _calculate_support_resistance_adjustment(self, current_price: float, candle: pd.Series) -> float:
        """Calculate spread adjustment based on proximity to support/resistance"""
        try:
            # Simple support/resistance calculation
            recent_high = candle['high']  # Use current candle high as resistance
            recent_low = candle['low']    # Use current candle low as support
            
            # Calculate distance to support and resistance
            distance_to_resistance = (recent_high - current_price) / current_price
            distance_to_support = (current_price - recent_low) / current_price
            
            # If price is near support or resistance, widen spreads
            min_distance = min(distance_to_resistance, distance_to_support)
            
            if min_distance < 0.001:  # Very close to S/R
                return 1.3  # Wider spreads
            elif min_distance < 0.005:  # Close to S/R
                return 1.1  # Slightly wider spreads
            else:
                return 1.0  # Normal spreads
        except:
            return 1.0
    
    def _calculate_trend_adjustment(self, candle: pd.Series) -> float:
        """Calculate spread adjustment based on trend strength"""
        try:
            # Simple trend calculation using price momentum
            if hasattr(self, 'previous_close') and self.previous_close:
                price_change = (candle['close'] - self.previous_close) / self.previous_close
                
                # Strong trend = wider spreads
                if abs(price_change) > 0.01:  # >1% move
                    return 1.2  # Wider spreads
                elif abs(price_change) > 0.005:  # >0.5% move
                    return 1.1  # Slightly wider spreads
                else:
                    return 1.0  # Normal spreads
            
            self.previous_close = candle['close']
            return 1.0
        except:
            return 1.0
    
    def _calculate_position_adjustment(self, current_price: float) -> float:
        """Calculate spread adjustment based on current position"""
        try:
            if self.position.size == 0:
                return 1.0  # Neutral position = normal spreads
            
            # Calculate position size as percentage of max
            max_position_value = self.config.get_max_position_value()
            current_position_value = abs(self.position.size * current_price)
            position_ratio = current_position_value / max_position_value
            
            # Larger position = wider spreads (risk management) - Much more aggressive
            if position_ratio > 0.9:  # >90% of max position
                return 1.3  # Wider spreads only at very high utilization
            elif position_ratio > 0.7:  # >70% of max position
                return 1.1  # Slightly wider spreads
            elif position_ratio > 0.5:  # >50% of max position
                return 1.05  # Minimal spread increase
            else:
                return 1.0  # Normal spreads for most positions
        except:
            return 1.0
    
    def _calculate_volume_adjustment(self, candle: pd.Series) -> float:
        """Calculate spread adjustment based on volume"""
        try:
            # Simple volume analysis (if volume data available)
            if 'volume' in candle and candle['volume'] > 0:
                # Normalize volume (this is simplified)
                volume_factor = min(2.0, max(0.5, candle['volume'] / 1000))  # Arbitrary normalization
                
                # High volume = tighter spreads (more liquidity)
                if volume_factor > 1.5:
                    return 0.9  # Tighter spreads
                elif volume_factor < 0.7:
                    return 1.1  # Wider spreads
                else:
                    return 1.0  # Normal spreads
            else:
                return 1.0
        except:
            return 1.0
    
    def check_rebalancing(self, current_price: float, params: Dict[str, float]):
        """Check if position needs rebalancing and execute if necessary"""
        max_position_value = self.config.get_max_position_value()
        current_position_value = abs(self.position.size * current_price) if self.position.size != 0 else 0
        position_ratio = current_position_value / max_position_value
        
        # If position exceeds rebalance threshold, force rebalancing
        if position_ratio > self.config.rebalance_threshold:
            print(f"REBALANCING: Position ratio {position_ratio:.2f} exceeds threshold {self.config.rebalance_threshold}")
            
            # Cancel all existing orders
            self.orders.clear()
            
            # Calculate rebalancing order - Target much higher position utilization
            target_position_value = max_position_value * 0.8  # Target 80% of max position (much higher!)
            target_position_size = target_position_value / current_price
            
            if self.position.size > 0:  # Long position
                if self.position.size > target_position_size:
                    # Need to sell to reduce position
                    sell_size = self.position.size - target_position_size
                    sell_price = current_price * (1 + params['spread'] * 0.5)  # Slightly above market
                    
                    order_id = self.generate_order_id()
                    order = Order(
                        id=order_id,
                        side='sell',
                        price=sell_price,
                        size=sell_size,
                        timestamp=self.current_candle.name
                    )
                    self.orders[order_id] = order
                    print(f"  -> Placed rebalancing sell order: {sell_size:.6f} BTC at ${sell_price:.2f}")
                    
            elif self.position.size < 0:  # Short position
                if abs(self.position.size) > target_position_size:
                    # Need to buy to reduce position
                    buy_size = abs(self.position.size) - target_position_size
                    buy_price = current_price * (1 - params['spread'] * 0.5)  # Slightly below market
                    
                    order_id = self.generate_order_id()
                    order = Order(
                        id=order_id,
                        side='buy',
                        price=buy_price,
                        size=buy_size,
                        timestamp=self.current_candle.name
                    )
                    self.orders[order_id] = order
                    print(f"  -> Placed rebalancing buy order: {buy_size:.6f} BTC at ${buy_price:.2f}")
    
    def check_risk_management(self, current_price: float):
        """Check for dynamic stop loss and take profit conditions"""
        if self.position.size == 0:
            return
        
        # Calculate current PnL percentage
        if self.position.size > 0:  # Long position
            pnl_pct = (current_price - self.position.avg_price) / self.position.avg_price
        else:  # Short position
            pnl_pct = (self.position.avg_price - current_price) / self.position.avg_price
        
        # Use fixed risk management thresholds from config
        stop_loss_threshold = self.config.stop_loss_threshold
        take_profit_threshold = self.config.take_profit_threshold
        
        # Stop loss check
        if pnl_pct < -stop_loss_threshold:
            print(f"STOP LOSS triggered: {pnl_pct:.2%} loss")
            # Close entire position at market price
            self.close_position_at_market(current_price, "stop_loss")
        
        # Take profit check
        elif pnl_pct > take_profit_threshold:
            print(f"TAKE PROFIT triggered: {pnl_pct:.2%} gain")
            # Close entire position at market price
            self.close_position_at_market(current_price, "take_profit")
    
    def close_position_at_market(self, current_price: float, reason: str):
        """Close entire position at market price"""
        if self.position.size == 0:
            return
        
        # Calculate PnL
        if self.position.size > 0:  # Long position
            pnl = (current_price - self.position.avg_price) * self.position.size
        else:  # Short position
            pnl = (self.position.avg_price - current_price) * abs(self.position.size)
        
        # Calculate fee for closing position
        FEE_RATE = 0.0002  # OKX futures fee
        position_value = current_price * abs(self.position.size)
        fee = position_value * FEE_RATE
        
        # Update balance and realized PnL (deduct fee)
        self.balance += pnl - fee
        self.position.realized_pnl += pnl
        
        # Record trade
        trade = Trade(
            timestamp=self.current_candle.name,
            side='sell' if self.position.size > 0 else 'buy',
            price=current_price,
            size=abs(self.position.size),
            pnl=pnl,
            fee=fee,
            order_id=f"{reason}_close"
        )
        self.trades.append(trade)
        
        # Reset position
        self.position.size = 0
        self.position.avg_price = 0.0
        
        # Cancel all existing orders
        self.orders.clear()
    
    def simulate_price_movement(self, candle: pd.Series, params: Dict[str, float]):
        """Simulate realistic price movement through the candle and execute orders"""
        # Generate realistic price path through the candle
        price_path = self.generate_price_path(candle)
        
        # Process orders at each price level in the path
        for price in price_path:
            self.process_orders_at_price(price)
    
    def generate_price_path(self, candle: pd.Series) -> List[float]:
        """Generate realistic price path through the candle"""
        open_price = candle['open']
        high_price = candle['high']
        low_price = candle['low']
        close_price = candle['close']
        
        # Determine price movement direction
        price_range = high_price - low_price
        if price_range == 0:
            return [open_price]  # No movement
        
        # Generate multiple price points based on volatility
        num_points = max(5, min(20, int(price_range / (open_price * 0.001))))  # 5-20 points based on volatility
        
        # Create realistic price path
        price_path = []
        
        # Start at open
        current_price = open_price
        price_path.append(current_price)
        
        # Generate intermediate points
        for i in range(1, num_points - 1):
            # Calculate target price (weighted towards close)
            progress = i / (num_points - 1)
            
            # Add some randomness to the path
            random_factor = np.random.normal(0, price_range * 0.1)
            
            # Interpolate between open and close with some randomness
            target_price = open_price + (close_price - open_price) * progress + random_factor
            
            # Ensure we stay within high/low bounds
            target_price = np.clip(target_price, low_price, high_price)
            
            # Add small random movement
            movement = np.random.normal(0, price_range * 0.05)
            current_price = np.clip(target_price + movement, low_price, high_price)
            
            price_path.append(current_price)
        
        # End at close
        price_path.append(close_price)
        
        return price_path
    
    def place_order_web(self, current_price: float, params: Dict[str, float]):
        """Place a realistic order web around current price"""
        # Cancel old orders
        self.cancel_expired_orders()
        
        # Get the two-tier spread system
        bid_ask_spread = params['bid_ask_spread']
        web_spacing = params['web_spacing']
        base_order_size = params['order_size']
        
        # Position-aware order placement
        max_position_value = self.config.get_max_position_value()
        current_position_value = abs(self.position.size * current_price) if self.position.size != 0 else 0
        remaining_capacity = max_position_value - current_position_value
        
        # Only place orders if we have sufficient capacity
        if remaining_capacity < max_position_value * 0.1:
            return  # Not enough capacity
        
        # Create order web with multiple levels using classic market making approach
        web_levels = self.calculate_web_levels(current_price, bid_ask_spread, web_spacing, params['max_orders'])
        
        # PROPER MARKET MAKING: Only place orders to reduce position or when neutral
        current_position = self.position.size
        
        if current_position > 0:
            # Long position - only place SELL orders to reduce position
            for i, (price, size_multiplier) in enumerate(web_levels['sell']):
                # Calculate size based on position reduction
                max_reduction = current_position * 0.3  # Max 30% of position per order
                order_size = min(base_order_size * size_multiplier, max_reduction)
                
                if order_size < 0.001:
                    continue
                    
                order_id = self.generate_order_id()
                order = Order(
                    id=order_id,
                    side='sell',
                    price=price,
                    size=order_size,
                    timestamp=self.current_candle.name
                )
                self.orders[order_id] = order
                
        elif current_position < 0:
            # Short position - only place BUY orders to reduce position
            for i, (price, size_multiplier) in enumerate(web_levels['buy']):
                # Calculate size based on position reduction
                max_reduction = abs(current_position) * 0.3  # Max 30% of position per order
                order_size = min(base_order_size * size_multiplier, max_reduction)
                
                if order_size < 0.001:
                    continue
                    
                order_id = self.generate_order_id()
                order = Order(
                    id=order_id,
                    side='buy',
                    price=price,
                    size=order_size,
                    timestamp=self.current_candle.name
                )
                self.orders[order_id] = order
                
        else:
            # Neutral position - place both buy and sell orders (but smaller)
            for side in ['buy', 'sell']:
                for i, (price, size_multiplier) in enumerate(web_levels[side]):
                    order_size = base_order_size * size_multiplier * 0.5  # Smaller when neutral
                    
                    if order_size < 0.001:
                        continue
                        
                    order_id = self.generate_order_id()
                    order = Order(
                        id=order_id,
                        side=side,
                        price=price,
                        size=order_size,
                        timestamp=self.current_candle.name
                    )
                    self.orders[order_id] = order
    
    def calculate_web_levels(self, current_price: float, bid_ask_spread: float, web_spacing: float, max_orders: int) -> Dict[str, List[Tuple[float, float]]]:
        """Calculate realistic order web levels with classic market making approach"""
        web_levels = {'buy': [], 'sell': []}
        
        # CLASSIC MARKET MAKING APPROACH:
        # 1. Closest orders use tight bid-ask spread
        # 2. Further orders use wider web spacing
        
        for i in range(max_orders):
            if i == 0:
                # First level: Use tight bid-ask spread
                buy_price = current_price * (1 - bid_ask_spread * 0.5)  # Half the bid-ask spread below
                sell_price = current_price * (1 + bid_ask_spread * 0.5)  # Half the bid-ask spread above
            else:
                # Subsequent levels: Use web spacing
                buy_price = current_price * (1 - bid_ask_spread * 0.5 - i * web_spacing)
                sell_price = current_price * (1 + bid_ask_spread * 0.5 + i * web_spacing)
            
            # Size scaling: Larger orders further from market (inventory management)
            size_multiplier = 1.0 + (i * 0.2)  # 20% increase per level
            
            web_levels['buy'].append((buy_price, size_multiplier))
            web_levels['sell'].append((sell_price, size_multiplier))
        
        return web_levels
    
    def cancel_expired_orders(self):
        """Cancel orders that have exceeded their lifetime"""
        current_time = self.current_candle.name
        expired_orders = []
        
        for order_id, order in self.orders.items():
            if not order.filled:
                age = (current_time - order.timestamp).total_seconds() / 180  # 3-minute candles
                if age > self.config.order_lifetime:
                    expired_orders.append(order_id)
        
        for order_id in expired_orders:
            del self.orders[order_id]
    
    def process_candle(self, candle: pd.Series, prediction=None):
        """Process a single candle with realistic market making simulation"""
        # Input validation
        if candle is None or candle.empty:
            return
        
        if 'close' not in candle or pd.isna(candle['close']) or candle['close'] <= 0:
            return
        
        self.current_candle = candle
        
        # Update price history for support/resistance calculation
        self.price_history.append(candle['close'])
        if len(self.price_history) > 100:  # Keep last 100 prices
            self.price_history = self.price_history[-100:]
        
        # Store last prediction for risk management
        if prediction:
            self.last_prediction = prediction
        
        # DEBUG: Print candle info for last 100 candles
        candle_index = len(self.balance_history) + 1
        if candle_index > 14900:  # Last 100 candles
            print(f"\n=== CANDLE {candle_index} ===")
            print(f"Price: ${candle['close']:.2f} | High: ${candle['high']:.2f} | Low: ${candle['low']:.2f}")
            print(f"Current Position: {self.position.size:.4f} BTC | Balance: ${self.balance:.2f}")
        
        # Calculate adaptive spreads based on market conditions (classic market making)
        adaptive_spreads = self.calculate_adaptive_spread(candle['close'], candle, prediction)
        
        # Calculate dynamic parameters with adaptive spreads
        params = self.calculate_dynamic_parameters(prediction, candle['close'])
        params['bid_ask_spread'] = adaptive_spreads['bid_ask_spread']  # Tight bid-ask spread
        params['web_spacing'] = adaptive_spreads['web_spacing']  # Wider web spacing
        
        # DEBUG: Print parameters for last 100 candles
        if candle_index > 14900:
            print(f"PARAMETERS:")
            print(f"  Order Size: {params['order_size']:.4f} BTC (${params['order_size_usdt']:.2f})")
            print(f"  Max Orders: {params['max_orders']}")
            print(f"  Bid-Ask Spread: {params['bid_ask_spread']:.4f} ({params['bid_ask_spread']*100:.2f}%)")
            print(f"  Web Spacing: {params['web_spacing']:.4f} ({params['web_spacing']*100:.2f}%)")
            print(f"  Prediction: {prediction.regime.value if prediction else 'None'}")
            print(f"  Confidence: {prediction.confidence:.2f}" if prediction else "  Confidence: None")
        
        # Check if we need to rebalance position
        self.check_rebalancing(candle['close'], params)
        
        # Simulate realistic price movement through the candle
        self.simulate_price_movement(candle, params)
        
        # Place new order web (only if we have room)
        self.place_order_web(candle['close'], params)
        
        # DEBUG: Print orders for last 100 candles
        if candle_index > 14900:
            print(f"ORDERS PLACED: {len(self.orders)}")
            for order_id, order in list(self.orders.items())[:5]:  # Show first 5 orders
                print(f"  {order.side.upper()}: {order.size:.4f} BTC @ ${order.price:.2f}")
        
        # Update position PnL
        self.update_position_pnl(candle['close'])
        
        # Check for stop loss and take profit
        self.check_risk_management(candle['close'])
        
        # Record performance metrics with bid-ask spread (for graph)
        self.record_metrics(adaptive_spreads['bid_ask_spread'])
    
    def process_orders_at_price(self, price: float):
        """Process all orders at a given price with realistic execution"""
        filled_orders = []
        
        # DEBUG: Print price movement for last 100 candles
        candle_index = len(self.balance_history) + 1
        if candle_index > 14900:
            print(f"PRICE MOVEMENT: ${price:.2f}")
        
        for order_id, order in self.orders.items():
            if order.filled:
                continue
            
            # Check if order should be filled
            should_fill = False
            if order.side == 'buy' and price <= order.price:
                should_fill = True
            elif order.side == 'sell' and price >= order.price:
                should_fill = True
            
            if should_fill:
                # Buy order gets filled when price goes below or equal to order price
                order.filled = True
                order.fill_price = order.price  # Fill at order price, not market price
                order.fill_timestamp = self.current_candle.name
                filled_orders.append(order)
                
                # DEBUG: Print order execution for last 100 candles
                if candle_index > 14900:
                    print(f"  EXECUTED: {order.side.upper()} {order.size:.4f} BTC @ ${order.price:.2f} (fill: ${price:.2f})")
        
        # Execute filled orders
        for order in filled_orders:
            self.execute_order(order)
    
    def execute_order(self, order: Order):
        """Execute a filled order with proper long/short position handling and fee calculation"""
        # OKX futures fee: 0.0002 (0.02%) per trade
        FEE_RATE = 0.0002
        
        # Calculate fee for this order
        order_value = order.fill_price * order.size
        fee = order_value * FEE_RATE
        
        # Deduct fee from balance immediately
        self.balance -= fee
        
        # DEBUG: Print order execution for last 100 candles
        candle_index = len(self.balance_history) + 1
        if candle_index > 14900:
            print(f"ORDER EXECUTED: {order.side.upper()} {order.size:.4f} BTC @ ${order.fill_price:.2f}")
            print(f"  Fee: ${fee:.2f} | Order Value: ${order_value:.2f}")
            print(f"  Position Before: {self.position.size:.4f} BTC @ ${self.position.avg_price:.2f}")
        
        # Calculate PnL
        pnl = 0.0
        
        if order.side == 'buy':
            # Buying increases position (can go from short to long)
            if self.position.size == 0:
                # First buy - set average price
                self.position.avg_price = order.fill_price
                self.position.size = order.size
            elif self.position.size > 0:
                # Additional buy on long position - update average price
                total_value = self.position.avg_price * self.position.size + order.fill_price * order.size
                self.position.size += order.size
                self.position.avg_price = total_value / self.position.size if self.position.size > 0 else 0.0
            else:
                # Buying to cover short position
                if abs(self.position.size) <= order.size:
                    # Fully covering short position
                    pnl = (self.position.avg_price - order.fill_price) * abs(self.position.size)
                    self.position.realized_pnl += pnl
                    self.balance += pnl
                    self.position.size = order.size - abs(self.position.size)
                    if self.position.size > 0:
                        self.position.avg_price = order.fill_price
                    else:
                        self.position.size = 0
                        self.position.avg_price = 0.0
                else:
                    # Partially covering short position
                    pnl = (self.position.avg_price - order.fill_price) * order.size
                    self.position.realized_pnl += pnl
                    self.balance += pnl
                    self.position.size += order.size  # Still negative, but less negative
            
        else:  # sell
            # Selling decreases position (can go from long to short)
            if self.position.size == 0:
                # First sell - start short position
                self.position.avg_price = order.fill_price
                self.position.size = -order.size
            elif self.position.size > 0:
                # Selling from long position
                if self.position.size <= order.size:
                    # Fully closing long position
                    pnl = (order.fill_price - self.position.avg_price) * self.position.size
                    self.position.realized_pnl += pnl
                    self.balance += pnl
                    remaining_size = order.size - self.position.size
                    if remaining_size > 0:
                        # Start short position with remaining size
                        self.position.size = -remaining_size
                        self.position.avg_price = order.fill_price
                    else:
                        self.position.size = 0
                        self.position.avg_price = 0.0
                else:
                    # Partially closing long position
                    pnl = (order.fill_price - self.position.avg_price) * order.size
                    self.position.realized_pnl += pnl
                    self.balance += pnl
                    self.position.size -= order.size
            else:
                # Additional sell on short position - update average price
                total_value = abs(self.position.avg_price * self.position.size) + order.fill_price * order.size
                self.position.size -= order.size  # More negative
                self.position.avg_price = total_value / abs(self.position.size) if abs(self.position.size) > 0 else 0.0
        
        # Safety checks - use dynamic max position size
        max_position_value = self.config.get_max_position_value()
        current_price = self.current_candle['close'] if self.current_candle is not None else 100000  # Fallback price
        max_position_size = max_position_value / current_price if current_price > 0 else 0
        
        if abs(self.position.size) > max_position_size:
            print(f"WARNING: Position size {self.position.size:.6f} exceeds max {max_position_size:.6f}")
            self.position.size = np.clip(self.position.size, -max_position_size, max_position_size)
        
        if abs(pnl) > self.config.start_balance:
            print(f"WARNING: Large PnL detected: ${pnl:,.2f}")
            pnl = np.clip(pnl, -self.config.start_balance, self.config.start_balance)
        
        # Only record trade if we actually realized PnL (closed a position)
        if pnl != 0.0:
            trade = Trade(
                timestamp=order.fill_timestamp,
                side=order.side,
                price=order.fill_price,
                size=order.size,
                pnl=pnl,
                fee=fee,
                order_id=order.id
            )
            self.trades.append(trade)
    
    def update_position_pnl(self, current_price: float):
        """Update unrealized PnL"""
        if self.position.size != 0:
            # Calculate unrealized PnL (simple approach)
            self.position.unrealized_pnl = (current_price - self.position.avg_price) * self.position.size
        else:
            self.position.unrealized_pnl = 0.0
        
        # Safety check to prevent extreme values
        if abs(self.position.unrealized_pnl) > self.config.start_balance * 2:
            print(f"WARNING: Extreme unrealized PnL detected: ${self.position.unrealized_pnl:,.2f}")
            self.position.unrealized_pnl = np.clip(self.position.unrealized_pnl, 
                                                  -self.config.start_balance * 2, 
                                                  self.config.start_balance * 2)
    
    def record_metrics(self, current_spread: float):
        """Record performance metrics"""
        self.balance_history.append(self.balance)
        self.position_history.append(self.position.size)
        self.pnl_history.append(self.position.realized_pnl + self.position.unrealized_pnl)
        self.spread_history.append(current_spread)
        self.order_count_history.append(len([o for o in self.orders.values() if not o.filled]))
    
    def run_backtest(self, data: pd.DataFrame, predictions: List = None) -> Dict:
        """Run the complete backtest"""
        print(f"Starting backtest with {len(data)} candles...")
        print(f"Initial balance: ${self.config.start_balance:,.2f}")
        
        # Initialize
        self.balance = self.config.start_balance
        self.position = Position()
        self.orders = {}
        self.trades = []
        self.balance_history = []
        self.position_history = []
        self.pnl_history = []
        self.spread_history = []
        self.order_count_history = []
        
        # Reset instance variables between runs
        self.order_counter = 0
        self.current_candle = None
        self.previous_close = None
        self.debug_counter = 0
        
        # Process each candle
        for i, (timestamp, candle) in enumerate(data.iterrows()):
            if i % 1000 == 0:
                print(f"Processing candle {i+1}/{len(data)}")
            
            prediction = predictions[i] if predictions and i < len(predictions) else None
            self.process_candle(candle, prediction)
        
        # Calculate final metrics
        final_balance = self.balance + self.position.unrealized_pnl
        total_return = (final_balance - self.config.start_balance) / self.config.start_balance
        
        # Calculate additional metrics
        metrics = self.calculate_performance_metrics()
        
        print(f"\nBacktest completed!")
        print(f"Final balance: ${final_balance:,.2f}")
        print(f"Total return: {total_return:.2%}")
        print(f"Total trades: {len(self.trades)}")
        
        return {
            'final_balance': final_balance,
            'total_return': total_return,
            'total_trades': len(self.trades),
            'metrics': metrics,
            'trades': self.trades,
            'balance_history': self.balance_history,
            'position_history': self.position_history,
            'pnl_history': self.pnl_history,
            'spread_history': self.spread_history,
            'order_count_history': self.order_count_history
        }
    
    def cleanup(self):
        """Clean up resources and reset state"""
        # Clear all data structures
        self.orders.clear()
        self.trades.clear()
        self.balance_history.clear()
        self.position_history.clear()
        self.pnl_history.clear()
        self.spread_history.clear()
        self.order_count_history.clear()
        
        # Reset instance variables
        self.order_counter = 0
        self.current_candle = None
        self.previous_close = None
        self.debug_counter = 0
        self.position = Position()
        self.balance = self.config.start_balance
    
    def calculate_performance_metrics(self) -> Dict:
        """Calculate comprehensive performance metrics"""
        if not self.trades:
            return {}
        
        # Basic metrics
        total_trades = len(self.trades)
        winning_trades = len([t for t in self.trades if t.pnl > 0])
        losing_trades = len([t for t in self.trades if t.pnl < 0])
        
        win_rate = winning_trades / total_trades if total_trades > 0 else 0
        
        # PnL metrics (including fees)
        total_pnl = sum(t.pnl for t in self.trades)
        total_fees = sum(t.fee for t in self.trades)
        net_pnl = total_pnl - total_fees  # Net PnL after fees
        
        avg_win = np.mean([t.pnl for t in self.trades if t.pnl > 0]) if winning_trades > 0 else 0
        avg_loss = np.mean([t.pnl for t in self.trades if t.pnl < 0]) if losing_trades > 0 else 0
        
        # Risk metrics
        max_drawdown = self.calculate_max_drawdown()
        sharpe_ratio = self.calculate_sharpe_ratio()
        
        # Volume metrics
        total_volume = sum(t.size for t in self.trades)
        avg_trade_size = total_volume / total_trades if total_trades > 0 else 0
        
        # Calculate profit factor with better handling
        if losing_trades > 0 and avg_loss != 0:
            profit_factor = abs(avg_win * winning_trades / (avg_loss * losing_trades))
        else:
            profit_factor = float('inf')
        
        # Add debugging info
        print(f"\nDEBUG: Profit Factor Calculation:")
        print(f"  Winning trades: {winning_trades}, Avg win: ${avg_win:.4f}")
        print(f"  Losing trades: {losing_trades}, Avg loss: ${avg_loss:.4f}")
        print(f"  Total PnL: ${total_pnl:.2f}")
        print(f"  Total Fees: ${total_fees:.2f}")
        print(f"  Net PnL: ${net_pnl:.2f}")
        print(f"  Fee Impact: {total_fees/total_pnl*100:.1f}% of gross PnL" if total_pnl > 0 else "  Fee Impact: N/A (negative PnL)")
        print(f"  Profit factor: {profit_factor:.2f}")
        
        return {
            'total_trades': total_trades,
            'winning_trades': winning_trades,
            'losing_trades': losing_trades,
            'win_rate': win_rate,
            'total_pnl': total_pnl,
            'total_fees': total_fees,
            'net_pnl': net_pnl,
            'avg_win': avg_win,
            'avg_loss': avg_loss,
            'profit_factor': profit_factor,
            'max_drawdown': max_drawdown,
            'sharpe_ratio': sharpe_ratio,
            'total_volume': total_volume,
            'avg_trade_size': avg_trade_size
        }
    
    def calculate_max_drawdown(self) -> float:
        """Calculate maximum drawdown"""
        if not self.pnl_history:
            return 0.0
        
        peak = self.pnl_history[0]
        max_dd = 0.0
        
        for pnl in self.pnl_history:
            if pnl > peak:
                peak = pnl
            dd = (peak - pnl) / peak if peak > 0 else 0
            max_dd = max(max_dd, dd)
        
        return max_dd
    
    def calculate_sharpe_ratio(self) -> float:
        """Calculate Sharpe ratio"""
        if len(self.pnl_history) < 2:
            return 0.0
        
        returns = np.diff(self.pnl_history)
        if len(returns) == 0:
            return 0.0
        
        avg_return = np.mean(returns)
        std_return = np.std(returns)
        
        return avg_return / std_return if std_return > 0 else 0.0
    
    def plot_results(self, results: Dict, save_path: str = None):
        """Plot backtest results"""
        fig, axes = plt.subplots(3, 2, figsize=(15, 12))
        fig.suptitle('Market Making Backtest Results', fontsize=16)
        
        # Balance history
        axes[0, 0].plot(results['balance_history'])
        axes[0, 0].set_title('Balance History')
        axes[0, 0].set_ylabel('Balance (USDT)')
        axes[0, 0].grid(True)
        
        # PnL history
        axes[0, 1].plot(results['pnl_history'])
        axes[0, 1].set_title('PnL History')
        axes[0, 1].set_ylabel('PnL (USDT)')
        axes[0, 1].grid(True)
        
        # Position history
        axes[1, 0].plot(results['position_history'])
        axes[1, 0].set_title('Position History')
        axes[1, 0].set_ylabel('Position Size (BTC)')
        axes[1, 0].grid(True)
        
        # Spread history
        axes[1, 1].plot(results['spread_history'])
        axes[1, 1].set_title('Spread History')
        axes[1, 1].set_ylabel('Spread (%)')
        axes[1, 1].grid(True)
        
        # Order count history
        axes[2, 0].plot(results['order_count_history'])
        axes[2, 0].set_title('Active Orders History')
        axes[2, 0].set_ylabel('Number of Orders')
        axes[2, 0].grid(True)
        
        # Trade distribution
        if results['trades']:
            pnls = [t.pnl for t in results['trades']]
            axes[2, 1].hist(pnls, bins=50, alpha=0.7)
            axes[2, 1].set_title('Trade PnL Distribution')
            axes[2, 1].set_xlabel('PnL (USDT)')
            axes[2, 1].set_ylabel('Frequency')
            axes[2, 1].grid(True)
        
        plt.tight_layout()
        
        if save_path:
            plt.savefig(save_path, dpi=300, bbox_inches='tight')
            print(f"Results plot saved to {save_path}")
        
        plt.show()

def run_market_making_backtest(data_file: str, config: MarketMakingConfig = None, 
                              use_predictions: bool = True) -> Dict:
    """Run a complete market making backtest"""
    
    # Load data
    print(f"Loading data from {data_file}...")
    df = pd.read_csv(data_file, index_col='timestamp', parse_dates=True)
    print(f"Loaded {len(df)} candles")
    
    # Create config if not provided
    if config is None:
        config = MarketMakingConfig()
    
    # Create backtest instance
    backtest = MarketMakingBacktest(config)
    
    # Load predictions if requested
    predictions = None
    if use_predictions:
        try:
            # Try to load predictions from the same directory
            predictions_file = data_file.replace('historical_', 'single_tf_predictions_')
            if os.path.exists(predictions_file):
                predictions_df = pd.read_csv(predictions_file)
                predictions = []
                for _, row in predictions_df.iterrows():
                    # Convert regime string back to MarketRegime enum
                    regime_map = {
                        'flat': MarketRegime.FLAT,
                        'trending_up': MarketRegime.TRENDING_UP,
                        'trending_down': MarketRegime.TRENDING_DOWN,
                        'volatile': MarketRegime.VOLATILE,
                        'breakout': MarketRegime.BREAKOUT
                    }
                    
                    # Create a simple prediction object
                    class SimplePrediction:
                        def __init__(self, regime, volatility_score, trend_strength, confidence, recommended_action, timestamp):
                            self.regime = regime
                            self.volatility_score = volatility_score
                            self.trend_strength = trend_strength
                            self.confidence = confidence
                            self.recommended_action = recommended_action
                            self.timestamp = timestamp
                    
                    prediction = SimplePrediction(
                        regime=regime_map.get(row['regime'], MarketRegime.FLAT),
                        volatility_score=row['volatility_score'],
                        trend_strength=row['trend_strength'],
                        confidence=row['confidence'],
                        recommended_action=row['recommended_action'],
                        timestamp=pd.to_datetime(row['timestamp'])
                    )
                    predictions.append(prediction)
                print(f"Loaded {len(predictions)} predictions")
            else:
                print("No predictions file found, running without predictions")
        except Exception as e:
            print(f"Error loading predictions: {e}")
            print("Running without predictions")
    
    # Run backtest
    results = backtest.run_backtest(df, predictions)
    
    # Print detailed results
    print("\n" + "=" * 60)
    print("DETAILED PERFORMANCE METRICS")
    print("=" * 60)
    
    metrics = results['metrics']
    for key, value in metrics.items():
        if isinstance(value, float):
            if 'rate' in key or 'ratio' in key:
                print(f"{key:20}: {value:.3f}")
            elif 'pnl' in key or 'balance' in key or 'fee' in key:
                print(f"{key:20}: ${value:,.2f}")
            else:
                print(f"{key:20}: {value:.4f}")
        else:
            print(f"{key:20}: {value}")
    
    # Plot results
    backtest.plot_results(results, 'market_making_backtest_results.png')
    
    return results


if __name__ == "__main__":
    # Example usage - Only balance and leverage are fixed!
    config = MarketMakingConfig(
        start_balance=50000.0,
        leverage=3.0
    )
    
    # Run backtest on 3min data
    results = run_market_making_backtest('historical_3min_BTC_30d.csv', config, use_predictions=True) 