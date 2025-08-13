#!/usr/bin/env python3
"""
Enhanced Market Making Bot Simulator with Dynamic Parameters
"""

import pandas as pd
import numpy as np
from dataclasses import dataclass
from typing import List, Dict, Optional, Tuple
from enum import Enum
from prediction_module import PredictionModule, MarketRegime, PredictionResult
from core.enums import Candle
from clients.okx import OKXClient
import datetime
import inspect
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.gridspec import GridSpec
import sys
from market_extremes_calculator import MarketExtremesCalculator
import configparser

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")

########################################################
    # E N U M S   A N D   D A T A C L A S S E S #
########################################################

class OrderType(Enum):
    BID = "bid"
    ASK = "ask"
    NONE = "none"

class PositionType(Enum):
    LONG = "long"
    SHORT = "short"

@dataclass
class Order:
    """Represents a single order"""
    order_id: int
    order_type: OrderType
    price: float
    size: float
    timestamp: pd.Timestamp
    executed: bool = False
    execution_price: Optional[float] = None
    execution_timestamp: Optional[pd.Timestamp] = None

########################################################
    # A C C U M U L A T I N G   P O S I T I O N S #
########################################################

@dataclass
class AccumulatingPosition:
    """Single accumulating position for market making"""
    total_size: float = 0.0  # Positive = long, negative = short
    avg_entry_price: float = 0.0
    total_cost: float = 0.0  # Total cost basis
    stop_loss_price: float = 0.0
    last_update_time: Optional[pd.Timestamp] = None
    realized_pnl: float = 0.0
    profit_deals: int = 0
    loss_deals: int = 0
    profit_deals_pnl: float = 0.0
    loss_deals_pnl: float = 0.0
    
    def is_long(self) -> bool:
        return self.total_size > 0
    
    def is_short(self) -> bool:
        return self.total_size < 0
    
    def is_flat(self) -> bool:
        return self.total_size == 0
    
    def get_pnl(self, current_price: float) -> float:
        """Calculate unrealized P&L"""
        if self.is_flat():
            return 0.0
        elif self.is_long():
            return (current_price - self.avg_entry_price) * self.total_size
        else:  # short
            return (self.avg_entry_price - current_price) * abs(self.total_size)
    
    def add_long(self, size: float, price: float, timestamp: pd.Timestamp):
        """Add to long position"""
        if self.is_short():
            # Close part/all of the existing short with up to 'size'
            short_before = abs(self.total_size)
            close_size = min(size, short_before)
            self._close_short(close_size, price)
            remaining_size = size - close_size
            if remaining_size > 0:
                # Only the leftover becomes a new long
                self._add_long(remaining_size, price)
        else:
            self._add_long(size, price)
        
        self.last_update_time = timestamp
    
    def add_short(self, size: float, price: float, timestamp: pd.Timestamp):
        """Add to short position"""
        if self.is_long():
            # Close part/all of the existing long with up to 'size'
            long_before = self.total_size
            close_size = min(size, long_before)
            self._close_long(close_size, price)
            remaining_size = size - close_size
            if remaining_size > 0:
                # Only the leftover becomes a new short
                self._add_short(remaining_size, price)
        else:
            self._add_short(size, price)
        
        self.last_update_time = timestamp
    
    def _add_long(self, size: float, price: float):
        """Add to existing long position"""
        if self.is_flat():
            # Starting new long position
            self.total_size = size
            self.avg_entry_price = price
            self.total_cost = size * price
        else:
            # Adding to existing long position
            total_cost = self.total_cost + (size * price)
            self.total_size += size
            self.avg_entry_price = total_cost / self.total_size
            self.total_cost = total_cost
    
    def _add_short(self, size: float, price: float):
        """Add to existing short position"""
        if self.is_flat():
            # Starting new short position
            self.total_size = -size
            self.avg_entry_price = price
            self.total_cost = size * price
        else:
            # Adding to existing short position
            total_cost = self.total_cost + (size * price)
            self.total_size -= size
            self.avg_entry_price = total_cost / abs(self.total_size)
            self.total_cost = total_cost
    
    def pnl_update(self, realized_pnl: float):
        if realized_pnl > 0:
            self.profit_deals += 1
            self.profit_deals_pnl += realized_pnl
        elif realized_pnl < 0:
            self.loss_deals += 1
            self.loss_deals_pnl += realized_pnl
        self.realized_pnl += realized_pnl

    def _close_long(self, size: float, price: float):
        """Close part of long position"""
        if size >= self.total_size:
            # Close entire position
            realized_pnl = (price - self.avg_entry_price) * self.total_size
            self.pnl_update(realized_pnl)
            self.total_size = 0.0
            self.avg_entry_price = 0.0
            self.total_cost = 0.0
        else:
            # Close partial position
            realized_pnl = (price - self.avg_entry_price) * size
            self.pnl_update(realized_pnl)
            close_ratio = size / self.total_size
            self.total_size -= size
            self.total_cost *= (1 - close_ratio)
            if self.total_size > 0:
                self.avg_entry_price = self.total_cost / self.total_size
            else:
                self.avg_entry_price = 0.0
                self.total_cost = 0.0
    
    def _close_short(self, size: float, price: float):
        """Close part of short position"""
        if size >= abs(self.total_size):
            # Close entire position
            # total_size is negative for shorts → use absolute size for correct sign
            realized_pnl = (self.avg_entry_price - price) * abs(self.total_size)
            self.pnl_update(realized_pnl)
            self.total_size = 0.0
            self.avg_entry_price = 0.0
            self.total_cost = 0.0
        else:
            # Close partial position
            realized_pnl = (self.avg_entry_price - price) * size
            self.pnl_update(realized_pnl)
            close_ratio = size / abs(self.total_size)
            self.total_size += size
            self.total_cost *= (1 - close_ratio)
            if self.total_size < 0:
                self.avg_entry_price = self.total_cost / abs(self.total_size)
            else:
                self.avg_entry_price = 0.0
                self.total_cost = 0.0
    
    def update_stop_loss(self, stop_loss_price: float):
        """Update stop loss price"""
        self.stop_loss_price = stop_loss_price
    
    def should_stop_loss(self, current_price: float) -> bool:
        """Check if stop loss should trigger"""
        if self.is_flat():
            return False
        elif self.is_long():
            return current_price <= self.stop_loss_price
        else:  # short
            return current_price >= self.stop_loss_price


