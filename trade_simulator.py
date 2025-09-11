#!/usr/bin/env python3
"""
Enhanced Market Making Bot Simulator with Dynamic Parameters
"""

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
import matplotlib.dates as mdates
from matplotlib.gridspec import GridSpec
import sys
from market_extremes_calculator import MarketExtremesCalculator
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
                 max_leverage: float = 3.0,
                 exchange_fee_maker: float = 0.0002,
                 exchange_fee_taker: float = 0.0005,
                 min_web_depth: int = 8,
                 max_web_depth: int = 24,
                 algo_mode: bool = True,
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
        settings = config['SETTINGS']
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.start_balance = start_balance
        self.algo_mode = algo_mode
        self.balance = start_balance
        self.max_leverage = max_leverage
        self.exchange_fee_maker = exchange_fee_maker
        self.exchange_fee_taker = exchange_fee_taker
        self.min_web_depth = min_web_depth
        self.max_web_depth = max_web_depth
        self.last_executed_order = None

        # Trading state
        self.bid_orders: List[Order] = []
        self.ask_orders: List[Order] = []
        self.position = AccumulatingPosition()  # Single accumulating position
        self.equity_curve: List[float] = [start_balance]
        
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
        self.volume = 0
        self.stop_losses = {'i': 0, 'volume': 0, 'pnl': 0}
        self.take_profits = {'i': 0, 'volume': 0, 'pnl': 0}
        self.pnl_limits = {'i': 0, 'volume': 0, 'pnl': 0}
        self.trend_strength_exits = {'i': 0, 'volume': 0, 'pnl': 0}
        
        # Prediction module
        self.client = OKXClient(config['OKX'], settings, candles=candles)
        self.extremes_calc = MarketExtremesCalculator(self.client)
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
            last_id=0  # Start with order ID 0 for simulation
        )
        self.print(f"Order web counter initialized")
        # Regime tracking for sustainable parameter calculation
        self.trade_params: Optional[Dict[str, float]] = None
        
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

    def should_order_execute(self, order: Order, current_price: float) -> tuple[bool, float]:
        """Check if order should execute and return execution price"""
        if order.is_algo_order and order.order_subtype == "trigger":
            if order.order_type == OrderType.BID:
                # Trigger buy: execute when price hits trigger_price from below (breakout above resistance)
                if order.trigger_price and current_price >= order.trigger_price:
                    return True, order.price
            elif order.order_type == OrderType.ASK:
                # Trigger sell: execute when price hits trigger_price from above (breakdown below support)
                if order.trigger_price and current_price <= order.trigger_price:
                    return True, order.price
        else:
            # Regular limit orders
            if order.order_type == OrderType.BID and order.price >= current_price:
                return True, order.price
            elif order.order_type == OrderType.ASK and order.price <= current_price:
                return True, order.price
        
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
    
    def check_triggers(self, current_price: float, current_time: pd.Timestamp):
        """Check and execute stop losses for open positions"""
        
        # Only check if there's an open position
        if self.position.is_flat():
            return
        if self.position.is_long():
            stop_loss_price = self.position.avg_entry_price - self.stop_loss * self.position.avg_entry_price
            take_profit_price = self.position.avg_entry_price + self.take_profit * self.position.avg_entry_price
            if current_price <= stop_loss_price:
                # self.print(f"Closing LONG position at stop loss: {current_price} <= {stop_loss_price}")
                self._close_position(self.position, stop_loss_price, current_time, "stop_loss")
            elif current_price >= take_profit_price:
                # self.print(f"Closing LONG position at take profit: {current_price} >= {take_profit_price}")
                self._close_position(self.position, take_profit_price, current_time, "take_profit")
        else:  # SHORT
            stop_loss_price = self.position.avg_entry_price + self.stop_loss * self.position.avg_entry_price
            take_profit_price = self.position.avg_entry_price - self.take_profit * self.position.avg_entry_price
            if current_price >= stop_loss_price:
                # self.print(f"Closing SHORT position at stop loss: {current_price} >= {stop_loss_price}")
                self._close_position(self.position, stop_loss_price, current_time, "stop_loss")
            elif current_price <= take_profit_price:
                # self.print(f"Closing SHORT position at take profit: {current_price} <= {take_profit_price}")
                self._close_position(self.position, take_profit_price, current_time, "take_profit")
            
    
    def execute_order(self, order: Order, execution_price: float, execution_time: pd.Timestamp, candle_index: int):
        """Execute an order at the given price"""
        
        # Prevent double execution
        if order.executed:
            return
            
        order.executed = True
        order.execution_price = execution_price
        order.execution_timestamp = execution_time
        
        # self.print(f"Executing {order.order_type.value} order {order.order_id} at {execution_price}")
        current_price = execution_price
        # Calculate fees
        trade_value = execution_price * order.size
        self.volume += trade_value
        if order.is_algo_order:
            fees = trade_value * self.exchange_fee_taker
            if order.order_type == OrderType.BID:
                execution_price *= (1 + self.exchange_fee_taker)
            else:
                execution_price *= (1 - self.exchange_fee_taker)
        else:
            fees = trade_value * self.exchange_fee_maker
            if order.order_type == OrderType.BID:
                execution_price *= (1 + self.exchange_fee_maker)
            else:
                execution_price *= (1 - self.exchange_fee_maker)

        if order.order_type == OrderType.BID:
            # Buying - deduct from balance
            
            # Add to long position
            self.position.add_long(order.size, execution_price, execution_time)
            self.balance += self.position.realized_pnl
            # Use updated unrealized PnL after position change
            pnl = self.position.get_pnl(current_price)
            balance = self.balance + pnl
            if balance < 0:
                self.print(f"Balance is negative: {balance}")
                quit()
            change = order.size
            to_print = f"pnl: {round(pnl, 2)} Bal {int(balance)} Pos {round(self.position.total_size, 5)} sz {round(change, 5)}"
            to_print += f" AvPx {int(self.position.avg_entry_price)} CurPx {int(current_price)}"
            to_print += f" Dt {datetime.datetime.fromtimestamp(execution_time.timestamp()).strftime('%Y-%m-%d %H:%M')}"
            to_print += f" i {candle_index} vol {int(self.volume)}"
            # if order.is_algo_order:
            #     to_print = 'algo ' + to_print
            # if order.order_subtype == "take_profit":
            #     to_print = 'TAKE PROFIT ' + to_print
            self.print(to_print)
            self.position.realized_pnl = 0.0
            self.update_equity_curve(balance)
            # Calculate stop loss based on average entry price (2x ATR below avg entry)
            
        else:  # ASK
            # Selling - add to balance
            # self.balance += trade_value - fees
            
            # Add to short position
            self.position.add_short(order.size, execution_price, execution_time)
            self.balance += self.position.realized_pnl
            # Use updated unrealized PnL after position change (do not add to balance yet)
            pnl = self.position.get_pnl(current_price)
            balance = self.balance + pnl
            if balance < 0:
                self.print(f"Balance is negative: {balance}")
                quit()
            change = -order.size
            to_print = f"pnl: {round(pnl, 2)} Bal {int(balance)} Pos {round(self.position.total_size, 5)} sz {round(change, 5)}"
            to_print += f" AvPx {int(self.position.avg_entry_price)} CurPx {int(current_price)}"
            to_print += f" Dt {datetime.datetime.fromtimestamp(execution_time.timestamp()).strftime('%Y-%m-%d %H:%M')}"
            to_print += f" i {candle_index} vol {int(self.volume)}"
            # if order.is_algo_order:
            #     to_print = 'algo ' + to_print
            # if order.order_subtype == "take_profit":
            #     to_print = 'TAKE PROFIT ' + to_print
            self.print(to_print)
            self.position.realized_pnl = 0.0
            self.update_equity_curve(balance)
            # Calculate stop loss based on average entry price (2x ATR above avg entry)
        
        # Remove executed order from active orders
        # self.orders = [o for o in self.orders if not o.executed]
        self.bid_orders, self.ask_orders = self.order_web_counter.expand_web_side(order.order_type, 
                                                                                  execution_price, 
                                                                                  execution_time, 
                                                                                  self.position.total_size,
                                                                                  self.bid_orders,
                                                                                  self.ask_orders,
                                                                                  order.is_algo_order)
        for o in self.bid_orders:
            if o.to_delete:
                self.bid_orders.remove(o)
        for o in self.ask_orders:
            if o.to_delete:
                self.ask_orders.remove(o)
        # self.print(f"Updated order web:")
        # for o in self.bid_orders:
        #     self.print(f"{o.order_type} px:{round(o.price, 2)} sz:{round(o.size, 5)} tg.px:{round(o.trigger_price, 2)}")
        # for o in self.ask_orders:
        #     self.print(f"{o.order_type} px:{round(o.price, 2)} sz:{round(o.size, 5)} tg.px:{round(o.trigger_price, 2)}")
        # print('\n\n')
        # Note: Web expansion will be handled at the end of the candle to prevent cascade
    
    
    def _close_position(self, position: AccumulatingPosition, exit_price: float, exit_time: pd.Timestamp, reason: str):
        """Close a position and calculate P&L"""
        position.top_pnl = 0.0
        position.close_price = 0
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
        if reason in ["stop_loss", "top pnl reached"]:
            fees = trade_value * self.exchange_fee_maker
        else:
            fees = trade_value * self.exchange_fee_taker
        pnl -= fees
        if reason == "stop_loss":
            self.stop_losses['volume'] += trade_value
            self.stop_losses['pnl'] += pnl
            self.stop_losses['i'] += 1
        elif reason == "take_profit":
            self.take_profits['volume'] += trade_value
            self.take_profits['pnl'] += pnl
            self.take_profits['i'] += 1
        elif reason == "top pnl reached":
            self.pnl_limits['volume'] += trade_value
            self.pnl_limits['pnl'] += pnl
            self.pnl_limits['i'] += 1
        elif reason == 'Trend Strength Below Threshold':
            self.trend_strength_exits['volume'] += trade_value
            self.trend_strength_exits['pnl'] += pnl
            self.trend_strength_exits['i'] += 1

        # Update balance
        self.balance += pnl
        self.print(f"Close pos {reason} sz {round(position.total_size, 5)} pnl {round(pnl, 2)} fee {round(fees, 2)} bal {int(self.balance)} px {round(exit_price, 2)} avpx {round(position.avg_entry_price, 2)} vol {int(self.volume)}")
        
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
        fig = plt.figure(figsize=(15, 15))
        gs = GridSpec(4, 2, figure=fig)
        
        # Get Bitcoin data for proper timestamp alignment
        btc_data = None
        btc_timestamps = None
        btc_prices = None
        
        if hasattr(self, 'prediction_module') and self.prediction_module and hasattr(self.prediction_module, 'candles_df'):
            btc_data = self.prediction_module.candles_df
            
            # Use actual BTC timestamps, starting from the lookback offset where simulation starts
            lookback_offset = getattr(self.prediction_module, 'lookback_size', 0)
            
            if len(btc_data) >= lookback_offset + len(self.equity_curve):
                # Get the actual timestamps and prices for the simulation period
                btc_timestamps = btc_data.index[lookback_offset:lookback_offset + len(self.equity_curve)]
                btc_prices = btc_data['close'].iloc[lookback_offset:lookback_offset + len(self.equity_curve)]
                
                print(f"Debug: BTC data shape: {btc_data.shape}, equity curve length: {len(self.equity_curve)}")
                print(f"Debug: Lookback offset: {lookback_offset}, BTC timestamps range: {btc_timestamps[0]} to {btc_timestamps[-1]}")
            else:
                print(f"Warning: Insufficient BTC data. BTC data length: {len(btc_data)}, needed: {lookback_offset + len(self.equity_curve)}")
        
        # Fallback to artificial timestamps if real ones aren't available
        if btc_timestamps is None:
            print("Using artificial timestamps as fallback")
            btc_timestamps = pd.date_range(start='2025-06-01', periods=len(self.equity_curve), freq='3min')
        
        # 1. Balance Curve
        ax1 = fig.add_subplot(gs[0, :])
        ax1.plot(btc_timestamps, self.equity_curve, 'b-', linewidth=1.5, label='Account Balance')
        ax1.axhline(y=self.start_balance, color='r', linestyle='--', alpha=0.7, label='Starting Balance')
        ax1.set_title('Account Balance Over Time', fontsize=14, fontweight='bold')
        ax1.set_ylabel('Balance ($)', fontsize=12)
        ax1.legend()
        ax1.grid(True, alpha=0.3)
        
        # Format x-axis - adjust based on data span
        if btc_timestamps is not None and len(btc_timestamps) > 0:
            # Calculate the data span
            data_span = (btc_timestamps[-1] - btc_timestamps[0]).days
            if data_span > 60:  # More than 2 months
                ax1.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d'))
                ax1.xaxis.set_major_locator(mdates.WeekdayLocator(interval=1))
            else:
                ax1.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d'))
                ax1.xaxis.set_major_locator(mdates.DayLocator(interval=2))
        else:
            ax1.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d'))
            ax1.xaxis.set_major_locator(mdates.DayLocator(interval=1))
        plt.setp(ax1.xaxis.get_majorticklabels(), rotation=45)
        
        # 2. Configuration settings from config.ini (sanitized)
        ax2 = fig.add_subplot(gs[1, :])
        ax2.axis('off')
        # Build settings text from all sections
        try:
            def _mask_value(key: str, value: str) -> str:
                k = (key or '').lower()
                v = str(value)
                if any(s in k for s in ['secret', 'passphrase', 'password', 'token', 'api_key', 'apikey', 'key']):
                    # keep last 4 chars
                    tail = v[-4:] if len(v) > 4 else ''
                    return ('*' * max(6, len(v) - 4)) + tail
                return v

            cfg_lines = []
            for section in config.sections():
                cfg_lines.append(f"[{section}]")
                for key, value in config[section].items():
                    safe_val = _mask_value(key, value)
                    cfg_lines.append(f"{key} = {safe_val}")
                cfg_lines.append("")
            settings_text = "\n".join(cfg_lines) if cfg_lines else "(no settings found)"
        except Exception:
            settings_text = "(failed to load config settings)"
        ax2.set_title('Config settings (config.ini)', fontsize=14, fontweight='bold')
        # Draw as a left-aligned monospaced block inside its own panel
        ax2.set_xlim(0, 1)
        ax2.set_ylim(0, 1)
        ax2.text(0.02, 0.98, settings_text, ha='left', va='top', transform=ax2.transAxes,
                 fontfamily='monospace', fontsize=9,
                 bbox=dict(boxstyle='round,pad=0.4', facecolor='white', alpha=0.8))
        
        # 3. Drawdown
        ax3 = fig.add_subplot(gs[2, 0])
        drawdown_series = []
        peak = self.start_balance
        for balance in self.equity_curve:
            if balance > peak:
                peak = balance
            drawdown = (peak - balance) / peak * 100
            drawdown_series.append(drawdown)
        
        ax3.fill_between(btc_timestamps, drawdown_series, 0, alpha=0.3, color='red')
        ax3.plot(btc_timestamps, drawdown_series, 'r-', linewidth=1)
        ax3.set_title('Drawdown (%)', fontsize=14, fontweight='bold')
        ax3.set_ylabel('Drawdown (%)', fontsize=12)
        ax3.grid(True, alpha=0.3)
        # Same date formatting as other charts
        if btc_timestamps is not None and len(btc_timestamps) > 0:
            data_span = (btc_timestamps[-1] - btc_timestamps[0]).days
            if data_span > 60:
                ax3.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d'))
                ax3.xaxis.set_major_locator(mdates.WeekdayLocator(interval=1))
            else:
                ax3.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d'))
                ax3.xaxis.set_major_locator(mdates.DayLocator(interval=2))
        else:
            ax3.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d'))
            ax3.xaxis.set_major_locator(mdates.DayLocator(interval=1))
        plt.setp(ax3.xaxis.get_majorticklabels(), rotation=45)
        
        # 4. Returns Distribution (excluding zeros)
        ax4 = fig.add_subplot(gs[2, 1])
        returns = np.diff(self.equity_curve)
        # Filter out zero returns with a small threshold to avoid floating point issues
        threshold = 0.01  # Consider changes less than $0.01 as zero
        non_zero_returns = returns[np.abs(returns) > threshold]
        
        if len(non_zero_returns) > 0:
            # Use fewer bins to better show the distribution
            bins = min(30, len(non_zero_returns) // 10) if len(non_zero_returns) > 50 else 10
            ax4.hist(non_zero_returns, bins=bins, alpha=0.7, color='blue', edgecolor='black')
            ax4.axvline(x=0, color='red', linestyle='--', alpha=0.7)
            ax4.set_title(f'Returns Distribution (>{threshold:.2f}$)', fontsize=14, fontweight='bold')
            ax4.set_xlabel('Return ($)', fontsize=12)
            ax4.set_ylabel('Frequency', fontsize=12)
            ax4.grid(True, alpha=0.3)
            
            # Add some statistics on the plot
            mean_return = np.mean(non_zero_returns)
            std_return = np.std(non_zero_returns)
            ax4.text(0.02, 0.98, f'Mean: ${mean_return:.2f}\nStd: ${std_return:.2f}\nCount: {len(non_zero_returns)}', 
                    transform=ax4.transAxes, verticalalignment='top', fontsize=10,
                    bbox=dict(boxstyle="round,pad=0.3", facecolor="white", alpha=0.8))
        else:
            ax4.text(0.5, 0.5, 'No significant returns to display', ha='center', va='center', transform=ax4.transAxes)
            ax4.set_title('Returns Distribution (Non-Zero)', fontsize=14, fontweight='bold')
        
        # 5. Performance Metrics
        ax5 = fig.add_subplot(gs[3, :])
        ax5.axis('off')
        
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
        """
        
        ax5.text(0.05, 0.95, summary_text, transform=ax5.transAxes, fontsize=12,
                verticalalignment='top', fontfamily='monospace',
                bbox=dict(boxstyle="round,pad=0.5", facecolor="lightgray", alpha=0.8))
        
        plt.tight_layout()
        plt.savefig(save_path, dpi=300, bbox_inches='tight')
        plt.show()
        
        print(f"Performance chart saved to: {save_path}")
        print(summary_text)

    def check_asks(self, price, timestamp, candle_index):
        if self.algo_mode:
            self.check_triggers(price, timestamp)
        for ask_order in list(self.ask_orders):
            should_execute, execution_price = self.should_order_execute(ask_order, price)
            if should_execute:
                self.execute_order(ask_order, execution_price, timestamp, candle_index)
                ask_order.executed = True
            self.last_executed_order = ask_order
            self.ask_orders.remove(ask_order)
        self.check_top_pnl(price, timestamp)
    
    def check_bids(self, price, timestamp, candle_index):
        if self.algo_mode:
            self.check_triggers(price, timestamp)
        for bid_order in list(self.bid_orders):
            should_execute, execution_price = self.should_order_execute(bid_order, price)
            if should_execute:
                self.execute_order(bid_order, execution_price, timestamp, candle_index)
                bid_order.executed = True
            self.last_executed_order = bid_order
            self.bid_orders.remove(bid_order)
        self.check_top_pnl(price, timestamp)
    
    def check_top_pnl(self, price: float, timestamp: pd.Timestamp):
        pnl = self.position.get_pnl(price)
        limit_pnl = abs(self.position.total_size) * price * self.exchange_fee_taker * self.pnl_step
        if pnl > limit_pnl:
            if pnl > self.position.top_pnl:
                self.position.top_pnl = pnl
                self.position.top_pnl_price = price
                if self.position.is_long():
                    self.position.close_price = self.position.avg_entry_price + (price - self.position.avg_entry_price) * self.pnl_cream
                elif self.position.is_short():
                    self.position.close_price = self.position.avg_entry_price - (self.position.avg_entry_price - price) * self.pnl_cream
            if self.position.top_pnl > 0 and pnl <= self.position.top_pnl * self.pnl_cream:
                close_price = self.position.close_price if self.position.close_price > 0 else price
                # self.print(f"{close_price=} {price=}")
                self._close_position(self.position, close_price, timestamp, "top pnl reached")
                self.position.top_pnl = 0.0
                self.position.close_price = 0
                # self.position.close_price = price
        else:
            self.position.close_price = 0

    def unpack_prediction(self, prediction):
        message = f"\nPrediction: {prediction.timestamp}\n"
        message += f"Regime: {prediction.regime}\n"
        message += f"Volatility score: {prediction.volatility_score}\n"
        message += f"Trend strength: {prediction.trend_strength}\n"
        message += f"Confidence: {prediction.confidence}\n"
        message += f"Recommended action: {prediction.recommended_action}\n"
        message += f"Resistance: {prediction.price_targets['resistance']}\n"
        message += f"Support: {prediction.price_targets['support']}\n"
        message += f"BB upper: {prediction.price_targets['bb_upper']}\n"
        message += f"BB lower: {prediction.price_targets['bb_lower']}\n"
        message += f"ATR upper: {prediction.price_targets['atr_upper']}\n"
        message += f"ATR lower: {prediction.price_targets['atr_lower']}\n\n"
        return message

    def simulate_candle(self, candle: Candle, prediction: PredictionResult, df: pd.DataFrame, candle_index: int):
        """Simulate trading for a single candle"""
        
        if not self.prediction_module:
            self.print(f"No prediction module, WTF?")
            return
        # if self.position.total_size > 0:
        #     if prediction.trend_strength < self.order_web_counter.trend_treshold:
        #         self._close_position(self.position, candle.open, candle.timestamp, "Trend Strength Below Threshold")
        # elif self.position.total_size < 0:
        #     if prediction.trend_strength > -self.order_web_counter.trend_treshold:
        #         self._close_position(self.position, candle.open, candle.timestamp, "Trend Strength Below Threshold")
        # if prediction.trend_strength < self.order_web_counter.trend_treshold:
        #         self._close_position(self.position, candle.open, candle.timestamp, "Trend Strength Below Threshold")
        # elif prediction.trend_strength < -self.order_web_counter.trend_treshold:
        #     if self.position.total_size < 0:
        #         self._close_position(self.position, candle.open, candle.timestamp, "Trend Strength Below Threshold")
        # Update market indicators
        self.order_web_counter.update_market_indicators(df, candle_index)
        
        # Indicator-driven recalculation each candle (no regime) or on regime change
        # Indicator-only mode: recalc spreads/sizes and rebuild web EVERY candle
        # Skip order placement during BREAKOUT only in regime-mode

        # Get current market conditions
        # Create order web only if we don't have any orders
        # Execute orders that are triggered by the candle
        # IF OPEN IS HIGHER THAN CLOSE:
        if candle.open > candle.close:
        # FIRST MOVE FROM OPEN TO HIGH (ASKS)
            # self.check_asks(candle.high, candle.timestamp)
            self.check_bids(candle.high, candle.timestamp, candle_index)
        # SECOND MOVE FROM HIGH TO LOW (BIDS)
            # self.check_bids(candle.low, candle.timestamp)
            self.check_asks(candle.low, candle.timestamp, candle_index)
            # LAST MOVE FROM LOW TO CLOSE (ASKS)
            # self.check_asks(candle.close, candle.timestamp)
            self.check_bids(candle.close, candle.timestamp, candle_index)
        elif candle.open < candle.close:
            # FIRST MOVE FROM OPEN TO LOW (BIDS)
            # self.check_bids(candle.low, candle.timestamp)
            self.check_asks(candle.low, candle.timestamp, candle_index)
            # SECOND MOVE FROM LOW TO HIGH (ASKS)
            # self.check_asks(candle.high, candle.timestamp)
            self.check_bids(candle.high, candle.timestamp, candle_index)
            # LAST MOVE FROM HIGH TO CLOSE (BIDS)
            # self.check_bids(candle.close, candle.timestamp)
            self.check_asks(candle.close, candle.timestamp, candle_index)
        
        current_price = candle.close
        bid_orders, ask_orders = self.order_web_counter.create_order_web(
                                                            current_price,
                                                            candle.timestamp, 
                                                            self.last_executed_order,
                                                            self.position.total_size,
                                                            self.balance,
                                                            prediction,
                                                            self.risk_widen,
                                                            None)  # No orderbook data in simulation
        if bid_orders or ask_orders:
            self.bid_orders = bid_orders
            self.ask_orders = ask_orders
        # self.print(f"New order web:")
        # self.print(f"{self.unpack_prediction(prediction)}")
        # for o in self.bid_orders:
        #     self.print(f"{o.order_type} px:{round(o.price, 2)} sz:{round(o.size, 5)} tg.px:{round(o.trigger_price, 2)}")
        # for o in self.ask_orders:
        #     self.print(f"{o.order_type} px:{round(o.price, 2)} sz:{round(o.size, 5)} tg.px:{round(o.trigger_price, 2)}")
        # print('\n\n')
        if not self.ask_orders and not self.bid_orders:
            # self.print(f"No orders, WTF? {self.ask_orders=} {self.bid_orders=}")
            return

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

def simulate_market_making(historical_data: pd.DataFrame, 
                          start_balance: float = 1000.0,
                          max_leverage: float = 3.0,
                          source_name: str = "") -> TradingResult:
    """Run the complete market making simulation"""
    # ensure minimal memory usage for simulation dataframe
    historical_data = optimize_df_dtypes(historical_data)
    candles = []
    for _, row in historical_data.iterrows():
        candle = Candle([
            row.name,
            float(row['open']),
            float(row['high']),
            float(row['low']),
            float(row['close']),
            float(row['volume']),
            float(row['volume_coin']),
            float(row['volume_usd'])
        ])
        candles.append(candle)
    print(f"{len(candles)=}")
    # Initialize simulator
    simulator = MarketMakingSimulator(
        start_balance=start_balance,
        max_leverage=max_leverage,
        candles=candles
    )
    telegram.send_message(f"Simulator initialized", TG_Groups.MainGroup)
    
    # Convert DataFrame to candles and initialize prediction module
    
    
    # Initialize prediction module with extremes calculator for testing

    
    # Prepare prediction module reference from simulator
    prediction_module = simulator.prediction_module
    print(f"{os.cpu_count()=}")
    # Prefer 'fork' on Linux to share memory with workers and reduce per-process RAM
    is_linux = platform.system() == 'Linux'
    if is_linux:
        try:
            mp.set_start_method('fork', force=True)
        except RuntimeError:
            pass
    # Cap BLAS/NumPy thread usage inside each process to avoid oversubscription
    for _var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ.setdefault(_var, "1")
    # Expose prediction module to forked children so they reuse parent's memory pages
    if is_linux:
        global _PM
        _PM = prediction_module
    # Build cache filename for precomputed predictions based on data source and settings
    timeframe = int(config['SETTINGS'].get('TIMEFRAME', 3))
    sec_mult = int(config['SETTINGS'].get('SEC_CANDLE_MULTIPLIER', 40))
    base_name = Path(source_name).stem if source_name else f"candles_{len(historical_data)}"
    tf_label = '1s' if timeframe == 0 else f"{timeframe}m" if timeframe < 60 else f"{timeframe//60}H"
    cache_name = f"pred_cache_{base_name}_{tf_label}"
    if timeframe == 0:
        cache_name += f"_secx{sec_mult}"
    cache_path = f"{cache_name}.json"
    print(f"{cache_path=}")
    # Precompute predictions in parallel threads to utilize multiple CPU cores
    sim_procs = max(1, (os.cpu_count() or 2) - 3)
    
    print(f"{sim_procs=}")
    lookback = prediction_module.lookback_size
    indices = list(range(lookback, len(candles)))
    precomputed_predictions: list[Optional[PredictionResult]] = [None] * len(candles)
    # Try loading from cache first
    cache_loaded = False
    if os.path.exists(cache_path):
        try:
            with open(cache_path, 'r') as f:
                cache = json.load(f)
            meta = cache.get('meta', {})
            if meta.get('num_candles') == len(candles) and meta.get('lookback') == lookback and meta.get('tf_label') == tf_label and meta.get('sec_mult') == (sec_mult if timeframe == 0 else None):
                items = cache.get('predictions', [])
                for item in items:
                    i = int(item['i'])
                    # Rebuild PredictionResult
                    regime_str = item.get('regime')
                    regime = MarketRegime(regime_str) if regime_str in [e.value for e in MarketRegime] else MarketRegime[regime_str]
                    pr = PredictionResult(
                        regime=regime,
                        volatility_score=float(item['volatility_score']),
                        trend_strength=float(item['trend_strength']),
                        confidence=float(item['confidence']),
                        recommended_action=item['recommended_action'],
                        price_targets=item.get('price_targets', {}),
                        timestamp=pd.to_datetime(item['timestamp']) if item.get('timestamp') else None,
                        resistance=item.get('resistance'),
                        support=item.get('support')
                    )
                    precomputed_predictions[i] = pr
                num_predictions = len(candles) - lookback * 3
                if num_predictions > len(indices) - lookback:
                    cache_loaded = True
                    print(f"Loaded {num_predictions} predictions from {cache_path}")
                else:
                    print(f"Loaded {num_predictions} predictions from {cache_path}, but expected {len(indices) - lookback}")
                    print(f"Run caching again...")
        except Exception as e:
            print(f"Failed to load prediction cache {cache_path}: {e}")
    if not cache_loaded and indices:
        # Multiprocessing: use fork on Linux (shared memory), spawn+initializer elsewhere
        # choose chunk size to limit task overhead while keeping load balanced
        chunk = max(10000, len(indices) // max(1, sim_procs))
        ranges = [(s, min(s + chunk, len(candles))) for s in range(lookback, len(candles), chunk)]
        if is_linux:
            ctx = mp.get_context('fork')
            with ProcessPoolExecutor(max_workers=sim_procs, mp_context=ctx) as pool:
                futures = [(s, e, pool.submit(compute_prediction_chunk, s, e)) for (s, e) in ranges]
                for s, e, fut in futures:
                    try:
                        res_list = fut.result()
                        for offset, pr in enumerate(res_list):
                            precomputed_predictions[s + offset] = pr
                    except Exception as e:
                        print(f"Process chunk {s}-{e} failed: {e}")
        else:
            ctx = mp.get_context('spawn')
            with ProcessPoolExecutor(max_workers=sim_procs, mp_context=ctx, initializer=_init_prediction_worker, initargs=(candles, sys.argv[1])) as pool:
                futures = [(s, e, pool.submit(compute_prediction_chunk, s, e)) for (s, e) in ranges]
                for s, e, fut in futures:
                    try:
                        res_list = fut.result()
                        for offset, pr in enumerate(res_list):
                            precomputed_predictions[s + offset] = pr
                    except Exception as e:
                        print(f"Process chunk {s}-{e} failed: {e}")
        # Save cache to disk
        try:
            serializable = []
            for i in indices:
                pred = precomputed_predictions[i]
                if pred is None:
                    continue
                serializable.append({
                    'i': i,
                    'regime': pred.regime.value,
                    'volatility_score': float(pred.volatility_score),
                    'trend_strength': float(pred.trend_strength),
                    'confidence': float(pred.confidence),
                    'recommended_action': pred.recommended_action,
                    'price_targets': pred.price_targets,
                    'timestamp': pred.timestamp.isoformat() if pred.timestamp is not None else None,
                    'resistance': pred.resistance,
                    'support': pred.support
                })
            meta = {
                'num_candles': len(candles),
                'lookback': lookback,
                'tf_label': tf_label,
                'sec_mult': sec_mult if timeframe == 0 else None,
                'source_name': base_name
            }
            with open(cache_path, 'w') as f:
                json.dump({'meta': meta, 'predictions': serializable}, f)
            print(f"Saved {len(serializable)} predictions to {cache_path}")
            telegram.send_message(f"Saved {len(serializable)} predictions to {cache_path}", TG_Groups.MainGroup)
        except Exception as e:
            print(f"Failed to save prediction cache {cache_path}: {e}")
    # Run simulation
    tot_len = len(candles)
    percents = []
    for i, candle in enumerate(candles):
        percent = (i / tot_len * 100) // 1 if i > 0 else 0
        if percent not in percents:
            percents.append(percent)
            print(f"Progress: {percent}%")
            print(f"Stop Losses: {simulator.stop_losses['i']} Volume: ${simulator.stop_losses['volume']:,.2f} PnL: ${simulator.stop_losses['pnl']:,.2f}")
            print(f"Take Profits: {simulator.take_profits['i']} Volume: ${simulator.take_profits['volume']:,.2f} PnL: ${simulator.take_profits['pnl']:,.2f}")
            print(f"PnL Limits: {simulator.pnl_limits['i']} Volume: ${simulator.pnl_limits['volume']:,.2f} PnL: ${simulator.pnl_limits['pnl']:,.2f}")
            print(f"Trend Strength Exits: {simulator.trend_strength_exits['i']} Volume: ${simulator.trend_strength_exits['volume']:,.2f} PnL: ${simulator.trend_strength_exits['pnl']:,.2f}")
        if i < prediction_module.lookback_size:
            continue  # Skip initial candles for indicator calculation
        # Get regime prediction
        prediction = precomputed_predictions[i]
        if prediction is None:
            # Fallback (shouldn't happen)
            prediction = prediction_module._predict_single_candle(i)
        # Track breakout statistics (compare current prediction with next candle)
        if i < len(candles) - 1:  # Make sure we have a next candle
            next_candle = candles[i + 1]
            simulator.track_breakout_statistics(candle, next_candle, prediction)
        
        # Simulate trading for this candle
        simulator.simulate_candle(candle, prediction, prediction_module.candles_df, i)

    # Plot performance visualization
    pnl = simulator.position.get_pnl(prediction_module.candles_df.iloc[-1].close)
    simulator.balance = simulator.balance + pnl
    filepath = f"trading_performance_{int(time.time() * 1000)}.png"
    simulator.plot_performance(filepath)
    
    # Display breakout statistics
    # simulator.print_breakout_statistics()
    
    return simulator.get_results()

if __name__ == "__main__":
    # Load historical data
    source_name = 'historical_1s_BTC_90d.csv'
    df = pd.read_csv(source_name, index_col=0, parse_dates=True)
    df = optimize_df_dtypes(df)
    
    # Run simulation
    results = simulate_market_making(df, source_name=source_name)
    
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