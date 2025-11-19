#!/usr/bin/env python3
"""
Enhanced Market Making Bot Simulator with Dynamic Parameters
"""

# from tkinter.constants import TRUE    
import pandas as pd
import numpy as np
from dataclasses import dataclass
from typing import List, Dict, Optional
from prediction_module import PredictionModule, MarketRegime, PredictionResult
from core.enums import Candle, OrderType, Order, TradingResult
from core.telegram import Telegram, TG_Groups
from clients.okx import OKXClient
import datetime
import inspect
import matplotlib.pyplot as plt
from matplotlib.gridspec import GridSpec
import sys
from market_extremes_calculator import MarketExtremesCalculator
from prediction_cache import PredictionCacheManager, PredictionCacheDB
import time
import configparser
from order_web_counter import OrderWebCounter
import os
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor
import multiprocessing as mp
import platform
import sqlite3
from contextlib import closing
import asyncio
# import random

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")

telegram = Telegram()


def optimize_df_dtypes(df: pd.DataFrame) -> pd.DataFrame:
    """Downcast numeric dtypes to reduce memory: floats→float32, ints→best-int.
    Keeps datetime index/columns unchanged.
    """
    # Work on a view to avoid copies where possible
    for col in df.columns:
        if pd.api.types.is_datetime64_any_dtype(df[col]):
            continue
        if pd.api.types.is_float_dtype(df[col]):
            df[col] = df[col].astype(np.float32)
        elif pd.api.types.is_integer_dtype(df[col]):
            df[col] = pd.to_numeric(df[col], downcast='integer')
    return df

########################################################
    # A C C U M U L A T I N G   P O S I T I O N S #
########################################################

_PM = None

def _init_prediction_worker(candles: list, config_path: str):
    """Initializer to build a single PredictionModule per process."""
    global _PM
    try:
        import configparser as _cp
        _cfg = _cp.ConfigParser()
        _cfg.read(config_path, "utf-8")
    except Exception:
        pass
    from prediction_module import PredictionModule
    from market_extremes_calculator import MarketExtremesCalculator
    class _StubClient:
        def __init__(self):
            self.data_fetcher = type("DF", (), {"fetch_historical_data": lambda *a, **k: None})()
    stub = _StubClient()
    mex = MarketExtremesCalculator(stub)
    _PM = PredictionModule(candles=candles, tests=True, extremes_calculator=mex)

def compute_prediction_index(i: int):
    """Compute a single prediction using the process-global PredictionModule."""
    try:
        pr = _PM._predict_single_candle(i)
    except Exception:
        pr = None
    return pr

def compute_prediction_chunk(start_idx: int, end_idx: int) -> list:
    """Compute predictions for [start_idx, end_idx) using process-global module.
    Returns a list aligned to the range, containing PredictionResult or None.
    """
    out: list = []
    for i in range(start_idx, end_idx):
        try:
            pr = _PM._predict_single_candle(i)
        except Exception:
            pr = None
        out.append(pr)
    return out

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
    top_pnl: float = 0.0
    close_price: float = 0.0
    top_pnl_price: float = 0.0
    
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
    

########################################################
    # M A R K E T   M A K I N G   S I M U L A T O R #
########################################################