########################################################
    # T R A D I N G   R E S U L T S #
########################################################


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
    regime_performance: Dict[MarketRegime, Dict[str, float]]


########################################################
    # M A R K E T   M A K I N G   S I M U L A T O R #
########################################################

class MarketMakingSimulator:
    """Enhanced Market Making Bot Simulator"""
    
    regime_multipliers = {
            MarketRegime.FLAT: {
                'bid_multiplier': 1.0,
                'ask_multiplier': 1.0,
                'profit_multiplier': 0.5,
                'bid_size_multiplier': 1.0,
                'ask_size_multiplier': 1.0
            },
            MarketRegime.TRENDING_UP: {
                'bid_multiplier': 0.8,  # Tighter bid spreads in uptrend
                'ask_multiplier': 1.5,  # Wider ask spreads in uptrend
                'profit_multiplier': 0.8,
                'bid_size_multiplier': 1.2,  # Larger sizes in trending markets
                'ask_size_multiplier': 0.8
            },
            MarketRegime.TRENDING_DOWN: {
                'bid_multiplier': 1.5,  # Wider bid spreads in downtrend
                'ask_multiplier': 0.8,  # Tighter ask spreads in downtrend
                'profit_multiplier': 0.8,
                'bid_size_multiplier': 0.8,
                'ask_size_multiplier': 1.2
            },
            MarketRegime.VOLATILE: {
                'bid_multiplier': 2.0,  # Much wider spreads in volatility
                'ask_multiplier': 2.0,
                'profit_multiplier': 1.5,
                'bid_size_multiplier': 0.6,
                'ask_size_multiplier': 0.6
            },
            MarketRegime.BREAKOUT: {
                'bid_multiplier': 3.0,  # Very wide spreads in breakout
                'ask_multiplier': 3.0,
                'profit_multiplier': 2.0,
                'bid_size_multiplier': 0.4,
                'ask_size_multiplier': 0.4
            }
        }
    
    def __init__(self, 
                 start_balance: float = 10000.0,
                 max_leverage: float = 3.0,
                 exchange_fee: float = 0.0002,
                 min_web_depth: int = 8,
                 max_web_depth: int = 24,
                 stop_loss_mode: bool = False,
                 use_regime: bool = False,
                 max_exposure_pct: float = 0.35,
                 inventory_skew_strength: float = 0.6,
                 trend_spread_influence: float = 0.5,
                 bb_spread_influence: float = 0.3,
                 candles: list[Candle] = None):
        """
        Initialize the market making simulator
        
        Args:
            start_balance: Starting balance in USD
            max_leverage: Maximum leverage allowed
            exchange_fee: Exchange fee per trade (0.0002 = 0.02%)
            min_web_depth: Minimum orders per side
            max_web_depth: Maximum orders per side
        """
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.start_balance = start_balance
        self.stop_loss_mode = stop_loss_mode
        self.use_regime = use_regime
        self.balance = start_balance
        self.max_leverage = max_leverage
        self.exchange_fee = exchange_fee
        self.min_web_depth = min_web_depth
        self.max_web_depth = max_web_depth
        self.last_executed_order = Order(order_id=0, order_type=OrderType.NONE, price=0.0, size=0.0, timestamp=pd.Timestamp.now())
        # Trading state
        self.bid_orders: List[Order] = []
        self.ask_orders: List[Order] = []
        self.position = AccumulatingPosition()  # Single accumulating position
        self.equity_curve: List[float] = [start_balance]
        
        # Order management
        self.next_order_id = 1
        self.next_trade_id = 1
        
        # Performance tracking
        self.peak_balance = start_balance
        self.current_drawdown = 0.0
        self.risk_widen = 1.0
        
        # Prediction module
        self.client = OKXClient(config['OKX'], config['SETTINGS']['COIN'])
        self.extremes_calc = MarketExtremesCalculator(self.client)
        self.prediction_module = PredictionModule(
            candles=candles, 
            tests=True,
            extremes_calculator=self.extremes_calc
        )
        self.set_prediction_module(self.prediction_module)
        
        # Market state tracking
        self.current_atr = 0.0
        self.bb_upper = 0.0
        self.bb_lower = 0.0
        self.bb_middle = 0.0
        self.bb_position = 0.0

        # Indicator-driven mode configuration
        self.max_exposure_pct = max(0.05, min(1.0, max_exposure_pct))
        self.inventory_skew_strength = max(0.0, min(1.0, inventory_skew_strength))
        self.trend_spread_influence = max(0.0, min(1.5, trend_spread_influence))
        self.bb_spread_influence = max(0.0, min(1.5, bb_spread_influence))
        
        # Regime tracking for sustainable parameter calculation
        self.current_regime: Optional[MarketRegime] = None
        self.trade_params: Optional[Dict[str, float]] = None
        
    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2025-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    def set_prediction_module(self, prediction_module: PredictionModule):
        """Set the prediction module for regime-based parameter calculation"""
        self.prediction_module = prediction_module
    
    def update_market_indicators(self, df: pd.DataFrame, candle_index: int):
        """Update market indicators for dynamic parameter calculation"""
        lookback_size = self.prediction_module.lookback_size if self.prediction_module else 120
        if candle_index < lookback_size:  # Need enough data for indicators
            return
            
        # Get ATR
        self.current_atr = df['atr_long'].iloc[candle_index]
        # self.print(f"ATR: {self.current_atr}")
        
        # Get Bollinger Bands
        self.bb_upper = df['bb_upper_long'].iloc[candle_index]
        self.bb_lower = df['bb_lower_long'].iloc[candle_index]
        self.bb_middle = (self.bb_upper + self.bb_lower) / 2
        
        # Get current price
        current_price = df['close'].iloc[candle_index]
        
        # Calculate BB position (0 = at lower band, 1 = at upper band)
        if (self.bb_upper - self.bb_lower) > 0:
            self.bb_position = (current_price - self.bb_lower) / (self.bb_upper - self.bb_lower)
        else:
            self.print(f"WTF: BB upper: {self.bb_upper}, BB lower: {self.bb_lower}")
        # self.print(f"BB position: {self.bb_position}")
    
    def calculate_dynamic_web_depth(self, volatility_score: float, trend_strength: float) -> int:
        """Calculate dynamic web depth based on market conditions"""
        
        # Base depth
        base_depth = self.min_web_depth
        
        # Increase depth for high volatility (more orders to capture moves)
        volatility_multiplier = 1.0 + volatility_score * 0.5  # 1.0 to 1.5x
        
        # Increase depth for strong trends (longer moves expected)
        trend_multiplier = 1.0 + abs(trend_strength) * 0.3  # 1.0 to 1.3x
        
        # Calculate final depth
        dynamic_depth = int(base_depth * volatility_multiplier * trend_multiplier)
        
        # Clamp to min/max
        return max(self.min_web_depth, min(self.max_web_depth, dynamic_depth))
    
    def calculate_trading_parameters(self, current_price: float, regime: MarketRegime, 
                                   volatility_score: float, trend_strength: float) -> Dict[str, float]:
        """Calculate dynamic trading parameters.
        If self.use_regime is True, use regime-based multipliers.
        Otherwise, derive spreads and sizes directly from indicators with risk management.
        """

        atr_multiplier = self.current_atr / current_price if self.current_atr > 0 else 0.001

        if self.use_regime:
            multipliers = self.regime_multipliers[regime]
            base_spread = atr_multiplier * 0.5
            bid_spread = base_spread * multipliers['bid_multiplier']
            ask_spread = base_spread * multipliers['ask_multiplier']
            profit_spread = base_spread * multipliers['profit_multiplier']
            profit_spread = max(profit_spread, self.exchange_fee * 4)
            max_position_value = self.balance * self.max_leverage
            base_order_size = max_position_value / current_price / self.max_web_depth
            web_depth = self.calculate_dynamic_web_depth(volatility_score, trend_strength)
            self.trade_params = {
                'bid_spread': bid_spread,
                'ask_spread': ask_spread,
                'profit_spread': profit_spread,
                'bid_size': base_order_size * multipliers['bid_size_multiplier'],
                'ask_size': base_order_size * multipliers['ask_size_multiplier'],
                'web_depth': web_depth
            }
            return

        # Indicator-driven mode (no regimes)
        base_spread = max(self.exchange_fee * 6, atr_multiplier * 0.6)
        bid_spread = base_spread
        ask_spread = base_spread

        # Volatility widens both sides (above 0.5 widens progressively)
        vol_widen = 1.0 + max(0.0, volatility_score - 0.5) * 0.8
        bid_spread *= vol_widen
        ask_spread *= vol_widen

        # Trend influence: widen side against the trend, tighten with trend
        # trend_strength in [-1, 1]
        if trend_strength >= 0:
            # Uptrend: bids tighter, asks wider
            bid_spread *= 1.0 - min(0.4, trend_strength * self.trend_spread_influence)
            ask_spread *= 1.0 + min(0.8, trend_strength * self.trend_spread_influence)
        else:
            # Downtrend: asks tighter, bids wider
            down = abs(trend_strength)
            ask_spread *= 1.0 - min(0.4, down * self.trend_spread_influence)
            bid_spread *= 1.0 + min(0.8, down * self.trend_spread_influence)

        # Bollinger position influence: near upper band widen asks, near lower widen bids
        bb_bias = (self.bb_position - 0.5) * 2.0  # [-1,1]
        if bb_bias >= 0:
            ask_spread *= 1.0 + min(0.6, bb_bias * self.bb_spread_influence)
        else:
            bid_spread *= 1.0 + min(0.6, abs(bb_bias) * self.bb_spread_influence)

        # Ensure take-profit covers round trip fees; scale with volatility for better RR
        vol_boost = 1.6 + 0.4 * max(0.0, volatility_score - 0.5)
        profit_spread = max(base_spread * vol_boost, self.exchange_fee * 10)

        # Risk management: cap exposure
        max_position_value = self.balance * self.max_leverage * self.max_exposure_pct
        current_exposure_value = abs(self.position.total_size) * current_price
        remaining_exposure_value = max(0.0, max_position_value - current_exposure_value)
        base_order_size = remaining_exposure_value / current_price / max(1, self.max_web_depth)
        # Apply drawdown-based adaptation
        bid_spread *= self.risk_widen
        ask_spread *= self.risk_widen
        profit_spread *= self.risk_widen
        base_order_size /= self.risk_widen

        # Inventory skew (reduce size on the side that increases exposure)
        exposure_ratio = 0.0
        if max_position_value > 0:
            exposure_ratio = (self.position.total_size * current_price) / max_position_value  # [-1..1]
        long_bias = max(0.0, exposure_ratio)
        short_bias = max(0.0, -exposure_ratio)
        size_bias = self.inventory_skew_strength
        bid_size_mult = max(0.1, 1.0 - long_bias * size_bias + short_bias * size_bias)
        ask_size_mult = max(0.1, 1.0 - short_bias * size_bias + long_bias * size_bias)

        # If already at exposure limit on a side, stop adding orders that increase exposure
        disable_bids = long_bias >= 0.98
        disable_asks = short_bias >= 0.98

        web_depth = self.calculate_dynamic_web_depth(volatility_score, trend_strength)
        self.trade_params = {
            'bid_spread': bid_spread,
            'ask_spread': ask_spread,
            'profit_spread': profit_spread,
            'bid_size': 0.0 if disable_bids else base_order_size * bid_size_mult,
            'ask_size': 0.0 if disable_asks else base_order_size * ask_size_mult,
            'web_depth': web_depth
        }
    
    def create_order_web(self, current_price: float, current_time: pd.Timestamp):
        """Create a new order web around the current price"""
        
        # Clear existing orders
        self.bid_orders = []
        self.ask_orders = []
        
        params = self.trade_params
        web_depth = self.trade_params['web_depth']
        # self.print(f"{self.trade_params=}")
        # Check if we have a position (indicating previous executions)
        if self.last_executed_order.executed:
            # We have a position - place orders based on last execution
            if self.last_executed_order.order_type == OrderType.BID:
                # Last execution was a bid (we're long) - place profit-taking ask and market-making bid
                first_ask_price = self.last_executed_order.price * (1 + params['profit_spread'])
                if first_ask_price < current_price:
                    first_ask_price = current_price * (1 + params['ask_spread'])
                first_bid_price = current_price * (1 - params['bid_spread'])
                # Cap profit-taking size to a fraction of current position to avoid flips
                profit_ask_size = min(params['ask_size'], max(0.0, self.position.total_size) * 0.3)
                params = dict(params)
                params['profit_ask_size'] = profit_ask_size
                # self.print(f"Last order bid:Profit ask at {first_ask_price:.2f}, Market bid at {first_bid_price:.2f}")
            elif self.last_executed_order.order_type == OrderType.ASK:
                # Last execution was an ask (we're short) - place profit-taking bid and market-making ask
                first_bid_price = self.last_executed_order.price * (1 - params['profit_spread'])
                if first_bid_price > current_price:
                    first_bid_price = current_price * (1 - params['bid_spread'])
                first_ask_price = current_price * (1 + params['ask_spread'])
                profit_bid_size = min(params['bid_size'], max(0.0, abs(self.position.total_size)) * 0.3)
                params = dict(params)
                params['profit_bid_size'] = profit_bid_size
                # self.print(f"Last order ask: Profit bid at {first_bid_price:.2f}, Market ask at {first_ask_price:.2f}")
        else:
            # No position - initial web placement
            first_bid_price = current_price * (1 - params['profit_spread'] / 2)
            first_ask_price = current_price * (1 + params['profit_spread'] / 2)
            # self.print(f"FLAT position: Initial bid at {first_bid_price:.2f}, ask at {first_ask_price:.2f}")
            # Calculate base spacing using ATR for additional orders
            # base_spacing = self.current_atr * 0.1 if self.current_atr > 0 else current_price * 0.001
            # Create bid orders (below first_bid_price)
        for i in range(web_depth):
            if i == 0:
                # First bid at calculated price
                bid_price = first_bid_price
                last_bid_price = first_bid_price
            else:
                # Progressive spacing for additional bids
                bid_price = last_bid_price * (1 - params['bid_spread'])
                last_bid_price = bid_price

            # Create bid order
            if params['bid_size'] > 0:
                if i == 0 and self.last_executed_order.executed and self.last_executed_order.order_type == OrderType.ASK:
                    bid_size = params.get('profit_bid_size', params['bid_size'])  
                else:
                    bid_size = params['bid_size']
                bid_order = Order(
                    order_id=self.next_order_id,
                    order_type=OrderType.BID,
                    price=bid_price,
                    size=bid_size,
                    timestamp=current_time
                )
                self.bid_orders.append(bid_order)
                self.next_order_id += 1
        
        # Create ask orders (above first_ask_price)
        for i in range(web_depth):
            if i == 0:
                # First ask at calculated price
                ask_price = first_ask_price
                last_ask_price = first_ask_price
            else:
                # Progressive spacing for additional asks
                ask_price = last_ask_price * (1 + params['ask_spread'])
                last_ask_price = ask_price
            
            # Ensure minimum spacing between orders
            
            # Create ask order
            if params['ask_size'] > 0:
                if i == 0 and self.last_executed_order.executed and self.last_executed_order.order_type == OrderType.BID:
                    ask_size = params.get('profit_ask_size', params['ask_size'])  
                else:
                    ask_size = params['ask_size']
                ask_order = Order(
                    order_id=self.next_order_id,
                    order_type=OrderType.ASK,
                    price=ask_price,
                    size=ask_size,
                    timestamp=current_time
                )
                self.ask_orders.append(ask_order)
                self.next_order_id += 1
    

    def expand_web_side(self, side: OrderType, order_price: float, current_time: pd.Timestamp):
        """Add new orders to expand the web on the specified side"""
        
        # Get current parameters
        params = self._get_current_params()
        
        # Calculate base spacing using ATR
        # self.print(f"Expanding web side: {side}, order price: {order_price}")
        # Add safety buffer to prevent immediate execution
        if self.position.is_long():
            top_ask_size = min(params['ask_size'], max(0.0, self.position.total_size) * 0.3)
            top_bid_size = params['bid_size']
        else:
            top_ask_size = params['ask_size']
            top_bid_size = min(params['bid_size'], max(0.0, abs(self.position.total_size)) * 0.3)
        if side == OrderType.BID:
            # Add new low bid order
            last_bid_web_price = min([x.price for x in self.bid_orders])
            new_bid_price = last_bid_web_price * (1 - params['bid_spread'])
            # self.print(f"Adding new low bid order: {new_bid_price}")
            self.bid_orders.append(Order(
                order_id=self.next_order_id,
                order_type=OrderType.BID,
                price=new_bid_price,
                size=params['bid_size'],
                timestamp=current_time
            ))
            self.next_order_id += 1
            
            # Add new top ask order
            new_ask_price = order_price * (1 + params['profit_spread'])
            # self.print(f"Adding new top ask order: {new_ask_price}")
            # Remember previous farthest ask so we don't delete the newly added profit-taking ask
            prev_max_ask = max([x.price for x in self.ask_orders]) if self.ask_orders else None
            self.ask_orders.append(Order(
                order_id=self.next_order_id,
                order_type=OrderType.ASK,
                price=new_ask_price,
                size=top_ask_size,
                timestamp=current_time
            ))
            self.next_order_id += 1
            
            # Delete previous farthest ask (keep the new profit-taking ask)
            if prev_max_ask is not None:
                for o in self.ask_orders:
                    if o.price == prev_max_ask and o.price != new_ask_price:
                        self.ask_orders.remove(o)
                        # self.print(f"Deleted previous farthest ask order: {o.price}")
                        break

        elif side == OrderType.ASK:
            # Add new low ask order
            last_ask_web_price = max([x.price for x in self.ask_orders])
            new_ask_price = last_ask_web_price * (1 + params['ask_spread'])
            # self.print(f"Adding new low ask order: {new_ask_price}"
            self.ask_orders.append(Order(
                order_id=self.next_order_id,
                order_type=OrderType.ASK,
                price=new_ask_price,
                size=params['ask_size'],
                timestamp=current_time
            ))
            self.next_order_id += 1
            
            # Add new top bid order
            new_bid_price = order_price * (1 - params['profit_spread'])
            # self.print(f"Adding new top bid order: {new_bid_price}")
            prev_min_bid = min([x.price for x in self.bid_orders]) if self.bid_orders else None
            self.bid_orders.append(Order(
                order_id=self.next_order_id,
                order_type=OrderType.BID,
                price=new_bid_price,
                size=top_bid_size,
                timestamp=current_time
            ))
            self.next_order_id += 1
            
            # Delete previous farthest bid (keep the new profit-taking bid)
            if prev_min_bid is not None:
                for o in self.bid_orders:
                    if o.price == prev_min_bid and o.price != new_bid_price:
                        self.bid_orders.remove(o)
                        # self.print(f"Deleted previous farthest bid order: {o.price}")
                        break

    def _get_current_params(self) -> Dict[str, float]:
        """Get current trading parameters"""
        return self.trade_params
    
    def check_stop_losses(self, current_price: float, current_time: pd.Timestamp):
        """Check and execute stop losses for open positions"""
        
        # Only check if there's an open position
        if self.position.is_flat():
            return
            
        # self.print(f"Checking stop loss for position at {current_price}")
        
        if self.position.is_long():
            if current_price <= self.position.stop_loss_price:
                self.print(f"Closing LONG position at stop loss: {current_price} <= {self.position.stop_loss_price}")
                self._close_position(self.position, current_price, current_time, "stop_loss")
        else:  # SHORT
            if current_price >= self.position.stop_loss_price:
                self.print(f"Closing SHORT position at stop loss: {current_price} >= {self.position.stop_loss_price}")
                self._close_position(self.position, current_price, current_time, "stop_loss")
         
    
    def execute_order(self, order: Order, execution_price: float, execution_time: pd.Timestamp):
        """Execute an order at the given price"""
        
        # Prevent double execution
        if order.executed:
            return
            
        order.executed = True
        order.execution_price = execution_price
        order.execution_timestamp = execution_time
        
        # self.print(f"Executing {order.order_type.value} order {order.order_id} at {execution_price}")
        
        # Calculate fees
        trade_value = execution_price * order.size
        fees = trade_value * self.exchange_fee

        if order.order_type == OrderType.BID:
            # Buying - deduct from balance
            
            # Add to long position
            self.position.add_long(order.size, execution_price, execution_time)
            self.balance += self.position.realized_pnl - fees
            # Use updated unrealized PnL after position change
            pnl = self.position.get_pnl(execution_price)
            balance = self.balance + pnl
            if balance < 0:
                self.print(f"Balance is negative: {balance}")
                quit()
            self.print(f"PNL: {self.position.realized_pnl}, Balance: {balance}, Position: {self.position.total_size}")
            self.position.realized_pnl = 0.0
            self.update_equity_curve(balance)
            # Calculate stop loss based on average entry price (2x ATR below avg entry)
            
        else:  # ASK
            # Selling - add to balance
            # self.balance += trade_value - fees
            
            # Add to short position
            self.position.add_short(order.size, execution_price, execution_time)
            self.balance += self.position.realized_pnl - fees
            # Use updated unrealized PnL after position change
            pnl = self.position.get_pnl(execution_price)
            balance = self.balance + pnl
            if balance < 0:
                self.print(f"Balance is negative: {balance}")
                quit()
            self.print(f"PNL: {self.position.realized_pnl}, Balance: {balance}, Position: {self.position.total_size}")
            self.position.realized_pnl = 0.0
            self.update_equity_curve(balance)
            # Calculate stop loss based on average entry price (2x ATR above avg entry)
        
        # Remove executed order from active orders
        # self.orders = [o for o in self.orders if not o.executed]
        self.expand_web_side(order.order_type, execution_price, execution_time)
        
        # Note: Web expansion will be handled at the end of the candle to prevent cascade
    

    def _close_position(self, position: AccumulatingPosition, exit_price: float, exit_time: pd.Timestamp, reason: str):
        """Close a position and calculate P&L"""
        
        # Prevent double-closing
        if position.is_flat():
            # self.print(f"Position already closed, skipping")
            return
            
        self.print(f"Closing position at {exit_price}")
        
        # Calculate P&L
        pnl = position.get_pnl(exit_price)
        
        # Apply fees
        trade_value = exit_price * abs(position.total_size)
        fees = trade_value * self.exchange_fee
        pnl -= fees
        
        # Update balance
        self.balance += pnl
        self.print(f"PNL on closing position {position.total_size}: {pnl}, Balance: {self.balance}")
        
        # # Circuit breaker - stop trading if losses exceed 50% of starting balance
        # if self.balance < self.start_balance * 0.5:
        #     self.print(f"Circuit breaker triggered: Balance {self.balance} < 50% of starting balance {self.start_balance}")
        #     self.print(f"Trading stopped to prevent further losses")
        #     quit()
        
        if self.balance < 0:
            self.print(f"Balance is negative: {self.balance}")
            self.balance = 0
            self.print(f"Balance is now 0. Trading ended")
            quit()
        
        # Close the position (set to flat)
        position.total_size = 0.0
        position.avg_entry_price = 0.0
        position.total_cost = 0.0
        position.last_update_time = exit_time
        
        # Clear all orders when position is closed to start fresh
        self.bid_orders = []
        self.ask_orders = []
        
        # Reset regime tracking to allow fresh parameter calculation
        self.current_regime = None
        
        # Update equity curve
        self.update_equity_curve(self.balance)
    
    def update_equity_curve(self, balance):
        self.equity_curve.append(balance)
        
        # Update drawdown
        if balance > self.peak_balance:
            self.peak_balance = balance
        else:
            self.current_drawdown = (self.peak_balance - balance) / self.peak_balance
        # Drawdown-based risk adaptation
        self.risk_widen = 1.0 + min(0.5, self.current_drawdown * 2.0)
    
    def plot_performance(self, save_path: str = "trading_performance.png"):
        """Plot trading performance visualization"""
        
        # Create figure with subplots
        fig = plt.figure(figsize=(15, 12))
        gs = GridSpec(3, 2, figure=fig)
        
        # Convert equity curve to datetime index (approximate)
        # Use 'min' to avoid pandas FutureWarning for alias 'T'
        timestamps = pd.date_range(start='2025-06-01', periods=len(self.equity_curve), freq='3min')
        
        # 1. Balance Curve
        ax1 = fig.add_subplot(gs[0, :])
        ax1.plot(timestamps, self.equity_curve, 'b-', linewidth=1.5, label='Account Balance')
        ax1.axhline(y=self.start_balance, color='r', linestyle='--', alpha=0.7, label='Starting Balance')
        ax1.set_title('Account Balance Over Time', fontsize=14, fontweight='bold')
        ax1.set_ylabel('Balance ($)', fontsize=12)
        ax1.legend()
        ax1.grid(True, alpha=0.3)
        
        # Format x-axis
        ax1.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d'))
        ax1.xaxis.set_major_locator(mdates.DayLocator(interval=1))
        plt.setp(ax1.xaxis.get_majorticklabels(), rotation=45)
        
        # 2. Drawdown
        ax2 = fig.add_subplot(gs[1, 0])
        drawdown_series = []
        peak = self.start_balance
        for balance in self.equity_curve:
            if balance > peak:
                peak = balance
            drawdown = (peak - balance) / peak * 100
            drawdown_series.append(drawdown)
        
        ax2.fill_between(timestamps, drawdown_series, 0, alpha=0.3, color='red')
        ax2.plot(timestamps, drawdown_series, 'r-', linewidth=1)
        ax2.set_title('Drawdown (%)', fontsize=14, fontweight='bold')
        ax2.set_ylabel('Drawdown (%)', fontsize=12)
        ax2.grid(True, alpha=0.3)
        ax2.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d'))
        plt.setp(ax2.xaxis.get_majorticklabels(), rotation=45)
        
        # 3. Returns Distribution
        ax3 = fig.add_subplot(gs[1, 1])
        returns = np.diff(self.equity_curve)
        ax3.hist(returns, bins=50, alpha=0.7, color='blue', edgecolor='black')
        ax3.axvline(x=0, color='red', linestyle='--', alpha=0.7)
        ax3.set_title('Returns Distribution', fontsize=14, fontweight='bold')
        ax3.set_xlabel('Return ($)', fontsize=12)
        ax3.set_ylabel('Frequency', fontsize=12)
        ax3.grid(True, alpha=0.3)
        
        # 4. Performance Metrics
        ax4 = fig.add_subplot(gs[2, :])
        ax4.axis('off')
        
        # Calculate metrics
        total_return = (self.balance - self.start_balance) / self.start_balance * 100
        max_drawdown = max(drawdown_series)
        total_trades = len(returns)
        winning_trades = len([r for r in returns if r > 0])
        losing_trades = len([r for r in returns if r < 0])
        win_rate = winning_trades / total_trades * 100 if total_trades > 0 else 0
        
        avg_win = np.mean([r for r in returns if r > 0]) if winning_trades > 0 else 0
        avg_loss = np.mean([r for r in returns if r < 0]) if losing_trades > 0 else 0
        
        # Create text summary
        summary_text = f"""
        PERFORMANCE SUMMARY
        
        Starting Balance: ${self.start_balance:,.2f}
        Final Balance: ${self.balance:,.2f}
        Total Return: {total_return:.2f}%
        Max Drawdown: {max_drawdown:.2f}%
        
        Total Trades: {total_trades:,}
        Winning Trades: {winning_trades:,}
        Losing Trades: {losing_trades:,}
        Win Rate: {win_rate:.2f}%
        
        Average Win: ${avg_win:.2f}
        Average Loss: ${avg_loss:.2f}
        Profit Factor: {abs(avg_win * winning_trades / (avg_loss * losing_trades)):.2f} (if avg_loss != 0)
        """
        
        ax4.text(0.05, 0.95, summary_text, transform=ax4.transAxes, fontsize=12,
                verticalalignment='top', fontfamily='monospace',
                bbox=dict(boxstyle="round,pad=0.5", facecolor="lightgray", alpha=0.8))
        
        plt.tight_layout()
        plt.savefig(save_path, dpi=300, bbox_inches='tight')
        plt.show()
        
        print(f"Performance chart saved to: {save_path}")
        print(summary_text)

    def simulate_candle(self, candle: Candle, prediction: PredictionResult, df: pd.DataFrame, candle_index: int):
        """Simulate trading for a single candle"""
        
        if not self.prediction_module:
            self.print(f"No prediction module, WTF?")
            return
        
        # Update market indicators
        self.update_market_indicators(df, candle_index)
        
        # Indicator-driven recalculation each candle (no regime) or on regime change
        recalc_needed = False
        if self.use_regime:
            regime = prediction.regime
            recalc_needed = (self.current_regime != regime) or (self.trade_params is None)
        else:
            regime = MarketRegime.FLAT  # placeholder; not used in indicator mode
            # Indicator-only mode: recalc spreads/sizes and rebuild web EVERY candle
            recalc_needed = True
        
        # Skip order placement during BREAKOUT only in regime-mode
        if self.use_regime and prediction.regime == MarketRegime.BREAKOUT:
            self._close_position(self.position, candle.open, candle.timestamp, "breakout")
            return
        # Get current market conditions
        # Create order web only if we don't have any orders
        # Execute orders that are triggered by the candle
        # FIRST MOVE FROM OPEN TO HIGH (ASKS)
        for ask_order in list(self.ask_orders):
            if ask_order.price < candle.high:
                self.execute_order(ask_order, ask_order.price, candle.timestamp)
                self.last_executed_order = ask_order
                self.ask_orders.remove(ask_order)
        if self.stop_loss_mode:
            self.check_stop_losses(candle.high, candle.timestamp)
        # SECOND MOVE FROM HIGH TO LOW (BIDS)
        for bid_order in list(self.bid_orders):
            if bid_order.price > candle.low:
                self.execute_order(bid_order, bid_order.price, candle.timestamp)
                self.last_executed_order = bid_order
                self.bid_orders.remove(bid_order)
        if self.stop_loss_mode: 
            self.check_stop_losses(candle.low, candle.timestamp)
        # THIRD MOVE FROM LOW TO HIGH AGAIN (ASKS)
        for ask_order in list(self.ask_orders):
            if ask_order.price < candle.high:
                self.execute_order(ask_order, ask_order.price, candle.timestamp)
                self.last_executed_order = ask_order
                self.ask_orders.remove(ask_order)
        if self.stop_loss_mode:
            self.check_stop_losses(candle.high, candle.timestamp)
        # LAST MOVE FROM HIGH TO CLOSE (BIDS)
        for bid_order in list(self.bid_orders):
            if bid_order.price > candle.close:
                self.execute_order(bid_order, bid_order.price, candle.timestamp)
                self.last_executed_order = bid_order
                self.bid_orders.remove(bid_order)
        if self.stop_loss_mode: 
            self.check_stop_losses(candle.close, candle.timestamp)
        
        current_price = candle.close
        if recalc_needed:
            self.current_regime = regime if self.use_regime else None
            self.calculate_trading_parameters(
                current_price,
                regime,
                prediction.volatility_score,
                prediction.trend_strength,
            )
            self.create_order_web(current_price, candle.timestamp)

        if not self.ask_orders and not self.bid_orders:
            self.print(f"No orders, WTF? {self.ask_orders=} {self.bid_orders=}")
            return
        if self.stop_loss_mode:
            self.update_stop_loss()

    def update_stop_loss(self):
        if self.current_atr > 0:
            stop_loss_distance = self.current_atr * 3.0  # More conservative - 3x ATR
            if self.position.is_long():
                stop_loss_price = self.position.avg_entry_price - stop_loss_distance
                self.position.update_stop_loss(stop_loss_price)
            elif self.position.is_short():
                stop_loss_price = self.position.avg_entry_price + stop_loss_distance
                self.position.update_stop_loss(stop_loss_price)
        else:
            self.print(f"WTF: Current ATR {self.current_atr}")

    def get_results(self) -> TradingResult:
        """Calculate and return final trading results"""
        
        # For now, use simplified statistics since we don't track individual trades
        # In a real implementation, you'd track each position close as a trade
        
        # Calculate basic statistics based on equity curve
        total_return = (self.balance - self.start_balance) / self.start_balance
        
        # Count profitable vs losing periods (simplified)
        equity_changes = np.diff(self.equity_curve)
        winning_periods = len([x for x in equity_changes if x > 0])
        losing_periods = len([x for x in equity_changes if x < 0])
        total_periods = len(equity_changes)
        
        win_rate = winning_periods / total_periods if total_periods > 0 else 0
        
        # Calculate average win/loss
        wins = [x for x in equity_changes if x > 0]
        losses = [x for x in equity_changes if x < 0]
        
        avg_win = np.mean(wins) if wins else 0
        avg_loss = np.mean(losses) if losses else 0
        
        # Calculate Sharpe ratio (simplified)
        returns = np.diff(self.equity_curve) / self.equity_curve[:-1]
        sharpe_ratio = np.mean(returns) / np.std(returns) if len(returns) > 1 and np.std(returns) > 0 else 0
        
        # Calculate max drawdown dynamically (from running peak), to match chart
        running_peak = self.equity_curve[0] if self.equity_curve else 0
        max_drawdown = 0.0
        for balance in self.equity_curve:
            if balance > running_peak:
                running_peak = balance
            drawdown = (running_peak - balance) / running_peak if running_peak > 0 else 0.0
            if drawdown > max_drawdown:
                max_drawdown = drawdown
        
        return TradingResult(
            total_pnl=self.balance - self.start_balance,
            total_trades=total_periods,
            winning_trades=winning_periods,
            losing_trades=losing_periods,
            win_rate=win_rate,
            avg_win=avg_win,
            avg_loss=avg_loss,
            max_drawdown=max_drawdown,
            sharpe_ratio=sharpe_ratio,
            final_balance=self.balance,
            equity_curve=self.equity_curve,
            regime_performance={}  # Would need to be populated
        )


########################################################
    # M A I N   F U N C T I O N #
########################################################    

def simulate_market_making(historical_data: pd.DataFrame, 
                          start_balance: float = 10000.0,
                          max_leverage: float = 3.0) -> TradingResult:
    """Run the complete market making simulation"""
    candles = []
    for _, row in historical_data.iterrows():
        candle = Candle([
            row.name,
            row['open'],
            row['high'],
            row['low'],
            row['close'],
            row['volume'],
            row['volume_coin'],
            row['volume_usd']
        ])
        candles.append(candle)

    # Initialize simulator
    simulator = MarketMakingSimulator(
        start_balance=start_balance,
        max_leverage=max_leverage,
        candles=candles
    )
    
    # Convert DataFrame to candles and initialize prediction module
    
    
    # Initialize prediction module with extremes calculator for testing

    
    # Prepare prediction module reference from simulator
    prediction_module = simulator.prediction_module

    # Run simulation
    for i, candle in enumerate(candles):
        if i < prediction_module.lookback_size:
            continue  # Skip initial candles for indicator calculation
        
        # Get regime prediction
        prediction = prediction_module._predict_single_candle(i)
        
        # Simulate trading for this candle
        simulator.simulate_candle(candle, prediction, prediction_module.candles_df, i)
    
    # Plot performance visualization
    simulator.plot_performance()
    
    return simulator.get_results()

if __name__ == "__main__":
    # Load historical data
    df = pd.read_csv('historical_3min_BTC_30d.csv', index_col=0, parse_dates=True)
    
    # Run simulation
    results = simulate_market_making(df)
    
    # Print results
    print("=== ENHANCED MARKET MAKING SIMULATION RESULTS ===")
    print(f"Starting Balance: ${results.final_balance - results.total_pnl:,.2f}")
    print(f"Final Balance: ${results.final_balance:,.2f}")
    print(f"Total P&L: ${results.total_pnl:,.2f}")
    print(f"Total Trades: {results.total_trades}")
    print(f"Win Rate: {results.win_rate:.2%}")
    print(f"Average Win: ${results.avg_win:,.2f}")
    print(f"Average Loss: ${results.avg_loss:,.2f}")
    print(f"Max Drawdown: {results.max_drawdown:.2%}")
    print(f"Sharpe Ratio: {results.sharpe_ratio:.3f}") 