class MarketMakingSimulator:
    """Enhanced Market Making Bot Simulator"""
    
    
    def __init__(self, 
                 start_balance: float = 10000.0,
                 exchange_fee_maker: float = 0.0002,
                 exchange_fee_taker: float = 0.0005,
                 algo_mode: bool = True,
                 candles: list[Candle] = None,
                 lite_mode: bool = False,
                 live_mode: bool = False,
                 lookback_override: Optional[int] = None,
                 start_position: float = 0.0,
                 start_pos_price: float = 0.0,
                 last_executed_order: Order = None,
                 order_web_counter: OrderWebCounter = None,
                 client: OKXClient = None):
        """
        Initialize the market making simulator
        
        Args:
            start_balance: Starting balance in USD
            max_leverage: Maximum leverage allowed
            exchange_fee: Exchange fee per trade (0.0002 = 0.02%)
        """
        settings = config['SETTINGS']
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.start_balance = start_balance
        self.algo_mode = algo_mode
        self.balance = start_balance
        self.exchange_fee_maker = exchange_fee_maker
        self.exchange_fee_taker = exchange_fee_taker
        self.base_fee_taker = 0.0005
        self.last_executed_order = last_executed_order

        # Trading state
        self.bid_orders: List[Order] = []
        self.ask_orders: List[Order] = []
        self.position = AccumulatingPosition()  # Single accumulating position
        self.equity_curve: List[float] = [start_balance]
        # Track the candle index for each balance point for accurate plotting
        self.equity_curve_indices: List[int] = [0]
        
        # Order management
        self.next_trade_id = 1
        
        # Performance tracking
        self.peak_balance = start_balance
        self.current_drawdown = 0.0
        self.risk_widen = 1.0
        self.take_profit = float(settings['TAKE_PROFIT'])
        self.stop_loss = float(settings['STOP_LOSS'])
        self.pnl_cream = float(settings['PNL_CREAM'])
        self.pnl_step = float(settings['PNL_STEP'])
        self.spread_threshold = float(settings['SPREAD_TRESHOLD'])
        self.close_on_weak_trend = True if settings['CLOSE_ON_WEAK_TREND'] == "1" else False
        self.web_close_mode = True if settings['WEB_CLOSE_MODE'] == "1" else False
        self.volume = 0
        self.fees = 0
        self.stop_losses = {'i': 0, 'volume': 0, 'pnl': 0}
        self.take_profits = {'i': 0, 'volume': 0, 'pnl': 0}
        self.pnl_limits = {'i': 0, 'volume': 0, 'pnl': 0}
        self.trend_strength_exits = {'i': 0, 'volume': 0, 'pnl': 0}
        self.limit_orders = {'i': 0, 'volume': 0, 'pnl': 0}
        self.slippage = float(settings['SLIPPAGE'])
        # Realized PnL from implicit partial closes when flipping direction
        self.reversals = {'i': 0, 'volume': 0, 'pnl': 0}
        # Prediction module (heavy) – skip in lite mode on local/macOS
        if lite_mode:
            # Minimal stub to provide lookback_size for OrderWebCounter
            class _StubPM:
                def __init__(self, lookback_size: int):
                    self.lookback_size = lookback_size
            self.client = OKXClient(config['OKX'], settings, lite_mode=True)
            self.extremes_calc = None
            stub_pm = _StubPM(lookback_override if lookback_override is not None else 120)
            # Use stub as prediction_module to satisfy checks in simulation
            self.prediction_module = stub_pm
            self.order_web_counter = OrderWebCounter(
                prediction_module=stub_pm,
                settings=settings,
                maker_fee=self.exchange_fee_maker,
                taker_fee=self.exchange_fee_taker,
                min_size=0.0001,
                last_id=0,
                client=self.client
            )
            self.print(f"Order web counter initialized (lite mode)")
        elif not live_mode and not lite_mode:
            self.client = OKXClient(config['OKX'], settings, candles=candles)
            print(f"Client initialized")
            self.extremes_calc = MarketExtremesCalculator(self.client)
            print(f"Extremes calculator initialized")
            self.print(f"Extremes calculator initialized")
            self.prediction_module = PredictionModule(
                candles=candles, 
                tests=True,
                extremes_calculator=self.extremes_calc
            )
            self.print(f"Prediction module initialized")
            self.set_prediction_module(self.prediction_module)
            # Create settings dict for OrderWebCounter from config
            self.order_web_counter = OrderWebCounter(
                prediction_module=self.prediction_module,
                settings=settings,
                maker_fee=self.exchange_fee_maker,
                taker_fee=self.exchange_fee_taker,
                min_size=0.0001,  # Default minimum size for simulation
                last_id=0,  # Start with order ID 0 for simulation
                client=self.client
            )
            self.print(f"Order web counter initialized")
        elif live_mode:
            self.order_web_counter = order_web_counter
            self.print(f"Order web counter initialized (live mode)")
            self.client = client
        # Regime tracking for sustainable parameter calculation
        if start_position != 0.0:
            if start_position > 0:
                self.position.add_long(start_position, start_pos_price, pd.Timestamp.now())
            else:
                self.position.add_short(abs(start_position), start_pos_price, pd.Timestamp.now())
            message = f"SIMULATOR INITIALIZED:\n"
            message += f"Starting position: {start_position} at {start_pos_price}\n"
            message += f"Starting balance: {start_balance}\n"
            message += f"Last executed price: {last_executed_order.price}\n"
            message += f"Last executed order side: {last_executed_order.order_side}\n"
            telegram.send_message(message, TG_Groups.MainGroup)
        self.trade_params: Optional[Dict[str, float]] = None
        self.min_size = self.client.get_min_size()
        self.min_size_treshold = self.min_size * float(settings['MIN_SIZE_TRESHOLD'])
        # Breakout statistics tracking
        self.trend_thresholds = [0.35, 0.4, 0.45, 0.5, 0.55, 0.6, 0.65, 0.7, 0.75, 0.8, 0.85, 0.9, 0.95, 1.0]
        self.breakout_stats = {
            threshold: {
                'uptrend_samples': 0,
                'uptrend_resistance_breaks': 0,
                'downtrend_samples': 0, 
                'downtrend_support_breaks': 0
            } for threshold in self.trend_thresholds
        }

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2025-')[1][:-2], self.file_name, line_number, *args, **kwargs)
    
    def unpack_prediction(self, prediction):
        message = f"\nPrediction: {prediction.timestamp}\n"
        # message += f"Regime: {prediction.regime}\n"
        message += f"Volatility score: {prediction.volatility_score}\n"
        message += f"Trend strength: {prediction.trend_strength}\n"
        # message += f"Confidence: {prediction.confidence}\n"
        # message += f"Recommended action: {prediction.recommended_action}\n"
        message += f"Resistance: {prediction.resistance}\n"
        message += f"Support: {prediction.support}\n"
        message += f"BB upper: {prediction.bb_upper}\n"
        message += f"BB lower: {prediction.bb_lower}\n"
        message += f"ATR upper: {prediction.atr_upper}\n"
        message += f"ATR lower: {prediction.atr_lower}\n\n"
        return message

    def should_order_execute(self, order: Order, current_price: float) -> tuple[bool, float]:
        """Check if order should execute and return execution price"""
        if order.is_algo_order and order.trigger_price:
            if order.order_side == OrderType.BID:
                # Trigger buy: execute when price hits trigger_price from below (breakout above resistance)
                if order.trigger_price and current_price >= order.trigger_price:
                    if order.order_subtype == "trigger_open":
                        # self.print(f"Reversing position at {order.price}")
                        # self.print(f"Top PNL erased: cl.px:{round(self.position.close_price, 3)} t.pnl:{round(self.position.top_pnl, 2)}")
                        self.position.close_price = 0
                        self.position.top_pnl = 0
                    return True, order.price
            elif order.order_side == OrderType.ASK:
                # Trigger sell: execute when price hits trigger_price from above (breakdown below support)
                if order.trigger_price and current_price <= order.trigger_price:
                    if order.order_subtype == "trigger_open":
                        # self.print(f"Reversing position at {order.price}")
                        # self.print(f"Top PNL erased cl.px:{round(self.position.close_price, 3)} t.pnl:{round(self.position.top_pnl, 2)}")
                        self.position.close_price = 0
                        self.position.top_pnl = 0
                    return True, order.price
        else:
            # Regular limit orders
            if order.order_side == OrderType.BID:
                if order.price >= current_price:
                    return True, order.price
            elif order.order_side == OrderType.ASK:
                if order.price <= current_price:
                    return True, order.price
            else:
                self.print(f"ALARM: Unknown order type: {order.order_side}")
        return False, 0.0

    def track_breakout_statistics(self, current_candle: Candle, next_candle: Candle, 
                                 prediction: PredictionResult):
        """Track support/resistance breakout statistics for different trend strengths"""
        if not hasattr(prediction, 'resistance') or not hasattr(prediction, 'support'):
            return
            
        if not prediction.resistance or not prediction.support:
            return
            
        trend_strength = prediction.trend_strength
        
        for threshold in self.trend_thresholds:
            if abs(trend_strength) >= threshold:
                if trend_strength > 0:  # Uptrend
                    self.breakout_stats[threshold]['uptrend_samples'] += 1
                    # Check if next candle breaks above resistance
                    if next_candle.high > prediction.resistance:
                        self.breakout_stats[threshold]['uptrend_resistance_breaks'] += 1
                        
                elif trend_strength < 0:  # Downtrend
                    self.breakout_stats[threshold]['downtrend_samples'] += 1
                    # Check if next candle breaks below support
                    if next_candle.low < prediction.support:
                        self.breakout_stats[threshold]['downtrend_support_breaks'] += 1

    def print_breakout_statistics(self):
        """Print comprehensive breakout statistics"""
        print("\n" + "="*80)
        print("SUPPORT/RESISTANCE BREAKOUT PROBABILITY ANALYSIS")
        print("="*80)
        print(f"{'Trend Threshold':<15} {'Uptrend Samples':<15} {'Resistance Break %':<18} {'Downtrend Samples':<17} {'Support Break %':<15}")
        print("-" * 80)
        
        for threshold in self.trend_thresholds:
            stats = self.breakout_stats[threshold]
            
            # Calculate uptrend resistance breakout probability
            if stats['uptrend_samples'] > 0:
                up_break_pct = (stats['uptrend_resistance_breaks'] / stats['uptrend_samples']) * 100
            else:
                up_break_pct = 0.0
                
            # Calculate downtrend support breakout probability  
            if stats['downtrend_samples'] > 0:
                down_break_pct = (stats['downtrend_support_breaks'] / stats['downtrend_samples']) * 100
            else:
                down_break_pct = 0.0
                
            print(f"{threshold:<15.2f} {stats['uptrend_samples']:<15} {up_break_pct:<18.1f}% {stats['downtrend_samples']:<17} {down_break_pct:<15.1f}%")
        
        print("\n" + "="*80)
        print("ANALYSIS INSIGHTS:")
        print("="*80)
        
        # Find optimal thresholds
        best_up_threshold = None
        best_down_threshold = None
        best_up_prob = 0
        best_down_prob = 0
        
        for threshold in self.trend_thresholds:
            stats = self.breakout_stats[threshold]
            
            if stats['uptrend_samples'] >= 10:  # Minimum sample size
                up_prob = (stats['uptrend_resistance_breaks'] / stats['uptrend_samples']) * 100
                if up_prob > best_up_prob:
                    best_up_prob = up_prob
                    best_up_threshold = threshold
                    
            if stats['downtrend_samples'] >= 10:  # Minimum sample size
                down_prob = (stats['downtrend_support_breaks'] / stats['downtrend_samples']) * 100
                if down_prob > best_down_prob:
                    best_down_prob = down_prob
                    best_down_threshold = threshold
        
        if best_up_threshold:
            print(f"• Best uptrend threshold: {best_up_threshold} ({best_up_prob:.1f}% resistance breakout probability)")
        if best_down_threshold:
            print(f"• Best downtrend threshold: {best_down_threshold} ({best_down_prob:.1f}% support breakout probability)")
            
        # Calculate combined effectiveness
        print(f"\nCOMBINED EFFECTIVENESS (Uptrend + Downtrend):")
        for threshold in self.trend_thresholds:
            stats = self.breakout_stats[threshold]
            total_samples = stats['uptrend_samples'] + stats['downtrend_samples']
            total_breaks = stats['uptrend_resistance_breaks'] + stats['downtrend_support_breaks']
            
            if total_samples >= 20:  # Minimum combined sample size
                combined_prob = (total_breaks / total_samples) * 100
                print(f"• Threshold {threshold}: {combined_prob:.1f}% breakout probability ({total_samples} samples)")

    def set_prediction_module(self, prediction_module: PredictionModule):
        """Set the prediction module for regime-based parameter calculation"""
        self.prediction_module = prediction_module
    
    def check_triggers(self, current_price: float, current_time: pd.Timestamp, candle_index: int, live_mode: bool = False):
        """Check and execute stop losses for open positions"""
        # current_price = float(current_price)
        # Only check if there's an open position
        if self.position.is_flat():
            return
        avg_entry_price = self.position.avg_entry_price
        if self.position.is_long():
            stop_loss_price = (1 - self.stop_loss) * avg_entry_price
            take_profit_price = (1 + self.take_profit) * avg_entry_price
            if current_price <= stop_loss_price:
                # self.print(f"Closing LONG position at stop loss: {current_price} <= {stop_loss_price}")
                self._close_position(self.position, stop_loss_price, current_time, "stop loss", candle_index, live_mode)
            elif current_price >= take_profit_price and not self.web_close_mode:
                # self.print(f"Closing LONG position at take profit: {current_price} >= {take_profit_price}")
                self._close_position(self.position, take_profit_price, current_time, "take profit", candle_index, live_mode)
        else:  # SHORT
            stop_loss_price = (1 + self.stop_loss) * avg_entry_price
            take_profit_price = (1 - self.take_profit) * avg_entry_price
            if current_price >= stop_loss_price:
                # self.print(f"Closing SHORT position at stop loss: {current_price} >= {stop_loss_price}")
                self._close_position(self.position, stop_loss_price, current_time, "stop loss", candle_index, live_mode)
            elif current_price <= take_profit_price and not self.web_close_mode:
                # self.print(f"Closing SHORT position at take profit: {current_price} <= {take_profit_price}")
                self._close_position(self.position, take_profit_price, current_time, "take profit", candle_index, live_mode)
            
    
    def execute_order(self, order: Order, 
                            execution_price: float, 
                            execution_time: pd.Timestamp, 
                            candle_index: int, 
                            df: pd.DataFrame, 
                            live_mode: bool = False):
        """Execute an order at the given price"""
        
        # Prevent double execution
        if order.executed:
            return
            
        order.executed = True
        order.execution_price = execution_price
        order.execution_timestamp = execution_time
        # order.size = self.client.fit_size(order.size)
        # self.print(f"Executing {order.order_side.value} order {order.order_id} at {execution_price}")
        current_price = execution_price
        # Snapshot position and realized before execution to extract implicit close PnL
        pos_size_before = self.position.total_size
        realized_before = self.position.realized_pnl
        # Calculate fees
        trade_value = execution_price * order.size
        self.volume += trade_value
        if order.is_algo_order or order.order_subtype == 'limit_taker':
            fees = trade_value * self.exchange_fee_taker
        else:
            fees = trade_value * self.exchange_fee_maker
        self.fees += fees
        self.position.realized_pnl -= fees
        if order.order_side == OrderType.BID:
            # Buying - deduct from balance
            
            # Add to long position
            self.position.add_long(order.size, execution_price, execution_time)
            # Compute implicit close metrics (excluding fees)
            closed_size = min(order.size, abs(pos_size_before)) if pos_size_before < 0 else 0.0
            delta_realized = self.position.realized_pnl - realized_before  # includes -fees
            realized_from_close_ex_fee = delta_realized + fees
            if order.order_subtype.startswith('limit'):
                self.limit_orders['i'] += 1
                self.limit_orders['volume'] += execution_price * closed_size
                self.limit_orders['pnl'] += realized_from_close_ex_fee
                # if self.position.realized_pnl < 0:
                #     self.print(f"Limit order realized P&L is negative: {self.position.realized_pnl}")
            elif order.order_subtype in ['take_profit', 'trigger', 'trigger_open']:
                self.reversals['i'] += 1
                self.reversals['volume'] += execution_price * closed_size
                self.reversals['pnl'] += realized_from_close_ex_fee
            self.balance += self.position.realized_pnl
            # Use updated unrealized PnL after position change
            pnl = int(self.position.get_pnl(current_price))
            balance = self.balance + pnl
            if balance < 0:
                self.print(f"Balance is negative: {balance}")
                quit()
            change = order.size
            # if order.is_algo_order:
            #     to_print = 'algo ' + to_print
            # if order.order_subtype == "take profit":
            #     to_print = 'TAKE PROFIT ' + to_print  
            if live_mode:
                message = f"SIMULATOR:\n"
                message += f"Executed order: {order.order_subtype}\n"
                message += f"Datetime: {datetime.datetime.fromtimestamp(execution_time.timestamp()).strftime('%Y-%m-%d %H:%M:%S')}\n"
                message += f"Price {round(current_price, 2)}\n" 
                message += f"Size, coin: {round(change, 5)}\n"
                message += f"Size, USD: {round(trade_value, 2)}\n"
                message += f"Deals P&L, USD: {round(pnl, 2)}\n"
                message += f"Balance, USD: {int(balance)}\n"
                message += f"Position, coin: {round(self.position.total_size, 5)}\n"
                message += f"Position AvPx, USD: {round(self.position.avg_entry_price, 2)}\n"
                asyncio.create_task(telegram.async_send_message(message, TG_Groups.MainGroup))
                self.print(message)
            else:
                to_print = f"{order.order_subtype} pnl: {pnl} Bal {int(balance)} Pos {round(self.position.total_size, 5)} sz {round(change, 5)}"
                to_print += f" AvPx {int(self.position.avg_entry_price)} CurPx {int(current_price)}"
                to_print += f" Dt {datetime.datetime.fromtimestamp(execution_time.timestamp()).strftime('%Y-%m-%d %H:%M')}"
                to_print += f" i {candle_index} vol {int(self.volume)}"
                self.print(to_print)
            self.position.realized_pnl = 0.0
            self.update_equity_curve(balance, candle_index)
            self.bid_orders.remove(order)

            # Calculate stop loss based on average entry price (2x ATR below avg entry)
            
        else:  # ASK
            # Selling - add to balance
            # self.balance += trade_value - fees
            
            # Add to short position
            self.position.add_short(order.size, execution_price, execution_time)
            # Compute implicit close metrics (excluding fees)
            closed_size = min(order.size, pos_size_before) if pos_size_before > 0 else 0.0
            delta_realized = self.position.realized_pnl - realized_before  # includes -fees
            realized_from_close_ex_fee = delta_realized + fees
            if order.order_subtype == 'limit':
                self.limit_orders['i'] += 1
                self.limit_orders['volume'] += execution_price * closed_size
                self.limit_orders['pnl'] += realized_from_close_ex_fee
            elif order.order_subtype in ['take_profit', 'trigger', 'trigger_open']:
                self.reversals['i'] += 1
                self.reversals['volume'] += execution_price * closed_size
                self.reversals['pnl'] += realized_from_close_ex_fee
            self.balance += self.position.realized_pnl
            # Use updated unrealized PnL after position change (do not add to balance yet)
            pnl = int(self.position.get_pnl(current_price))
            balance = self.balance + pnl
            if balance < 0:
                self.print(f"Balance is negative: {balance}")
                quit()
            change = -order.size
            
            # if order.is_algo_order:
            #     to_print = 'algo ' + to_print
            # if order.order_subtype == "take profit":
            #     to_print = 'TAKE PROFIT ' + to_print
            if live_mode:
                message = f"SIMULATOR:\n"
                message += f"Executed order: {order.order_subtype}\n"
                message += f"Datetime: {datetime.datetime.fromtimestamp(execution_time.timestamp()).strftime('%Y-%m-%d %H:%M:%S')}\n"
                message += f"Price, USD: {round(current_price, 2)}\n" 
                message += f"Size, coin: {round(change, 5)}\n"
                message += f"Size, USD: {round(trade_value, 2)}\n"
                message += f"Deals P&L, USD: {round(pnl, 2)}\n"
                message += f"Balance, USD: {int(balance)}\n"
                message += f"Position, coin: {round(self.position.total_size, 5)}\n"
                message += f"Position AvPx, USD: {round(self.position.avg_entry_price, 2)}\n"
                asyncio.create_task(telegram.async_send_message(message, TG_Groups.MainGroup))
                self.print(message)
            else:
                to_print = f"{order.order_subtype} pnl: {pnl} Bal {int(balance)} Pos {round(self.position.total_size, 5)} sz {round(change, 5)}"
                to_print += f" AvPx {int(self.position.avg_entry_price)} CurPx {int(current_price)}"
                to_print += f" Dt {datetime.datetime.fromtimestamp(execution_time.timestamp()).strftime('%Y-%m-%d %H:%M')}"
                to_print += f" i {candle_index} vol {int(self.volume)}"
                self.print(to_print)
            self.position.realized_pnl = 0.0
            self.update_equity_curve(balance, candle_index)
            self.ask_orders.remove(order)
            # Calculate stop loss based on average entry price (2x ATR above avg entry)
        order.executed = True
        self.last_executed_order = order if order.order_subtype.startswith('limit') else None
        self.order_web_counter.update_market_indicators(df, candle_index)
        # Remove executed order from active orders
        # self.orders = [o for o in self.orders if not o.executed]
        self.bid_orders, self.ask_orders = self.order_web_counter.expand_web_side(order.order_side, 
                                                                                  order.size,
                                                                                  execution_price, 
                                                                                  execution_time, 
                                                                                  self.position.total_size,
                                                                                  self.bid_orders,
                                                                                  self.ask_orders)
        if abs(self.position.total_size) <= self.min_size:
            self.position.total_size = 0
            self.position.avg_entry_price = 0.0
            self.position.total_cost = 0.0
            self.position.last_update_time = execution_time
        # for o in self.bid_orders:
        #     if o.to_delete:
        #         self.bid_orders.remove(o)
        # for o in self.ask_orders:
        #     if o.to_delete:
                # self.ask_orders.remove(o)
        # self.print(f"pos: {self.position.total_size}")
        # self.print(f"Updated order web:")
        # self.print(f"Cur px: {current_price}")
        # self.print('EXPAND WEB SIDE')
        # for o in self.ask_orders[::-1]:
        #     self.print(f"{o.order_side} px:{o.price} sz:{o.size} type:{o.order_subtype} #{o.index} to_change:{o.to_change}")
        # self.print(f"---- CURRENT PRICE: {current_price} -----")
        # for o in self.bid_orders:
        #     self.print(f"{o.order_side} px:{o.price} sz:{o.size} type:{o.order_subtype} #{o.index} to_change:{o.to_change}")

        # print('\n\n')
        # Note: Web expansion will be handled at the end of the candle to prevent cascade
    
    
    def _close_position(self, position: AccumulatingPosition, exit_price: float, exit_time: pd.Timestamp, reason: str, candle_index: int, live_mode: bool = False):
        """Close a position and calculate P&L"""
        # self.print(f"Top PNL erased: cl.px:{round(self.position.close_price, 3)} t.pnl:{round(self.position.top_pnl, 2)}")
        self.position.top_pnl = 0
        self.position.close_price = 0
        self.mode = 'mm_mode'
        # Prevent double-closing
        if position.is_flat():
            # self.print(f"Position already closed, skipping")
            return
            
        # self.print(f"Closing position at {exit_price} {reason=}")
        
        # Calculate P&L
        pnl = position.get_pnl(exit_price)
        
        # Apply fees
        trade_value = exit_price * abs(position.total_size)
        self.volume += trade_value
        if reason == "take profit":
            fees = trade_value * self.exchange_fee_maker
        else:
            fees = trade_value * self.exchange_fee_taker
        self.fees += fees
        if reason == "stop loss":
            self.stop_losses['volume'] += trade_value
            self.stop_losses['pnl'] += pnl
            self.stop_losses['i'] += 1
        elif reason == "take profit":
            self.take_profits['volume'] += trade_value
            self.take_profits['pnl'] += pnl
            self.take_profits['i'] += 1
        elif reason == "top pnl":
            self.pnl_limits['volume'] += trade_value
            self.pnl_limits['pnl'] += pnl
            self.pnl_limits['i'] += 1
        elif reason == 'Weak trend':
            self.trend_strength_exits['volume'] += trade_value
            self.trend_strength_exits['pnl'] += pnl
            self.trend_strength_exits['i'] += 1

        # Update balance
        self.balance += pnl - fees
        if live_mode:
            message = f"SIMULATOR:\n"
            message += f"Closed position: {reason}\n"
            message += f"{datetime.datetime.fromtimestamp(exit_time.timestamp()).strftime('%Y-%m-%d %H:%M:%S')} \n"
            message += f"Size, coin: {round(position.total_size, 5)}\n"
            message += f"Size, USD: {round(trade_value, 2)}\n"
            message += f"Pnl, USD: {round(pnl, 2)}\n"
            message += f"Fees, USD: {round(fees, 2)}\n"
            message += f"Balance, USD: {int(self.balance)}\n"
            message += f"Price, USD: {round(exit_price, 2)}\n"
            message += f"Position AvPx, USD: {round(position.avg_entry_price, 2)}\n"
            asyncio.create_task(telegram.async_send_message(message, TG_Groups.MainGroup))
            self.print(message)
        else:
            message = f"{reason} \n{datetime.datetime.fromtimestamp(exit_time.timestamp()).strftime('%Y-%m-%d %H:%M:%S')} \n sz {round(position.total_size, 5)} \n pnl {round(pnl, 2)} \n fee {round(fees, 2)} \n bal {int(self.balance)} \n px {round(exit_price, 2)} \n avpx {round(position.avg_entry_price, 2)} \n vol {int(self.volume)}"
            self.print(message)
        
        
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
        self.order_web_counter.first_bid_price = 0
        self.order_web_counter.first_ask_price = 0
        self.last_executed_order = None
        
        # Reset regime tracking to allow fresh parameter calculation
        
        # Update equity curve
        self.update_equity_curve(self.balance, candle_index)
    
    def update_equity_curve(self, balance, candle_index: int):
        self.equity_curve.append(balance)
        self.equity_curve_indices.append(candle_index)
        
        # Update drawdown
        if balance > self.peak_balance:
            self.peak_balance = balance
        else:
            self.current_drawdown = (self.peak_balance - balance) / self.peak_balance
        # Drawdown-based risk adaptation
        # self.risk_widen = 1.0 + min(0.5, self.current_drawdown * 2.0)
    
    def plot_performance(self, save_path: str = "trading_performance.png"):
        """Plot trading performance visualization"""
        
        # Create figure with structured subplots (Equity | Drawdown/Returns | Summaries)
        fig = plt.figure(figsize=(16, 12), constrained_layout=True)
        gs = GridSpec(3, 2, figure=fig, height_ratios=[1.2, 1.0, 1.0])
        
        # X-axis as actual candle indices where balance changed
        x_indices = np.array(self.equity_curve_indices)
        
        # 1. Balance Curve (top, full width)
        ax_equity = fig.add_subplot(gs[0, :])
        ax_equity.plot(x_indices, self.equity_curve, 'b-', linewidth=1.5, label='Account Balance')
        ax_equity.axhline(y=self.start_balance, color='r', linestyle='--', alpha=0.7, label='Starting Balance')
        ax_equity.set_title('Account Balance Over Time', fontsize=14, fontweight='bold')
        ax_equity.set_ylabel('Balance ($)', fontsize=12)
        ax_equity.set_xlabel('Candle Index', fontsize=12)
        ax_equity.legend()
        ax_equity.grid(True, alpha=0.3)
        if len(x_indices) > 0:
            ax_equity.set_xlim(x_indices[0], x_indices[-1])
        # 2. Drawdown (middle-left)
        ax_draw = fig.add_subplot(gs[1, 0])
        drawdown_series = []
        peak = self.start_balance
        for balance in self.equity_curve:
            if balance > peak:
                peak = balance
            drawdown = (peak - balance) / peak * 100
            drawdown_series.append(drawdown)
        
        ax_draw.fill_between(x_indices, drawdown_series, 0, alpha=0.3, color='red')
        ax_draw.plot(x_indices, drawdown_series, 'r-', linewidth=1)
        ax_draw.set_title('Drawdown (%)', fontsize=14, fontweight='bold')
        ax_draw.set_ylabel('Drawdown (%)', fontsize=12)
        ax_draw.set_xlabel('Candle Index', fontsize=12)
        ax_draw.grid(True, alpha=0.3)
        if len(x_indices) > 0:
            ax_draw.set_xlim(x_indices[0], x_indices[-1])
        # 3. Returns Distribution (middle-right)
        ax_ret = fig.add_subplot(gs[1, 1])
        returns = np.diff(self.equity_curve)
        # Filter out zero returns with a small threshold to avoid floating point issues
        threshold = 0.01  # Consider changes less than $0.01 as zero
        non_zero_returns = returns[np.abs(returns) > threshold]
        
        if len(non_zero_returns) > 0:
            # Use fewer bins to better show the distribution
            bins = min(30, len(non_zero_returns) // 10) if len(non_zero_returns) > 50 else 10
            ax_ret.hist(non_zero_returns, bins=bins, alpha=0.7, color='blue', edgecolor='black')
            ax_ret.axvline(x=0, color='red', linestyle='--', alpha=0.7)
            ax_ret.set_title(f'Returns Distribution (>{threshold:.2f}$)', fontsize=14, fontweight='bold')
            ax_ret.set_xlabel('Return ($)', fontsize=12)
            ax_ret.set_ylabel('Frequency', fontsize=12)
            ax_ret.grid(True, alpha=0.3)
            
            # Add some statistics on the plot
            mean_return = np.mean(non_zero_returns)
            std_return = np.std(non_zero_returns)
            ax_ret.text(0.02, 0.98, f'Mean: ${mean_return:.2f}\nStd: ${std_return:.2f}\nCount: {len(non_zero_returns)}', 
                    transform=ax_ret.transAxes, verticalalignment='top', fontsize=10,
                    bbox=dict(boxstyle="round,pad=0.3", facecolor="white", alpha=0.8))
        else:
            ax_ret.text(0.5, 0.5, 'No significant returns to display', ha='center', va='center', transform=ax_ret.transAxes)
            ax_ret.set_title('Returns Distribution (Non-Zero)', fontsize=14, fontweight='bold')
        
        # 4a. Performance Metrics (bottom-left)
        ax_summary = fig.add_subplot(gs[2, 0])
        ax_summary.axis('off')
        
        # Calculate metrics
        total_return = (self.balance - self.start_balance) / self.start_balance * 100
        max_drawdown = max(drawdown_series)
        
        # Use non-zero returns for trade statistics (same threshold as histogram)
        threshold = 0.01
        non_zero_returns = returns[np.abs(returns) > threshold]
        total_trades = len(non_zero_returns)
        winning_trades = len([r for r in non_zero_returns if r > 0])
        losing_trades = len([r for r in non_zero_returns if r < 0])
        win_rate = winning_trades / total_trades * 100 if total_trades > 0 else 0
        
        avg_win = np.mean([r for r in non_zero_returns if r > 0]) if winning_trades > 0 else 0
        avg_loss = np.mean([r for r in non_zero_returns if r < 0]) if losing_trades > 0 else 0
        
        # Create text summary
        summary_text = f"""
        PERFORMANCE SUMMARY
        
        Starting Balance: ${self.start_balance:,.2f}
        Final Balance: ${self.balance:,.2f}
        Total Return: {total_return:.2f}%
        Max Drawdown: {max_drawdown:.2f}%
        
        Significant Trades (>${threshold:.2f}): {total_trades:,}
        Winning Trades: {winning_trades:,}
        Losing Trades: {losing_trades:,}
        Win Rate: {win_rate:.2f}%
        
        Average Win: ${avg_win:.2f}
        Average Loss: ${avg_loss:.2f}
        Profit Factor: {abs(avg_win * winning_trades / (avg_loss * losing_trades)):.4f} (if avg_loss != 0)

        TRADING STATS
        
        Stop Losses: {self.stop_losses['i']}  | Vol: {int(self.stop_losses['volume'])}  | PnL: {int(self.stop_losses['pnl'])}
        Take Profits: {self.take_profits['i']}  | Vol: {int(self.take_profits['volume'])}  | PnL: {int(self.take_profits['pnl'])}
        PnL Limits: {self.pnl_limits['i']}  | Vol: {int(self.pnl_limits['volume'])}  | PnL: {int(self.pnl_limits['pnl'])}
        Trend Exits: {self.trend_strength_exits['i']}  | Vol: {int(self.trend_strength_exits['volume'])}  | PnL: {int(self.trend_strength_exits['pnl'])}
        Reversals: {self.reversals['i']}  | Vol: {int(self.reversals['volume'])}  | PnL: {int(self.reversals['pnl'])}
        Limit Orders: {self.limit_orders['i']}  | Vol: {int(self.limit_orders['volume'])}  | PnL: {int(self.limit_orders['pnl'])}
        Fees Paid: {int(self.fees)}
        Total Vol, $: {int(self.volume)}
        """
        
        ax_summary.text(0.05, 0.95, summary_text, transform=ax_summary.transAxes, fontsize=12,
                        verticalalignment='top', fontfamily='monospace',
                        bbox=dict(boxstyle="round,pad=0.5", facecolor="lightgray", alpha=0.8))

        # 4b. Settings (two columns) (bottom-right)
        ax_stats = fig.add_subplot(gs[2, 1])
        ax_stats.axis('off')
        # Prepare two columns of settings inside a single text box to avoid overlap
        settings_items = list(config['SETTINGS'].items())
        mid_index = (len(settings_items) + 1) // 2
        col1_items = settings_items[:mid_index]
        col2_items = settings_items[mid_index:]

        col1_lines = [f"{k}: {v}" for k, v in col1_items]
        col2_lines = [f"{k}: {v}" for k, v in col2_items]
        pad_width = (max((len(line) for line in col1_lines), default=0) + 4)
        combined_lines = []
        max_rows = max(len(col1_lines), len(col2_lines))
        for i in range(max_rows):
            left = col1_lines[i] if i < len(col1_lines) else ""
            right = col2_lines[i] if i < len(col2_lines) else ""
            combined_lines.append("    " + left.ljust(pad_width) + right)
        combined_text = "\n" + "\n".join(combined_lines)

        # Draw combined settings box first
        ax_stats.text(0.03, 0.93, combined_text, transform=ax_stats.transAxes, fontsize=11,
                      verticalalignment='top', fontfamily='monospace',
                      bbox=dict(boxstyle="round,pad=0.5", facecolor="white", alpha=0.85))

        # Header on top, drawn last so it's not covered
        ax_stats.text(0.5, 0.98, 'SETTINGS', transform=ax_stats.transAxes, fontsize=12,
                      fontweight='bold', ha='center', va='top', zorder=10)
        
        plt.savefig(save_path, dpi=300, bbox_inches='tight')
        # plt.show()
        
        print(f"Performance chart saved to: {save_path}")
        print(summary_text)

    def check_asks(self, price, timestamp, candle_index, df, ask_spread, live_mode: bool = False):
        # price = float(price) if isinstance(price, str) else price
        if self.algo_mode:
            self.check_triggers(price, timestamp, candle_index, live_mode)
        for ask_order in list(self.ask_orders):
            # if ask_order.is_algo_order and not self.web_close_mode:
            #     if self.last_executed_order and self.last_executed_order.order_side == ask_order.order_side:
            #         if self.last_executed_order.price * (1 - ask_spread * self.spread_threshold) <= ask_order.price:
            #             if self.position.total_size < 0:
            #                 continue
            should_execute, execution_price = self.should_order_execute(ask_order, price)
            if should_execute:
                self.execute_order(ask_order, execution_price, timestamp, candle_index, df, live_mode)
        # self.check_top_pnl(price, timestamp, candle_index)
    
    def check_bids(self, price, timestamp, candle_index, df, bid_spread, live_mode: bool = False):
        # price = float(price) if isinstance(price, str) else price
        if self.algo_mode:
            self.check_triggers(price, timestamp, candle_index, live_mode)
        for bid_order in list(self.bid_orders):
            # if bid_order.is_algo_order and not self.web_close_mode:
            #     if self.last_executed_order and self.last_executed_order.order_side == bid_order.order_side:
            #         if self.position.total_size > 0:
            #             if self.last_executed_order.price * (1 + bid_spread * self.spread_threshold) >= bid_order.price:
            #                 continue
            should_execute, execution_price = self.should_order_execute(bid_order, price)
            if should_execute:
                self.execute_order(bid_order, execution_price, timestamp, candle_index, df, live_mode)
        # self.check_top_pnl(price, timestamp, candle_index)
    
    def check_top_pnl(self, price: float, timestamp: pd.Timestamp, candle_index: int, live_mode: bool = False):
        pnl = self.position.get_pnl(price)
        limit_pnl = abs(self.position.total_size) * price * self.base_fee_taker * self.pnl_step
        if pnl >= limit_pnl:
            if pnl > self.position.top_pnl:
                self.position.top_pnl = pnl
                if self.position.is_long():
                    self.position.close_price = self.position.avg_entry_price + (price - self.position.avg_entry_price) * self.pnl_cream
                elif self.position.is_short():
                    self.position.close_price = self.position.avg_entry_price - (self.position.avg_entry_price - price) * self.pnl_cream
                # self.print(f"Top PNL upd px:{price} cl.px:{round(self.position.close_price, 3)} t.pnl:{round(self.position.top_pnl, 2)}")
        if self.position.top_pnl > 0 and pnl <= self.position.top_pnl * self.pnl_cream:
            if self.position.total_size >= 0:
                close_price = self.position.close_price * (1 - self.slippage)
            elif self.position.total_size <= 0:
                close_price = self.position.close_price * (1 + self.slippage)
            self._close_position(self.position, close_price, timestamp, "top pnl", candle_index, live_mode)
            # self.position.close_price = price

    @staticmethod
    def _normalize_timestamp(value: object) -> pd.Timestamp:
        """Coerce timestamps expressed as epoch numbers or strings into pd.Timestamp.

        Guards against passing large epoch values as raw strings which pandas would
        interpret as calendar years, causing OutOfBoundsDatetime errors.
        """
        if isinstance(value, pd.Timestamp):
            return value
        if isinstance(value, np.datetime64):
            return pd.Timestamp(value)
        if isinstance(value, datetime.datetime):
            return pd.Timestamp(value)

        def _from_numeric(num: float) -> pd.Timestamp:
            if pd.isna(num):
                raise ValueError("Timestamp value is NaN")
            try:
                num_int = int(num)
            except (TypeError, ValueError) as exc:
                raise ValueError("Invalid numeric timestamp") from exc

            abs_num = abs(num_int)
            if abs_num >= 1_000_000_000_000_000_000:
                unit = 'ns'
            elif abs_num >= 1_000_000_000_000_000:
                unit = 'us'
            elif abs_num >= 1_000_000_000_000:
                unit = 'ms'
            else:
                unit = 's'

            try:
                return pd.to_datetime(num_int, unit=unit)
            except (OverflowError, ValueError):
                for candidate in ('ns', 'us', 'ms', 's'):
                    try:
                        return pd.to_datetime(num_int, unit=candidate)
                    except (OverflowError, ValueError):
                        continue
                raise

        if isinstance(value, (int, np.integer)):
            return _from_numeric(value)
        if isinstance(value, (float, np.floating)):
            return _from_numeric(value)
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("Timestamp string is empty")
            if stripped.isdigit():
                return _from_numeric(int(stripped))
            try:
                float_val = float(stripped)
            except ValueError:
                float_val = None
            if float_val is not None and not np.isnan(float_val):
                return _from_numeric(float_val)
            try:
                return pd.to_datetime(stripped)
            except (OverflowError, ValueError) as exc:
                raise ValueError(f"Unable to parse timestamp string '{value}'") from exc

        raise ValueError(f"Unsupported timestamp type: {type(value)}")

    def simulate_candle(self, candle: Candle, prediction: PredictionResult, df: pd.DataFrame, candle_index: int, live_mode: bool = False):
        if live_mode:
            candle.open = float(candle.open)
            candle.high = float(candle.high)
            candle.low = float(candle.low)
            candle.close = float(candle.close)
            candle.timestamp = self._normalize_timestamp(candle.timestamp)
        """Simulate trading for a single candle"""
        # if self.close_on_weak_trend:
        #     if self.position.total_size > 0:
        #         if prediction.trend_strength < self.order_web_counter.trend_treshold:
        #             self._close_position(self.position, candle.open, candle.timestamp, "Weak trend", candle_index, live_mode)
        #     elif self.position.total_size < 0:
        #         if prediction.trend_strength > -self.order_web_counter.trend_treshold:
        #             self._close_position(self.position, candle.open, candle.timestamp, "Weak trend", candle_index, live_mode)

        # Get current market conditions
        # Create order web only if we don't have any orders
        # Execute orders that are triggered by the candle
        # IF OPEN IS HIGHER THAN CLOSE:
        ask_spread = self.order_web_counter.trade_params.get('ask_spread', 0)
        bid_spread = self.order_web_counter.trade_params.get('bid_spread', 0)
        if candle.open >= candle.close:
        # FIRST MOVE FROM OPEN TO HIGH (ASKS)
            # self.check_asks(candle.high, candle.timestamp)
        
            self.check_asks(candle.open, candle.timestamp, candle_index, df, ask_spread, live_mode)
            self.check_bids(candle.open, candle.timestamp, candle_index, df, bid_spread, live_mode)

            self.check_bids(candle.high, candle.timestamp, candle_index, df, bid_spread, live_mode)
            self.check_asks(candle.high, candle.timestamp, candle_index, df, ask_spread, live_mode)
        # SECOND MOVE FROM HIGH TO LOW (BIDS)
            # self.check_bids(candle.low, candle.timestamp)
            self.check_asks(candle.low, candle.timestamp, candle_index, df, ask_spread, live_mode)
            self.check_bids(candle.low, candle.timestamp, candle_index, df, bid_spread, live_mode)
            # LAST MOVE FROM LOW TO CLOSE (ASKS)
            # self.check_asks(candle.close, candle.timestamp)
            self.check_bids(candle.close, candle.timestamp, candle_index, df, bid_spread, live_mode)
            self.check_asks(candle.close, candle.timestamp, candle_index, df, ask_spread, live_mode)
        elif candle.open <= candle.close:
            self.check_asks(candle.open, candle.timestamp, candle_index, df, ask_spread, live_mode)
            self.check_bids(candle.open, candle.timestamp, candle_index, df, bid_spread, live_mode)

            self.check_bids(candle.low, candle.timestamp, candle_index, df, bid_spread, live_mode)
            self.check_asks(candle.low, candle.timestamp, candle_index, df, ask_spread, live_mode)
        # SECOND MOVE FROM HIGH TO LOW (BIDS)
            # self.check_bids(candle.low, candle.timestamp)
            self.check_asks(candle.high, candle.timestamp, candle_index, df, ask_spread, live_mode)
            self.check_bids(candle.high, candle.timestamp, candle_index, df, bid_spread, live_mode)
            # LAST MOVE FROM LOW TO CLOSE (ASKS)
            # self.check_asks(candle.close, candle.timestamp)
            self.check_bids(candle.close, candle.timestamp, candle_index, df, bid_spread, live_mode)
            self.check_asks(candle.close, candle.timestamp, candle_index, df, ask_spread, live_mode)
        #     # FIRST MOVE FROM OPEN TO LOW (BIDS)
        #     # self.check_bids(candle.low, candle.timestamp)
        #     self.check_asks(candle.low, candle.timestamp, candle_index, df, ask_spread)
        #     # SECOND MOVE FROM LOW TO HIGH (ASKS)
        #     # self.check_asks(candle.high, candle.timestamp)
        #     self.check_bids(candle.high, candle.timestamp, candle_index, df, bid_spread)
        #     # LAST MOVE FROM HIGH TO CLOSE (BIDS)
        #     # self.check_bids(candle.close, candle.timestamp)
        #     self.check_asks(candle.close, candle.timestamp, candle_index, df, ask_spread)
        self.order_web_counter.update_market_indicators(df, candle_index)
        
        # Indicator-driven recalculation each candle (no regime) or on regime change
        # Indicator-only mode: recalc spreads/sizes and rebuild web EVERY candle
        # Skip order placement during BREAKOUT only in regime-mode

        # Create/refresh order web BEFORE simulating intrabar price path so triggers can fire
        bid_orders, ask_orders, trend_regime = self.order_web_counter.create_order_web(
                                                            candle.close,
                                                            candle.timestamp, 
                                                            self.last_executed_order,
                                                            self.position.total_size,
                                                            self.balance,
                                                            prediction,
                                                            self.bid_orders,
                                                            self.ask_orders)  # No orderbook data in simulation
        # self.print(f"{candle.timestamp=}")
        # self.print(f"{candle.open=}")
        # self.print(f"{candle.high=}")
        # self.print(f"{candle.low=}")
        # self.print(f"{candle.close=}")
        # self.print(f"{candle.volume=}")
        # self.print(f"{candle.volume_coin=}")
        # self.print(f"{candle.volume_usd=}\n")
        # if not live_mode:
        #     self.print(f"{self.unpack_prediction(prediction)}\n")
        # self.print(f"{self.unpack_prediction(prediction)}\n")
        if bid_orders or ask_orders:
            # if abs(self.position.total_size) > 1.5:
            #     if bid_orders != self.bid_orders and ask_orders != self.ask_orders:
            #         self.print(f"New order web for candle")
            #         self.print(f"{self.order_web_counter.trade_params['web_depth']=}")
            #         self.print(f"pos: {self.position.total_size}")
            #         self.print(f"Cur px: {candle.close}")
            # self.print('NEW ORDER WEB')
            # for o in ask_orders[::-1]:
            #     self.print(f"{o.order_side} px:{o.price} sz:{o.size} type:{o.order_subtype} #{o.index} to_change:{o.to_change}")
            # self.print(f"----- CURRENT PRICE: {candle.close} -----")
            # for o in bid_orders:
            #     self.print(f"{o.order_side} px:{o.price} sz:{o.size} type:{o.order_subtype} #{o.index} to_change:{o.to_change}")

            #         print('\n\n')
            # if abs(self.position.total_size) > self.min_size:
                # self.print('ALARM')
                # self.print(f"Position size: {self.position.total_size}")
                # self.print(f"Position close price: {self.position.close_price}")
                # self.print(f"Position top PNL: {self.position.top_pnl}")
                # self.print(f"Position avg entry price: {self.position.avg_entry_price}")
            self.bid_orders = bid_orders
            self.ask_orders = ask_orders
        elif abs(self.position.total_size) < self.min_size_treshold:
            self.bid_orders = []
            self.ask_orders = []

    def get_results(self) -> TradingResult:
        """Calculate and return final trading results"""
        
        # For now, use simplified statistics since we don't track individual trades
        # In a real implementation, you'd track each position close as a trade
        
        # Calculate basic statistics based on equity curve
        # pnl = self.position.get_pnl(self.prediction_module.candles_df.iloc[-1].close)

        # self.balance = self.balance + pnl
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
            regime_performance={},
            stop_losses=self.stop_losses,
            take_profits=self.take_profits,
            pnl_limits=self.pnl_limits,
            trend_strength_exits=self.trend_strength_exits  # Would need to be populated
        )


########################################################
    # M A I N   F U N C T I O N #
########################################################    

class PredictionCacheDB:
    """Lightweight SQLite cache for predictions to avoid RAM accumulation.
    Uses timestamp (epoch ms) as the primary key to make caches mergeable across files.
    """
    def __init__(self, db_path: str):
        self.db_path = db_path
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            # Reduce mmap size on macOS to avoid excessive virtual memory mapping
            try:
                if platform.system() == 'Darwin':
                    # 512 MB
                    conn.execute("PRAGMA mmap_size=536870912;")
                else:
                    conn.execute("PRAGMA mmap_size=30000000000;")
            except Exception:
                pass
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS predictions (
                    ts INTEGER PRIMARY KEY, -- epoch ms
                    i INTEGER,              -- optional original index
                    volatility_score REAL,
                    trend_strength REAL,
                    timestamp TEXT,
                    resistance REAL,
                    support REAL,
                    bb_upper REAL,
                    bb_lower REAL,
                    atr_upper REAL,
                    atr_lower REAL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS indicators (
                    ts INTEGER PRIMARY KEY, -- epoch ms
                    i INTEGER,              -- optional original index
                    atr_long REAL,
                    bb_upper_long REAL,
                    bb_lower_long REAL
                )
                """
            )
            # Ensure flexible payload column exists for storing ALL indicators compactly
            try:
                cur = conn.execute("PRAGMA table_info(indicators)")
                cols = {row[1] for row in cur.fetchall()}
                if 'payload' not in cols:
                    conn.execute("ALTER TABLE indicators ADD COLUMN payload TEXT")
            except Exception:
                # If PRAGMA or ALTER fails, continue; we will operate without payload
                pass
            conn.execute("CREATE INDEX IF NOT EXISTS idx_predictions_i ON predictions(i)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_indicators_i ON indicators(i)")

    def read_meta(self) -> dict:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute("SELECT key, value FROM meta")
            return {k: v for k, v in cur.fetchall()}

    def write_meta(self, meta: dict):
        with sqlite3.connect(self.db_path) as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                list((str(k), str(v)) for k, v in meta.items())
            )
            conn.commit()

    def count_predictions(self) -> int:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute("SELECT COUNT(*) FROM predictions")
            row = cur.fetchone()
            return int(row[0]) if row else 0

    def existing_keys(self) -> set:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute("SELECT ts FROM predictions")
            return {int(r[0]) for r in cur.fetchall()}

    def insert_predictions(self, rows: list, conn: sqlite3.Connection):
        if not rows:
            return
        conn.executemany(
            """
            INSERT OR REPLACE INTO predictions(
                ts, i, volatility_score, trend_strength, timestamp, resistance, support, bb_upper, bb_lower, atr_upper, atr_lower
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows
        )
        conn.commit()

    def existing_indicator_keys(self) -> set:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute("SELECT ts FROM indicators")
            return {int(r[0]) for r in cur.fetchall()}

    def ensure_indicators_all_table(self, columns: list[str]):
        """Ensure a wide indicators table exists with one column per indicator.
        Columns are created as REAL. 'ts' (PRIMARY KEY) and 'i' are always present.
        """
        if not columns:
            return
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS indicators_all (
                    ts INTEGER PRIMARY KEY,
                    i INTEGER
                )
                """
            )
            # Add any missing columns
            cur = conn.execute("PRAGMA table_info(indicators_all)")
            existing = {row[1] for row in cur.fetchall()}
            for col in columns:
                if col in ("ts", "i"):
                    continue
                if col not in existing:
                    try:
                        conn.execute(f"ALTER TABLE indicators_all ADD COLUMN {col} REAL")
                    except Exception:
                        # If creation fails (e.g., bad name), skip this column
                        pass
            conn.execute("CREATE INDEX IF NOT EXISTS idx_indicators_all_i ON indicators_all(i)")

    def insert_indicators_all(self, rows: list[tuple], columns: list[str], conn: sqlite3.Connection):
        """Upsert rows into indicators_all with provided columns.
        rows are tuples of (ts, i, values...) matching columns order.
        """
        if not rows or not columns:
            return
        # Build dynamic SQL
        col_list = ", ".join(["ts", "i"] + columns)
        placeholders = ", ".join(["?", "?"] + ["?"] * len(columns))
        sql = f"INSERT OR REPLACE INTO indicators_all({col_list}) VALUES({placeholders})"
        conn.executemany(sql, rows)
        conn.commit()

    def insert_indicators(self, rows: list, conn: sqlite3.Connection):
        if not rows:
            return
        # Determine if payload column exists to decide insert shape
        try:
            cur = conn.execute("PRAGMA table_info(indicators)")
            cols = {row[1] for row in cur.fetchall()}
            has_payload = 'payload' in cols
        except Exception:
            has_payload = False
        if has_payload:
            conn.executemany(
                """
                INSERT OR REPLACE INTO indicators(
                    ts, i, atr_long, bb_upper_long, bb_lower_long, payload
                ) VALUES(?, ?, ?, ?, ?, ?)
                """,
                rows
            )
        else:
            conn.executemany(
                """
                INSERT OR REPLACE INTO indicators(
                    ts, i, atr_long, bb_upper_long, bb_lower_long
                ) VALUES(?, ?, ?, ?, ?)
                """,
                [r[:5] for r in rows]
            )
        conn.commit()

    def get_indicators_by_ts(self, ts_ms: int, conn: sqlite3.Connection) -> Optional[dict]:
        # Try fetching including payload; fallback to legacy 3-column read
        result: dict | None = None
        try:
            cur = conn.execute(
                "SELECT atr_long, bb_upper_long, bb_lower_long, payload FROM indicators WHERE ts=?",
                (int(ts_ms),)
            )
            row = cur.fetchone()
            if row:
                atr_long, bb_u_l, bb_l_l, payload = row
                # Robust float coercion (handles bytes/str/np types)
                def _to_float_safe(v):
                    if v is None:
                        return None
                    try:
                        if isinstance(v, (bytes, bytearray)):
                            v = v.decode(errors='ignore')
                        return float(v)
                    except Exception:
                        return None
                result = {
                    'atr_long': _to_float_safe(atr_long),
                    'bb_upper_long': _to_float_safe(bb_u_l),
                    'bb_lower_long': _to_float_safe(bb_l_l),
                }
                if payload:
                    try:
                        payload_dict = json.loads(payload)
                        if isinstance(payload_dict, dict):
                            # Merge without overriding explicit fields
                            for k, v in payload_dict.items():
                                if k not in result:
                                    result[k] = v
                    except Exception:
                        pass
        except Exception:
            result = None
        if result is None:
            # Legacy schema
            cur = conn.execute(
                "SELECT atr_long, bb_upper_long, bb_lower_long FROM indicators WHERE ts=?",
                (int(ts_ms),)
            )
            row = cur.fetchone()
            if not row:
                return None
            atr_long, bb_u_l, bb_l_l = row
            def _to_float_safe(v):
                if v is None:
                    return None
                try:
                    if isinstance(v, (bytes, bytearray)):
                        v = v.decode(errors='ignore')
                    return float(v)
                except Exception:
                    return None
            result = {
                'atr_long': _to_float_safe(atr_long),
                'bb_upper_long': _to_float_safe(bb_u_l),
                'bb_lower_long': _to_float_safe(bb_l_l),
            }
        return result

    def get_prediction_by_ts(self, ts_ms: int, conn: sqlite3.Connection) -> Optional[PredictionResult]:
        cur = conn.execute(
            "SELECT volatility_score, trend_strength, timestamp, resistance, support, bb_upper, bb_lower, atr_upper, atr_lower FROM predictions WHERE ts=?",
            (int(ts_ms),)
        )
        row = cur.fetchone()
        if not row:
            return None
        vol, trend, ts, res, sup, bb_u, bb_l, atr_u, atr_l = row
        ts_parsed = pd.to_datetime(ts) if ts else None
        return PredictionResult(
            volatility_score=float(vol) if vol is not None else 0.0,
            trend_strength=float(trend) if trend is not None else 0.0,
            timestamp=ts_parsed,
            resistance=res,
            support=sup,
            bb_upper=bb_u,
            bb_lower=bb_l,
            atr_upper=atr_u,
            atr_lower=atr_l
        )

def compute_predictions(df: pd.DataFrame, to_compute: list[int], prediction_module: PredictionModule, indices: list[int],
                    idx_to_ts: dict[int, int], cache_db: PredictionCacheDB, cache_db_path: str, meta: dict, sim_candles: list[Candle]):
    print(f"Computing {len(to_compute)} predictions")
            # Multiprocessing: use fork on Linux (shared memory), spawn+initializer elsewhere
            # choose chunk size to limit task overhead while keeping load balanced
    sim_procs = os.cpu_count() - 1
    # sim_procs = 1
    print(f"{sim_procs=}")
    is_linux = platform.system() == 'Linux'
    if is_linux:
        try:
            mp.set_start_method('fork', force=True)
        except RuntimeError:
            pass
    if is_linux:
        global _PM
        _PM = prediction_module
    def _ranges_from_sorted_list(sorted_list):
        if not sorted_list:
            return []
        ranges_local = []
        start = prev = sorted_list[0]
        for x in sorted_list[1:]:
            if x == prev + 1:
                prev = x
                continue
            ranges_local.append((start, prev + 1))
            start = prev = x
        ranges_local.append((start, prev + 1))
        return ranges_local
    to_compute.sort()
    chunk = max(10000, len(indices) // max(1, sim_procs * 100))
    # Split contiguous ranges and then further chunk large ranges
    contiguous = _ranges_from_sorted_list(to_compute)
    ranges = []
    for s, e in contiguous:
        cur = s
        while cur < e:
            ranges.append((cur, min(cur + chunk, e)))
            cur += chunk
    if is_linux and prediction_module is not None:
        with sqlite3.connect(cache_db_path) as conn:
            ctx = mp.get_context('fork')
            with ProcessPoolExecutor(max_workers=sim_procs, mp_context=ctx) as pool:
                futures = [(s, e, pool.submit(compute_prediction_chunk, s, e)) for (s, e) in ranges]
                for s, e, fut in futures:
                    try:
                        res_list = fut.result()
                        rows = []
                        for offset, pr in enumerate(res_list):
                            if pr is None:
                                continue
                            idx = s + offset
                            ts_ms = idx_to_ts.get(idx)
                            rows.append(
                                (
                                    ts_ms,
                                    idx,
                                    float(pr.volatility_score),
                                    float(pr.trend_strength),
                                    pr.timestamp.isoformat() if pr.timestamp is not None else None,
                                    pr.resistance,
                                    pr.support,
                                    getattr(pr, 'bb_upper', None),
                                    getattr(pr, 'bb_lower', None),
                                    getattr(pr, 'atr_upper', None),
                                    getattr(pr, 'atr_lower', None)
                                )
                            )
                        cache_db.insert_predictions(rows, conn)
                    except Exception as e:
                        print(f"Process chunk {s}-{e} failed: {e}")
    elif prediction_module is not None:
        with sqlite3.connect(cache_db_path) as conn:
            ctx = mp.get_context('spawn')
            with ProcessPoolExecutor(max_workers=sim_procs, mp_context=ctx, initializer=_init_prediction_worker, initargs=(sim_candles, sys.argv[1])) as pool:
                futures = [(s, e, pool.submit(compute_prediction_chunk, s, e)) for (s, e) in ranges]
                for s, e, fut in futures:
                    try:
                        res_list = fut.result()
                        rows = []
                        for offset, pr in enumerate(res_list):
                            if pr is None:
                                continue
                            idx = s + offset
                            ts_ms = idx_to_ts.get(idx)
                            rows.append(
                                (
                                    ts_ms,
                                    idx,
                                    float(pr.volatility_score),
                                    float(pr.trend_strength),
                                    pr.timestamp.isoformat() if pr.timestamp is not None else None,
                                    pr.resistance,
                                    pr.support,
                                    getattr(pr, 'bb_upper', None),
                                    getattr(pr, 'bb_lower', None),
                                    getattr(pr, 'atr_upper', None),
                                    getattr(pr, 'atr_lower', None)
                                )
                            )
                        cache_db.insert_predictions(rows, conn)
                        print(f"Saved/updated {len(rows)} predictions to {cache_db_path}")
                    except Exception as e:
                        print(f"Process chunk {s}-{e} failed: {e}")
    # Save meta and report
    try:
        cache_db.write_meta(meta)
        total = cache_db.count_predictions()
        print(f"Saved/updated {total} predictions to {cache_db_path}")
        telegram.send_message(f"Saved/updated {total} predictions to {cache_db_path}", TG_Groups.MainGroup)
    except Exception as e:
        print(f"Failed to finalize prediction cache {cache_db_path}: {e}")
        
def _process_daily_chunk_worker(chunk_data: dict, cache_db_path: str, existing_keys: set, config_path: str) -> tuple:
    """
    Worker function to process a single daily chunk.
    This runs in a separate process and only keeps the chunk data in memory.
    
    Args:
        chunk_data: Dict containing 'combined_df' (DataFrame with lookback+day), 'day_start_idx', 'day_end_idx'
        cache_db_path: Path to cache database
        existing_keys: Set of already cached timestamp keys
        config_path: Path to config file
    
    Returns:
        Tuple of (rows_count, rows_list) where rows_list contains prediction tuples
    """
    try:
        import configparser as _cp
        _cfg = _cp.ConfigParser()
        _cfg.read(config_path, "utf-8")
    except Exception:
        pass
    
    import pandas as pd
    from prediction_module import PredictionModule
    from market_extremes_calculator import MarketExtremesCalculator
    
    combined_df = chunk_data['combined_df']
    day_start_idx = chunk_data['day_start_idx']
    day_end_idx = chunk_data['day_end_idx']
    
    # Convert DataFrame to Candle objects (only for this chunk)
    chunk_candles = []
    for ts, row in combined_df.iterrows():
        chunk_candles.append(Candle([
            ts,
            float(row['open']),
            float(row['high']),
            float(row['low']),
            float(row['close']),
            float(row.get('volume', 0.0)),
            float(row.get('volume_coin', 0.0)),
            float(row.get('volume_usd', 0.0)),
        ]))
    
    # Create fresh PredictionModule for this chunk (simulating daily reboot)
    class _StubClient:
        def __init__(self):
            self.data_fetcher = type("DF", (), {"fetch_historical_data": lambda *a, **k: None})()
    
    stub = _StubClient()
    extremes_calc = MarketExtremesCalculator(stub)
    prediction_module = PredictionModule(
        candles=chunk_candles,
        tests=True,
        extremes_calculator=extremes_calc
    )
    
    # Build index to timestamp mapping and determine which candles need predictions
    idx_to_ts = {}
    indices_to_compute = []
    
    for i in range(day_start_idx, day_end_idx):
        if i < prediction_module.lookback_size:
            continue  # Skip if not enough history
        
        ts = combined_df.index[i]
        ts_ms = int(pd.Timestamp(ts).value // 1_000_000)
        idx_to_ts[i] = ts_ms
        
        # Only compute if not already in cache
        if ts_ms not in existing_keys:
            indices_to_compute.append(i)
    
    if not indices_to_compute:
        return (0, [])
    
    # Compute predictions for this chunk
    rows = []
    for i in indices_to_compute:
        try:
            pr = prediction_module._predict_single_candle(i)
            if pr is None:
                continue
            
            ts_ms = idx_to_ts[i]
            rows.append((
                ts_ms,
                i,
                float(pr.volatility_score),
                float(pr.trend_strength),
                pr.timestamp.isoformat() if pr.timestamp is not None else None,
                pr.resistance,
                pr.support,
                getattr(pr, 'bb_upper', None),
                getattr(pr, 'bb_lower', None),
                getattr(pr, 'atr_upper', None),
                getattr(pr, 'atr_lower', None)
            ))
        except Exception as e:
            print(f"  Error computing prediction for index {i}: {e}")
            continue
    
    return (len(rows), rows)

def precompute_daily_chunked_predictions(historical_data: pd.DataFrame, 
                                         cache_db_path: str,
                                         lookback_size: int,
                                         meta: dict) -> None:
    """
    Precompute predictions using daily chunks with daily resets (simulating 12:00 daily reboot).
    Uses multiprocessing and only keeps sliced dataframes in memory to save RAM.
    
    This function:
    1. Splits historical data into 24h chunks starting at midnight
    2. For each chunk, includes lookback_size candles from the previous day
    3. Creates a fresh PredictionModule for each chunk (simulating daily reboot)
    4. Calculates indicators and predictions for each chunk and caches them using multiprocessing
    
    Args:
        historical_data: Full historical DataFrame with datetime index
        cache_db_path: Path to SQLite cache database
        lookback_size: Number of candles needed for lookback
        meta: Metadata dict for cache
    """
    print(f"Starting daily chunked prediction precomputation (multiprocessing)...")
    print(f"Total historical data: {len(historical_data)} candles")
    print(f"Date range: {historical_data.index[0]} to {historical_data.index[-1]}")
    
    # Work on a copy to avoid modifying the original
    df = historical_data.copy()
    
    # Ensure datetime index
    if not isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.to_datetime(df.index)
    
    # Remove duplicates
    duplicates = df.index.duplicated().sum()
    if duplicates > 0:
        print(f"WARNING: Found {duplicates} duplicate timestamps, removing (keeping last)")
        df = df[~df.index.duplicated(keep='last')]
        df = df.sort_index()
    
    # Calculate timeframe interval in seconds
    timeframe = int(config['SETTINGS'].get('TIMEFRAME', 3))
    sec_mult = int(config['SETTINGS'].get('SEC_CANDLE_MULTIPLIER', 40))
    if timeframe == 0:
        interval_seconds = sec_mult
    else:
        interval_seconds = timeframe * 60
    
    # Split into daily chunks (24h starting at midnight)
    # Find first midnight in the data
    first_date = df.index[0].normalize()  # Start of day
    last_date = df.index[-1].normalize()
    
    # Generate daily boundaries (midnight to midnight) and prepare chunk data
    # We'll slice the dataframe for each chunk to save memory
    daily_chunk_tasks = []
    current_date = first_date
    
    while current_date <= last_date:
        day_start = current_date  # Midnight
        day_end = current_date + pd.Timedelta(days=1)  # Next midnight
        
        # Get candles for this day (inclusive start, exclusive end)
        day_mask = (df.index >= day_start) & (df.index < day_end)
        day_df = df[day_mask].copy()
        
        if len(day_df) > 0:
            # Get lookback candles from previous day (slice only what we need)
            lookback_start = day_start - pd.Timedelta(seconds=lookback_size * interval_seconds)
            lookback_mask = (df.index >= lookback_start) & (df.index < day_start)
            lookback_df = df[lookback_mask].copy()
            
            # Combine lookback + day data (only this slice in memory)
            if len(lookback_df) > 0:
                combined_df = pd.concat([lookback_df, day_df]).sort_index()
            else:
                combined_df = day_df.copy()
            
            # Remove duplicates
            combined_df = combined_df[~combined_df.index.duplicated(keep='last')].sort_index()
            
            # Determine day start index (after lookback)
            day_start_idx = len(lookback_df) if len(lookback_df) > 0 else 0
            day_end_idx = len(combined_df)
            
            # Store only the sliced dataframe and indices (not full df)
            daily_chunk_tasks.append({
                'date': current_date,
                'combined_df': combined_df,  # Only this chunk's data
                'day_start_idx': day_start_idx,
                'day_end_idx': day_end_idx
            })
        
        current_date += pd.Timedelta(days=1)
    
    # Free the full dataframe from memory (we only need the chunks now)
    del df
    print(f"Split into {len(daily_chunk_tasks)} daily chunks")
    
    # Initialize cache DB
    cache_db = PredictionCacheDB(cache_db_path)
    cache_db.write_meta(meta)
    
    # Check existing predictions to skip already computed chunks
    existing_keys = cache_db.existing_keys()
    print(f"Found {len(existing_keys)} existing predictions in cache")
    
    # Setup multiprocessing
    sim_procs = max(1, os.cpu_count() - 1)
    print(f"Using {sim_procs} processes for parallel computation")
    
    is_linux = platform.system() == 'Linux'
    if is_linux:
        try:
            mp.set_start_method('fork', force=True)
        except RuntimeError:
            pass
    
    # Process chunks in parallel
    total_predictions = 0
    processed_chunks = 0
    
    if is_linux:
        # Use fork context on Linux (shared memory)
        ctx = mp.get_context('fork')
        with ProcessPoolExecutor(max_workers=sim_procs, mp_context=ctx) as pool:
            futures = []
            for chunk_idx, chunk_task in enumerate(daily_chunk_tasks):
                future = pool.submit(_process_daily_chunk_worker, chunk_task, cache_db_path, existing_keys, sys.argv[1])
                futures.append((chunk_idx, chunk_task['date'], future))
            
            # Collect results and save to database
            for chunk_idx, day_date, future in futures:
                try:
                    count, rows = future.result()
                    if rows:
                        with sqlite3.connect(cache_db_path) as conn:
                            cache_db.insert_predictions(rows, conn)
                        total_predictions += count
                        processed_chunks += 1
                        print(f"Chunk {chunk_idx + 1}/{len(daily_chunk_tasks)} ({day_date.date()}): saved {count} predictions (total: {total_predictions})")
                    else:
                        print(f"Chunk {chunk_idx + 1}/{len(daily_chunk_tasks)} ({day_date.date()}): already cached, skipped")
                except Exception as e:
                    print(f"Chunk {chunk_idx + 1}/{len(daily_chunk_tasks)} ({day_date.date()}): failed: {e}")
    else:
        # Use spawn context on macOS/Windows
        ctx = mp.get_context('spawn')
        with ProcessPoolExecutor(max_workers=sim_procs, mp_context=ctx) as pool:
            futures = []
            for chunk_idx, chunk_task in enumerate(daily_chunk_tasks):
                future = pool.submit(_process_daily_chunk_worker, chunk_task, cache_db_path, existing_keys, sys.argv[1])
                futures.append((chunk_idx, chunk_task['date'], future))
            
            # Collect results and save to database
            for chunk_idx, day_date, future in futures:
                try:
                    count, rows = future.result()
                    if rows:
                        with sqlite3.connect(cache_db_path) as conn:
                            cache_db.insert_predictions(rows, conn)
                        total_predictions += count
                        processed_chunks += 1
                        print(f"Chunk {chunk_idx + 1}/{len(daily_chunk_tasks)} ({day_date.date()}): saved {count} predictions (total: {total_predictions})")
                    else:
                        print(f"Chunk {chunk_idx + 1}/{len(daily_chunk_tasks)} ({day_date.date()}): already cached, skipped")
                except Exception as e:
                    print(f"Chunk {chunk_idx + 1}/{len(daily_chunk_tasks)} ({day_date.date()}): failed: {e}")
    
    print(f"\nDaily chunked precomputation complete!")
    print(f"Processed {processed_chunks}/{len(daily_chunk_tasks)} chunks")
    print(f"Total predictions computed and cached: {total_predictions}")
    final_count = cache_db.count_predictions()
    print(f"Total predictions in cache: {final_count}")

def simulate_market_making(historical_data: pd.DataFrame, 
                          start_balance: float = 1000,
                          source_name: str = "",
                          lite_mode: bool = True,
                          start_position: float = 0.0,
                          start_pos_price: float = 0.0,
                          last_executed_order: Order = None) -> TradingResult:
    """Run the complete market making simulation"""
    # ensure minimal memory usage for simulation dataframe
    historical_data = optimize_df_dtypes(historical_data)
    # Ensure datetime index
    if not isinstance(historical_data.index, pd.DatetimeIndex):
        historical_data.index = pd.to_datetime(historical_data.index)
    
    # Remove duplicate timestamps (keep last occurrence) before processing
    duplicates = historical_data.index.duplicated().sum()
    if duplicates > 0:
        print(f"WARNING: Found {duplicates} duplicate timestamps in historical_data, removing (keeping last)")
        historical_data = historical_data[~historical_data.index.duplicated(keep='last')]
        historical_data = historical_data.sort_index()
    
    total_rows = len(historical_data)
    print(f"len_df={total_rows}")
    # Derive indicator windows from config (mirror PredictionModule)
    timeframe = int(config['SETTINGS'].get('TIMEFRAME', 3))
    sec_mult = int(config['SETTINGS'].get('SEC_CANDLE_MULTIPLIER', 40))
    if timeframe == 0:
        short_w = 20 * sec_mult
        med_w = 60 * sec_mult
        long_w = 120 * sec_mult
        macd_sig = 9 * sec_mult
    else:
        short_w = 20
        med_w = 60
        long_w = 120
        macd_sig = 9
    lookback_size = max(long_w * 3, med_w * 2, macd_sig * 2, short_w, med_w, long_w)
    # Precompute minimal indicators once for simulation and caching
    df_ind = pd.DataFrame(index=historical_data.index)
    df_ind['close'] = historical_data['close'].astype(np.float32)
    df_ind['high'] = historical_data['high'].astype(np.float32)
    df_ind['low'] = historical_data['low'].astype(np.float32)
    _hl = (df_ind['high'] - df_ind['low']).astype(np.float32)
    _pc = df_ind['close'].shift(1)
    _hc = (df_ind['high'] - _pc).abs().astype(np.float32)
    _lc = (df_ind['low'] - _pc).abs().astype(np.float32)
    _tr = np.maximum(_hl, np.maximum(_hc, _lc)).astype(np.float32)
    df_ind.loc[:, 'atr_long'] = _tr.rolling(window=long_w).mean().astype(np.float32)
    _bb_mid = df_ind['close'].rolling(window=long_w).mean().astype(np.float32)
    _bb_std = df_ind['close'].rolling(window=long_w).std().astype(np.float32)
    df_ind.loc[:, 'bb_upper_long'] = (_bb_mid + 2 * _bb_std).astype(np.float32)
    df_ind.loc[:, 'bb_lower_long'] = (_bb_mid - 2 * _bb_std).astype(np.float32)
    print(f"Indicators added")
    # Initialize simulator in lite mode on macOS/local runs
    # lite_mode = (platform.system() == 'Darwin')
    # lite_mode = False
    # Build Candle list only when not in lite mode (heavy memory)
    sim_candles = None
    if not lite_mode:
        sim_candles = []
        for ts, row in historical_data.iterrows():
            sim_candles.append(Candle([
                ts,
                float(row['open']),
                float(row['high']),
                float(row['low']),
                float(row['close']),
                float(row.get('volume', 0.0)),
                float(row.get('volume_coin', 0.0)),
                float(row.get('volume_usd', 0.0)),
            ]))
    print(f"Candles added")
    simulator = MarketMakingSimulator(
        start_balance=start_balance,
        exchange_fee_maker=float(config['SETTINGS']['FEE_MAKER']) * (1 - float(config['SETTINGS']['FEE_DISCOUNT'])),# * 0.7,
        exchange_fee_taker=float(config['SETTINGS']['FEE_TAKER']) * (1 - float(config['SETTINGS']['FEE_DISCOUNT'])),# * 0.7,
        candles=sim_candles,
        lite_mode=lite_mode,
        lookback_override=lookback_size,
        start_position=start_position,
        start_pos_price=start_pos_price,
        last_executed_order=last_executed_order
    )
    print(f"Simulator initialized")
    if config['SETTINGS']['ENV'] != 'TEST_MM_BOT_LOCAL':
        telegram.send_message(f"Simulator initialized", TG_Groups.MainGroup)
    
    # For lite mode, we won't instantiate heavy prediction_module; use cached predictions
    prediction_module = simulator.prediction_module
    # print(f"{os.cpu_count()=}")
    # Prefer 'fork' on Linux to share memory with workers and reduce per-process RAM

    # Cap BLAS/NumPy thread usage inside each process to avoid oversubscription
    for _var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ.setdefault(_var, "1")
    # Expose prediction module to forked children so they reuse parent's memory pages

    # Build cache filename for precomputed predictions based on data source and settings
    timeframe = int(config['SETTINGS'].get('TIMEFRAME', 3))
    sec_mult = int(config['SETTINGS'].get('SEC_CANDLE_MULTIPLIER', 40))
    tf_label = '1s' if timeframe == 0 else f"{timeframe}m" if timeframe < 60 else f"{timeframe//60}H"
    # Cache name independent of source file, keyed by timeframe only
    cache_name = f"pred_cache_{config['SETTINGS']['COIN']}_{tf_label}"
    if timeframe == 0:
        cache_name += f"_secx{sec_mult}"
    cache_db_path = f"{cache_name}.db"
    print(f"cache_db_path='{cache_db_path}'")
    # Ensure cache up to date using common manager
    # try:
    #     pcm = PredictionCacheManager(simulator.prediction_module, simulator.client, config['SETTINGS'], cache_db_path)
    #     pcm.ensure_up_to_date(historical_data)
    # except Exception as e:
    #     print(f"Failed to update prediction cache: {e}")
    # Precompute predictions in parallel threads to utilize multiple CPU cores
    # sim_procs = max(1, (os.cpu_count() or 2) - 2)
    lookback = lookback_size if prediction_module is None else prediction_module.lookback_size
    indices = list(range(lookback, total_rows))
    # Initialize SQLite prediction cache
    cache_db = PredictionCacheDB(cache_db_path)
    cache_loaded = False
    # Validate existing cache metadata if present
    meta = {
        'tf_label': tf_label,
        'sec_mult': sec_mult if timeframe == 0 else None
    }
    existing_meta = cache_db.read_meta()
    valid = (
        str(existing_meta.get('tf_label')) == str(meta['tf_label']) and
        (str(existing_meta.get('sec_mult')) == str(meta['sec_mult']))
    ) if existing_meta else False
    print(f"{valid=}")
    print(f"{existing_meta=}")
    print(f"{meta=}")
    if valid:
        existing_count = cache_db.count_predictions()
        print(f"Existing cache contains {existing_count} predictions in {cache_db_path}")
    else:
        # Overwrite meta if mismatch
        cache_db.write_meta(meta)
    if not cache_loaded and indices:
        # Use daily chunked precomputation (simulating 12:00 daily reboot)
        print(f"Using daily chunked precomputation method (simulating daily reboot at 12:00)")
        try:
            precompute_daily_chunked_predictions(
                historical_data=historical_data,
                cache_db_path=cache_db_path,
                lookback_size=lookback,
                meta=meta)
            cache_loaded = True
            print(f"Daily chunked precomputation completed")
        except Exception as e:
            print(f"Daily chunked precomputation failed: {e}")
            print(f"Falling back to standard prediction computation...")
            # Fallback to standard method
            try:
                have = cache_db.existing_keys()
            except Exception:
                have = set()
            # Build map index->timestamp ms for keying
            idx_to_ts = {}
            for i in indices:
                ts = historical_data.index[i]
                ts_ms = int(pd.Timestamp(ts).value // 1_000_000)
                idx_to_ts[i] = ts_ms
            to_compute = [i for i in indices if idx_to_ts[i] not in have]
            if not to_compute:
                cache_loaded = True
                print(f"All {len(indices)} predictions already cached in {cache_db_path}")
            else:
                compute_predictions(historical_data, to_compute, prediction_module, indices,
                        idx_to_ts, cache_db, cache_db_path, meta, sim_candles)
    # Precompute and cache essential indicators (ATR long, BB long) by timestamp
    try:
        # Build idx->ts map for all indices we will simulate
        idx_to_ts_ind = {}
        for i in indices:
            ts = historical_data.index[i]
            ts_ms = int(pd.Timestamp(ts).value // 1_000_000)
            idx_to_ts_ind[i] = ts_ms
        have_ind = set()
        try:
            have_ind = cache_db.existing_indicator_keys()
        except Exception:
            have_ind = set()
        to_insert_ind = [i for i in indices if idx_to_ts_ind[i] not in have_ind]
        if to_insert_ind:
            rows_ind = []
            # Compute minimal indicators directly on the historical df to save memory
            df_ind = pd.DataFrame(index=historical_data.index)
            df_ind['close'] = historical_data['close'].astype(np.float32)
            df_ind['high'] = historical_data['high'].astype(np.float32)
            df_ind['low'] = historical_data['low'].astype(np.float32)
            # ATR long
            high_low = (df_ind['high'] - df_ind['low']).astype(np.float32)
            prev_close = df_ind['close'].shift(1)
            high_close = (df_ind['high'] - prev_close).abs().astype(np.float32)
            low_close = (df_ind['low'] - prev_close).abs().astype(np.float32)
            true_range = np.maximum(high_low, np.maximum(high_close, low_close)).astype(np.float32)
            df_ind['atr_long'] = true_range.rolling(window=long_w).mean().astype(np.float32)
            # BB long
            bb_mid = df_ind['close'].rolling(window=long_w).mean().astype(np.float32)
            bb_std = df_ind['close'].rolling(window=long_w).std().astype(np.float32)
            df_ind['bb_upper_long'] = (bb_mid + 2 * bb_std).astype(np.float32)
            df_ind['bb_lower_long'] = (bb_mid - 2 * bb_std).astype(np.float32)
            # Prepare wide-table columns for all numeric indicators
            try:
                numeric_cols = []
                for col, dtype in df_ind.dtypes.items():
                    try:
                        if pd.api.types.is_numeric_dtype(dtype):
                            numeric_cols.append(col)
                    except Exception:
                        # Fallback simple check
                        if str(dtype) in ("float32", "float64", "int32", "int64"):
                            numeric_cols.append(col)
                # Ensure deterministic order
                numeric_cols = [c for c in numeric_cols if c not in ("ts", "i")]
                cache_db.ensure_indicators_all_table(numeric_cols)
            except Exception:
                numeric_cols = []
            rows_all = []
            for i in to_insert_ind:
                ts_ms = idx_to_ts_ind[i]
                row = df_ind.iloc[i]
                atr_l = row.get('atr_long', None) if hasattr(row, 'get') else (row['atr_long'] if 'atr_long' in df_ind.columns else None)
                bb_u_l = row.get('bb_upper_long', None) if hasattr(row, 'get') else (row['bb_upper_long'] if 'bb_upper_long' in df_ind.columns else None)
                bb_l_l = row.get('bb_lower_long', None) if hasattr(row, 'get') else (row['bb_lower_long'] if 'bb_lower_long' in df_ind.columns else None)
                # Build JSON payload with all indicator columns
                payload_dict = {}
                try:
                    for col in df_ind.columns:
                        try:
                            val = row[col]
                        except Exception:
                            continue
                        # Normalize NaNs and numpy types to JSON-friendly
                        if pd.isna(val):
                            payload_dict[col] = None
                        elif isinstance(val, (np.floating, float)):
                            payload_dict[col] = float(val)
                        elif isinstance(val, (np.integer, int)):
                            payload_dict[col] = int(val)
                        else:
                            # Leave as-is for simple types; skip complex types
                            try:
                                float_val = float(val)
                                if np.isfinite(float_val):
                                    payload_dict[col] = float_val
                                else:
                                    payload_dict[col] = None
                            except Exception:
                                # Non-numeric types are not stored
                                pass
                except Exception:
                    payload_dict = {}
                payload_json = None
                try:
                    payload_json = json.dumps(payload_dict)
                except Exception:
                    payload_json = None
                rows_ind.append((ts_ms, i, float(atr_l) if atr_l is not None else None, bb_u_l, bb_l_l, payload_json))
                # Build wide row for indicators_all
                if numeric_cols:
                    values = []
                    for col in numeric_cols:
                        try:
                            val = row[col]
                        except Exception:
                            values.append(None)
                            continue
                        try:
                            if pd.isna(val):
                                values.append(None)
                            elif isinstance(val, (np.floating, float)):
                                values.append(float(val))
                            elif isinstance(val, (np.integer, int)):
                                values.append(int(val))
                            else:
                                values.append(float(val))
                        except Exception:
                            values.append(None)
                    rows_all.append((ts_ms, i, *values))
            with sqlite3.connect(cache_db_path) as _conn_ind:
                cache_db.insert_indicators(rows_ind, _conn_ind)
                if numeric_cols and rows_all:
                    cache_db.insert_indicators_all(rows_all, numeric_cols, _conn_ind)
            print(f"Saved/updated {len(rows_ind)} indicators to {cache_db_path}")
    except Exception as e:
        print(f"Failed to precompute indicator cache: {e}")
    # Run simulation
    tot_len = total_rows
    percents = []
    with sqlite3.connect(cache_db_path) as conn:
        for i in range(total_rows):
            percent = (i / tot_len * 100) // 1 if i > 0 else 0
            if percent not in percents:
                percents.append(percent)
                print(f"Progress: {percent}%")
                print(f"Stop Losses: {simulator.stop_losses['i']} Volume: ${simulator.stop_losses['volume']:,.2f} PnL: ${simulator.stop_losses['pnl']:,.2f}")
                print(f"Take Profits: {simulator.take_profits['i']} Volume: ${simulator.take_profits['volume']:,.2f} PnL: ${simulator.take_profits['pnl']:,.2f}")
                print(f"PnL Limits: {simulator.pnl_limits['i']} Volume: ${simulator.pnl_limits['volume']:,.2f} PnL: ${simulator.pnl_limits['pnl']:,.2f}")
                print(f"Trend Strength Exits: {simulator.trend_strength_exits['i']} Volume: ${simulator.trend_strength_exits['volume']:,.2f} PnL: ${simulator.trend_strength_exits['pnl']:,.2f}")
                print(f"Reversals: {simulator.reversals['i']} Volume: ${simulator.reversals['volume']:,.2f} PnL: ${simulator.reversals['pnl']:,.2f}")
                print(f"Limit Orders: {simulator.limit_orders['i']} Volume: ${simulator.limit_orders['volume']:,.2f} PnL: ${simulator.limit_orders['pnl']:,.2f}")
                print(f"Fees: ${simulator.fees:,.2f}")
            if i < lookback:
                continue  # Skip initial candles for indicator calculation
            # Get regime prediction (from SQLite cache by timestamp; compute on-demand if missing)
            ts = historical_data.index[i]
            ts_ms = int(pd.Timestamp(ts).value // 1_000_000)
            # Load indicators for this candle from DB if available, else fallback to DataFrame
            ind = None
            try:
                ind = cache_db.get_indicators_by_ts(ts_ms, conn)
            except Exception:
                ind = None
            if ind is not None and ind.get('bb_upper_long') is not None and ind.get('bb_lower_long') is not None:
                # Provide DB-backed indicators to order web counter
                def _flt(x):
                    try:
                        return float(x)
                    except Exception:
                        return 0.0
                simulator.order_web_counter.current_atr = _flt(ind.get('atr_long'))
                simulator.order_web_counter.bb_upper = _flt(ind.get('bb_upper_long'))
                simulator.order_web_counter.bb_lower = _flt(ind.get('bb_lower_long'))
                simulator.order_web_counter.bb_middle = (simulator.order_web_counter.bb_upper + simulator.order_web_counter.bb_lower) / 2
                # Flag to avoid recomputation from DataFrame
                setattr(simulator.order_web_counter, 'prefer_db_indicators', True)
            else:
                setattr(simulator.order_web_counter, 'prefer_db_indicators', False)
            prediction = cache_db.get_prediction_by_ts(ts_ms, conn)
            if prediction is None:
                # No fallback computation in lite mode; skip this candle
                continue
            # Track breakout statistics (compare current prediction with next candle)
            # if i < len(candles) - 1:  # Make sure we have a next candle
            #     next_candle = candles[i + 1]
            #     simulator.track_breakout_statistics(candle, next_candle, prediction)
            
            # Simulate trading for this candle
            # Build a lightweight Candle for current row only
            row = historical_data.iloc[i]
            candle = Candle([
                historical_data.index[i],
                float(row['open']),
                float(row['high']),
                float(row['low']),
                float(row['close']),
                float(row.get('volume', 0.0)),
                float(row.get('volume_coin', 0.0)),
                float(row.get('volume_usd', 0.0)),
            ])
            # Pass minimal indicator df (df_ind) for update_market_indicators
            # prediction.trend_strength -= 0.01
            simulator.simulate_candle(candle, prediction, df_ind, i)

    # Plot performance visualization
    # Finalize with last close from historical data
    pnl = simulator.position.get_pnl(float(historical_data['close'].iloc[-1]))
    simulator.balance = simulator.balance + pnl
    filepath = f"trading_performance_{int(time.time() * 1000)}.png"
    simulator.plot_performance(filepath)
    
    # Display breakout statistics
    # simulator.print_breakout_statistics()
    
    return simulator.get_results()

if __name__ == "__main__":
    # Load historical data
    # source_name = 'historical_1s_ETH_90d_part1_30d.csv'
    source_name = 'historical_1s_BTC_160d.csv'
    df = pd.read_csv(source_name, index_col=0, parse_dates=True)
    df = optimize_df_dtypes(df)
    print(f"{len(df)=}")

    print(f"==CONFIG==")
    for key, value in config['SETTINGS'].items():
        print(f"    {key}: {value}")
    # Run simulation
    last_executed_order = Order(order_side=OrderType.BID, 
                                order_subtype="limit", 
                                price=96021.6, 
                                size=0.0016)
    # last_executed_order = None
    results = simulate_market_making(df, 
                                    source_name=source_name, 
                                    start_balance=100000, 
                                    lite_mode=False,
                                    start_position=0, #-0.0697,
                                    start_pos_price=0, #99833.25,
                                    last_executed_order=None) #last_executed_order)
    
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
    print(f"Stop Losses: {results.stop_losses['i']} Volume: ${results.stop_losses['volume']:,.2f} PnL: ${results.stop_losses['pnl']:,.2f}")
    print(f"Take Profits: {results.take_profits['i']} Volume: ${results.take_profits['volume']:,.2f} PnL: ${results.take_profits['pnl']:,.2f}")
    print(f"PnL Limits: {results.pnl_limits['i']} Volume: ${results.pnl_limits['volume']:,.2f} PnL: ${results.pnl_limits['pnl']:,.2f}")
    print(f"Trend Strength Exits: {results.trend_strength_exits['i']} Volume: ${results.trend_strength_exits['volume']:,.2f} PnL: ${results.trend_strength_exits['pnl']:,.2f}")