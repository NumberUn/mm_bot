#!/usr/bin/env python3
"""
Enhanced Market Making Bot Simulator with Dynamic Parameters
"""

# from tkinter.constants import TRUE    
import pandas as pd
import numpy as np
from dataclasses import dataclass
from typing import List, Dict, Optional
from prediction_module import PredictionModule, PredictionResult
from core.enums import Candle, OrderType, Order, TradingResult, indicators_windows, prediction_fields
from core.telegram import Telegram, TG_Groups
from clients.okx import OKXClient
import datetime
import inspect
import matplotlib
matplotlib.use("Agg")  # headless backtest: never load interactive macosx backend (locks/EPERMs on detached overnight runs)
import matplotlib.pyplot as plt
from matplotlib.gridspec import GridSpec
from matplotlib.backends.backend_pdf import PdfPages
import sys
from market_extremes_calculator import MarketExtremesCalculator
from prediction_cache import PredictionCacheManager, PredictionCacheDB
import time
import os
import json
from core.grid_trace import write_short_grid as _grid_trace_write
from collections import deque
import configparser
from order_web_counter import OrderWebCounter
from strategies import create_strategy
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
# Candle timeframe aggregation helper (build 15m/60m/1d from 3m, etc.)
from core.timeframe_candles import build_timeframe_ohlcv_dataframes_from_short_timeframe
# import random

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")

telegram = Telegram()


########################################################
    # A C C U M U L A T I N G   P O S I T I O N S #
########################################################

_PM = None

def _init_prediction_worker(computed_data: Dict[str, pd.DataFrame], config_path: str, extremes: Dict):
    """Initializer to build a single PredictionModule per process."""
    global _PM
    mex = MarketExtremesCalculator()
    # Set extremes BEFORE creating PredictionModule so _initialize_extremes() can detect them
    mex.extremes = extremes
    _PM = PredictionModule(compute_data_df=computed_data, tests=True, extremes_calculator=mex)
    # Debug: print worker state
    print(
        f"  [Worker Init] dataframe shape: {_PM.compute_data_df['short'].shape}, lookback: {_PM.lookback_size}, "
        f"extremes: {len(extremes)} groups"
    )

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
        pr = _PM._predict_single_candle(i)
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
                #  candles: list[Candle] = None,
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
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.settings = config['SETTINGS']
        self.start_balance = start_balance
        self.balance = start_balance
        self.exchange_fee_maker = exchange_fee_maker
        self.exchange_fee_taker = exchange_fee_taker
        self.last_executed_order = last_executed_order
        self.prediction = None
        self.last_prediction = None

        # Trading state
        self.bid_orders: List[Order] = []
        self.ask_orders: List[Order] = []
        self.position = AccumulatingPosition()  # Single accumulating position
        self.equity_curve: List[float] = [start_balance]
        # Track the candle index for each balance point for accurate plotting
        self.equity_curve_indices: List[int] = [0]
        
        # Track (candle_index, realized_pnl) for each order type to plot cumulative performance
        self.stop_loss_pnl_curve: List[tuple[int, float]] = []
        self.take_profit_pnl_curve: List[tuple[int, float]] = []
        self.limit_orders_pnl_curve: List[tuple[int, float]] = []
        self.trend_limit_pnl_curve: List[tuple[int, float]] = []
        self.trend_trigger_close_pnl_curve: List[tuple[int, float]] = []
        self.timeout_close_pnl_curve: List[tuple[int, float]] = []
        
        # Position holding time statistics
        # Each list contains tuples of (hold_time_seconds, pnl)
        self.hold_time_over_50_pct: List[tuple[float, float]] = []  # Position > 50% of max
        self.hold_time_under_50_pct: List[tuple[float, float]] = []  # Position < 50% of max
        self.hold_time_no_change: List[tuple[float, float]] = []    # Time without position change
        self.hold_time_all: List[tuple[float, float]] = []          # All position closures
        
        # Position tracking state
        self._position_entry_time: Optional[pd.Timestamp] = None    # When position was first opened
        self._position_last_change_time: Optional[pd.Timestamp] = None  # Last time position size changed
        self._position_peak_size: float = 0.0                       # Peak position size during this hold
        self._position_entry_price: float = 0.0                     # Entry price at start
        self._position_accumulated_pnl: float = 0.0                 # Accumulated PnL tracking
        
        self.trend_regime = False
        # Additive instrumentation (no logic change): count True<->False flips
        # of trend_regime over the run as a proxy for grid cancel/rebuild load
        # (each flip in live = a full grid cancel+rebuild). Updated via
        # _note_regime() right after every trend_regime mutation.
        self._prev_trend_regime = False
        self._trend_regime_transitions = 0

        # Performance tracking
        self.peak_balance = start_balance
        self.current_drawdown = 0.0
        # v3 (A3): intrabar-adverse equity DD tracker (O(1) per bar).
        self._eq_peak = start_balance
        self._eq_max_dd = 0.0
        # FLIP EXPERIMENT (B1, env-gated, default OFF — uncommitted switch):
        # reduceOnly emulation for the trigger_limit close-ladder, see
        # docs/REALISM_AUDIT_2026-06-10.md §B1 (flip hypothesis A/B).
        self._trigger_limit_reduce_only = os.environ.get('TRIGGER_LIMIT_REDUCE_ONLY') == '1'
        self._flip_skips = 0
        self._flip_clamps = 0
        self._flip_clamped_volume = 0.0
        if self._trigger_limit_reduce_only:
            self.print("TRIGGER_LIMIT_REDUCE_ONLY=1 — trigger_limit fills clamped to reducible position (flip experiment)")
        # Full fill turnover per subtype (price * order.size). NOTE: the
        # per-bucket 'volume' fields in TRADING STATS count only the CLOSING
        # leg (closed_size) — see audit C6; this dict is the actual turnover.
        self.fill_volume_by_subtype: dict = {}
        self.risk_widen = 1.0
        self.volume = 0
        self.fees = 0
        self.stop_losses = {'i': 0, 'volume': 0, 'pnl': 0}
        self.take_profits = {'i': 0, 'volume': 0, 'pnl': 0}
        self.limit_orders = {'i': 0, 'volume': 0, 'pnl': 0}
        self.limit_fills_by_level: dict[int, int] = {}
        self.trend_limit = {'i': 0, 'volume': 0, 'pnl': 0}
        self.trend_trigger_close = {'i': 0, 'volume': 0, 'pnl': 0}
        self.trend_trigger_open = {'i': 0, 'volume': 0, 'pnl': 0}
        self.timeout_closes = {'i': 0, 'volume': 0, 'pnl': 0}
        self.slippage = float(self.settings['SLIPPAGE'])
        self.stop_loss_min_pos = float(self.settings['STOP_LOSS_MIN_POS'])
        self.take_profit_min_pos = float(self.settings['TAKE_PROFIT_MIN_POS'])
        self.leverage = float(self.settings['LEVERAGE'])
        # Position no-change timeout in minutes (0 = disabled)
        self.position_no_change_timeout = float(self.settings.get('POSITION_NO_CHANGE_TIMEOUT', 0))
        # EXPERIMENT (env-gated, default off): hard close N minutes after the
        # ORIGINAL flat->nonflat open (_position_entry_time), independent of the
        # no-change timeout above. A/B only — not for commit.
        self._open_max_hold_min = float(os.environ.get('TRIGGER_OPEN_MAX_HOLD_MIN', 0))
        if start_position != 0.0:
            if start_position > 0:
                self.position.add_long(start_position, start_pos_price, pd.Timestamp.now())
            else:
                self.position.add_short(abs(start_position), start_pos_price, pd.Timestamp.now())
        if lite_mode:
            # Minimal stub to provide lookback_size for OrderWebCounter
            class _StubPM:
                def __init__(self, lookback_size: int):
                    self.lookback_size = lookback_size
            self.client = OKXClient(config['OKX'], self.settings, lite_mode=True)
            self.extremes_calc = None
            stub_pm = _StubPM(lookback_override if lookback_override is not None else 120)
            # Use stub as prediction_module to satisfy checks in simulation
            self.prediction_module = stub_pm
            strategy_name = self.settings.get('STRATEGY', 'CLASSIC')
            self.order_web_counter = create_strategy(
                strategy_name,
                prediction_module=stub_pm,
                settings=self.settings,
                maker_fee=self.exchange_fee_maker,
                taker_fee=self.exchange_fee_taker,
                min_size=self.client.get_min_size(),
                last_id=0,
                client=self.client
            )
            self.print(f"Order web counter initialized (lite mode)")
        elif not live_mode and not lite_mode:
            self.client = OKXClient(config['OKX'], self.settings, candles=[])
            print(f"Client initialized")
            self.extremes_calc = MarketExtremesCalculator()
            print(f"Extremes calculator initialized")
            self.print(f"Extremes calculator initialized")
            self.prediction_module = PredictionModule(
                compute_data_df={}, 
                tests=True,
                extremes_calculator=self.extremes_calc
            )
            self.print(f"Prediction module initialized")
            self.set_prediction_module(self.prediction_module)
            # Create settings dict for OrderWebCounter from config
            strategy_name = self.settings.get('STRATEGY', 'CLASSIC')
            self.order_web_counter = create_strategy(
                strategy_name,
                prediction_module=self.prediction_module,
                settings=self.settings,
                maker_fee=self.exchange_fee_maker,
                taker_fee=self.exchange_fee_taker,
                min_size=self.client.get_min_size(),  # Default minimum size for simulation
                last_id=0,  # Start with order ID 0 for simulation
                client=self.client
            )
            self.print(f"Order web counter initialized")
        elif live_mode:
            self.client = client
            pnl = self.client.position['pnl']
            self.start_balance = start_balance - pnl
            self.balance = start_balance - pnl
            self.order_web_counter = order_web_counter
            self.print(f"Order web counter initialized (live mode)")
        # Regime tracking for sustainable parameter calculation
            message = f"SIMULATOR INITIALIZED:\n"
            message += f"Starting position: {start_position} at {start_pos_price}\n"
            message += f"Unrealized P&L: {pnl}\n"
            message += f"Total balance: {start_balance}\n"
            message += f"Margin balance: {start_balance - pnl}\n"
            if last_executed_order:
                message += f"Last executed price: {last_executed_order.price}\n"
                message += f"Last executed order side: {last_executed_order.order_side}\n"
            telegram.send_message(message, TG_Groups.MainGroup)
        self.trade_params: Optional[Dict[str, float]] = None
        # Divergence-trace: rolling last-60 1s candles attached to each record.
        self._recent_1s = deque(maxlen=60)
        self.min_size = self.client.get_min_size()
        self.min_size_treshold = self.min_size * float(self.settings['MIN_SIZE_TRESHOLD'])
        
        # Stop loss cooldown settings (prevents cascading stop losses during flash crashes)
        self.cooldown_min_seconds = 180  # 3 minutes minimum cooldown
        self.cooldown_max_seconds = 600  # 10 minutes maximum cooldown
        self.cooldown_volatility_threshold = 2.0  # Wait until ATR < 2x normal
        self.cooldown_until: Optional[pd.Timestamp] = None  # Timestamp when cooldown ends
        self.cooldown_base_atr: Optional[float] = None  # ATR at time of stop loss for comparison
        self.in_cooldown = False
        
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

    def get_takeprofit(self, prediction: PredictionResult):
        atr = prediction.atr_global / prediction.current_price # TODO: apply this ATR
        # atr = prediction.atr_long / current_price
        takeprofit = atr * float(self.settings['TAKE_PROFIT_MULTIPLIER'])
        return takeprofit
    
    def get_stoploss(self, prediction: PredictionResult):
        atr = prediction.atr_global / prediction.current_price # TODO: apply this ATR
        # atr = prediction.atr_long / current_price
        stoploss = atr * float(self.settings['STOP_LOSS_MULTIPLIER'])
        return stoploss

    def _activate_cooldown(self, current_time: pd.Timestamp):
        """Activate cooldown after stop loss to prevent cascading losses during flash crashes."""
        self.in_cooldown = True
        self.cooldown_until = current_time + pd.Timedelta(seconds=self.cooldown_min_seconds)
        # Store current ATR for volatility-based cooldown extension
        if self.prediction is not None:
            self.cooldown_base_atr = self.prediction.atr_short
        self.print(f"[COOLDOWN] Activated until {self.cooldown_until} (min {self.cooldown_min_seconds}s)")

    def _check_cooldown(self, current_time: pd.Timestamp, prediction: Optional[PredictionResult] = None) -> bool:
        """
        Check if we're still in cooldown period.
        Returns True if in cooldown (should NOT trade), False if cooldown ended.
        
        Cooldown ends when BOTH conditions are met:
        1. Minimum time has passed (cooldown_min_seconds)
        2. Volatility has dropped below threshold OR max time reached
        """
        if not self.in_cooldown:
            return False
        
        # Check if minimum time has passed
        if current_time < self.cooldown_until:
            return True  # Still in minimum cooldown
        
        # Minimum time passed - check volatility
        if prediction is not None and self.cooldown_base_atr is not None:
            current_atr = prediction.atr_short
            # If current ATR is still elevated, extend cooldown
            if current_atr > self.cooldown_base_atr * self.cooldown_volatility_threshold:
                # But don't exceed max cooldown
                max_cooldown_end = self.cooldown_until + pd.Timedelta(
                    seconds=self.cooldown_max_seconds - self.cooldown_min_seconds
                )
                if current_time < max_cooldown_end:
                    return True  # Extended cooldown due to high volatility
        
        # Cooldown ended
        self.in_cooldown = False
        self.cooldown_until = None
        self.cooldown_base_atr = None
        self.print(f"[COOLDOWN] Ended at {current_time}")
        return False

    def _track_position_opened(self, entry_time: pd.Timestamp, entry_price: float, size: float):
        """Track when a new position is opened from flat."""
        self._position_entry_time = entry_time
        self._position_last_change_time = entry_time
        self._position_peak_size = abs(size)
        self._position_entry_price = entry_price
        self._position_accumulated_pnl = 0.0

    def _track_position_changed(self, change_time: pd.Timestamp, current_size: float, realized_pnl: float):
        """Track when position size changes (partial close or add)."""
        if self._position_last_change_time is not None and self._position_entry_time is not None:
            # Record time without change and PnL
            hold_time = (change_time - self._position_last_change_time).total_seconds()
            if hold_time > 0 and realized_pnl != 0:
                self.hold_time_no_change.append((hold_time, realized_pnl))
        
        self._position_last_change_time = change_time
        self._position_accumulated_pnl += realized_pnl
        
        # Update peak size
        if abs(current_size) > self._position_peak_size:
            self._position_peak_size = abs(current_size)

    def _track_position_closed(self, close_time: pd.Timestamp, final_pnl: float):
        """Track when a position is fully closed.
        
        Args:
            close_time: When the position was closed
            final_pnl: Total PnL for this position (already includes accumulated)
        """
        if self._position_entry_time is None:
            return
        
        # Calculate total hold time
        total_hold_time = (close_time - self._position_entry_time).total_seconds()
        total_pnl = final_pnl  # Already includes accumulated from partial closes
        
        if total_hold_time > 0:
            # Record in all positions
            self.hold_time_all.append((total_hold_time, total_pnl))
            
            # Categorize by position size relative to max
            # Use peak size to determine if this was a "large" or "small" position hold
            max_pos = self.get_max_pos()
            if max_pos > 0:
                peak_pct = (self._position_peak_size * self._position_entry_price) / max_pos
                if peak_pct >= 0.5:
                    self.hold_time_over_50_pct.append((total_hold_time, total_pnl))
                else:
                    self.hold_time_under_50_pct.append((total_hold_time, total_pnl))
        
        # Reset tracking state
        self._position_entry_time = None
        self._position_last_change_time = None
        self._position_peak_size = 0.0
        self._position_entry_price = 0.0
        self._position_accumulated_pnl = 0.0

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2026-')[1][:-2], self.file_name, line_number, *args, **kwargs)
    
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

    def should_order_execute(self, order: Order, current_price: float,
                             is_open_step: bool = False, candle: Candle = None,
                             live_mode: bool = False) -> tuple[bool, float]:
        """Check if order should execute and return execution price.

        Two-mode fill semantics:

        1. **is_open_step=True** (first intrabar step, current_price == candle.open):
           A *marketable* limit (BID with limit > open, or ASK with limit < open)
           fills AT THE OPEN PRICE — not at the limit. This models reality: when
           the bar opens, our resting marketable limit takes liquidity at the best
           opposite price, which by construction equals open. A non-marketable
           limit (BID with limit < open, ASK with limit > open) does NOT fill at
           open — it waits for the price to touch its level later in the bar.

        2. **is_open_step=False** (subsequent steps: low/high/close):
           A limit fills if its level is touched, AT THE LIMIT PRICE. This is
           Pine-style conservative behaviour: we report the fill at the limit
           even when the touch sample (current_price) is more favourable. The
           extra slippage that real markets give us is a buffer in our favour.

        Fill comparisons for regular limits are STRICT (`>` / `<`), i.e.
        pessimistic-fill: a BID fills only when price strictly crosses below
        its level (low < bid_price), modelling "all liquidity at the level
        was consumed, including ours". A bare touch (low == bid_price) is
        NOT a fill — we assume we're at the back of the queue. This partially
        compensates for the queue-position model being absent. Trigger
        comparisons (algo orders) stay at `>=` / `<=` because OKX's trigger
        engine fires on touch, not cross.
        """
        if order.is_algo_order and order.trigger_price:
            # Two paths:
            # (a) `trigger_above is None`  →  LEGACY side-based behaviour.
            #     Used by OrderWebCounter trend-prevention triggers, ClassicStrategy,
            #     and anything that doesn't explicitly set trigger_above.
            #     Live fires these as MARKET orders (orderPx=-1 in
            #     okx.place_trigger_algo_order), so the fill is modelled as
            #     current_price (the sample that fired the trigger) moved
            #     AGAINST us by SLIPPAGE, covering spread + book impact.
            #     2026-06-10: replaced the old optimistic clamp
            #     min/max(order.price, current_price) — a market order never
            #     fills at order.price, the book doesn't know that price.
            #     Applies to BOTH trigger_open and trigger_close (both are
            #     market in live). Same convention as SL fills
            #     (stop_loss_price * (1 ± slippage)): not clamped to the
            #     candle range — slippage models depth beyond last px.
            # (b) `trigger_above is True/False`  →  DIRECTION-AWARE behaviour.
            #     Used by FFTStrategy SL/TP triggers. Flag explicitly tells us which
            #     direction the trigger fires; conservative clamp (against trader).
            if order.trigger_above is None:
                # Fire DIRECTION comes from triggerPx vs the reference last price
                # captured at placement (trigger_ref_last_px) — exactly how OKX
                # decides which way a legacy trigger fires:
                #   trigger_price > ref  -> fire-on-rise  (fires when current >= trigger)
                #   trigger_price < ref  -> fire-on-fall  (fires when current <= trigger)
                #   trigger_price == ref -> immediate     (market trigger_close)
                # The old code used order_side ALONE (BID: current>=trigger,
                # ASK: current<=trigger), ignoring ref — so a buy trigger placed
                # BELOW current fired INSTANTLY instead of waiting for the drop.
                # Those phantom fills masked the live wrong-side entry grid (BUG A).
                # Fallback ref = trigger_price (immediate) when unset, preserving
                # behaviour for callers that don't carry a reference px.
                ref = order.trigger_ref_last_px
                if ref is None:
                    ref = order.trigger_price
                if order.trigger_price > ref:
                    fired = current_price >= order.trigger_price
                elif order.trigger_price < ref:
                    fired = current_price <= order.trigger_price
                else:
                    fired = True
                if fired:
                    if order.order_subtype == "trigger_open":
                        self.position.close_price = 0
                        self.position.top_pnl = 0
                    # FIRE-AT-TOUCH base price (unchanged): open step (gap over
                    # the level between bars) fills around the open sample; later
                    # steps fill around the trigger level itself, NOT the bar
                    # extreme the walk sampled next (the 2026-06-10 every-step
                    # current_price version booked ladders at the bar high/low,
                    # flipping a +3329%/2y config negative). Slippage stays
                    # against the trader; SIGN by order_side.
                    base_px = current_price if is_open_step else order.trigger_price
                    if order.order_side == OrderType.BID:
                        return True, base_px * (1 + self.slippage)
                    elif order.order_side == OrderType.ASK:
                        return True, base_px * (1 - self.slippage)
            else:
                # Direction-aware path (FFTStrategy).
                if order.trigger_above:
                    fired = current_price >= order.trigger_price
                else:
                    fired = current_price <= order.trigger_price
                if fired:
                    if order.order_subtype == "trigger_open":
                        self.position.close_price = 0
                        self.position.top_pnl = 0
                    # Conservative fill (against the trader): BID pays at least
                    # order.price (or higher if current is above); ASK receives at
                    # most order.price (or lower if current is below).
                    if order.order_side == OrderType.BID:
                        return True, max(order.price, current_price)
                    elif order.order_side == OrderType.ASK:
                        return True, min(order.price, current_price)
        else:
            # Regular limit orders — STRICT pessimistic fill.
            # BID fills only when price strictly crosses below limit (low < bid).
            # ASK fills only when price strictly crosses above limit (high > ask).
            # Equality (touch) is NOT a fill: we assume back-of-queue position.
            #
            # Defensive: shadow simulator (live_mode) receives Order objects
            # built by live MMBot. Trigger orders waiting for activation have
            # order.price=None until the trigger fires (price gets set inside
            # check_for_triggers). If is_algo_order flag wasn't set on such
            # an order, it falls through to this branch — TypeError on the
            # None > float compare. Skip silently: not yet fillable.
            if order.price is None:
                raise ValueError(f"Order price is None: {order}")
            if order.order_side == OrderType.BID:
                if order.price > current_price:
                    if is_open_step:
                        # Marketable BID at bar open: fills at open (taker), not at limit.
                        order.taker_fill = True  # A6: charge taker fee downstream
                        return True, current_price
                    # Order is crossed. Clamp the fill into [low, high]:
                    #  - in-range  -> returns order.price (limit fill, unchanged)
                    #  - gapped through (BID above candle.high, market gapped
                    #    down past it) -> fills at candle.high, the pessimistic
                    #    in-candle price; never a price the market didn't trade.
                    # A resting order can legitimately sit outside a LATER candle
                    # (placed a prior cycle ago + 1s gaps on fast moves), so this
                    # is a normal gap-fill, not an error. Do NOT raise.
                    fill_price = min(max(order.price, candle.low), candle.high)
                    self._report_clamp(order, fill_price, candle, live_mode)
                    return True, fill_price
            elif order.order_side == OrderType.ASK:
                if order.price < current_price:
                    if is_open_step:
                        # Marketable ASK at bar open: fills at open (taker), not at limit.
                        order.taker_fill = True  # A6: charge taker fee downstream
                        return True, current_price
                    # Symmetric to BID: in-range -> order.price; gapped through
                    # (ASK below candle.low, market gapped up past it) -> fills
                    # at candle.low. Same clamp expression: the crossing
                    # condition already restricts which boundary can bind.
                    fill_price = min(max(order.price, candle.low), candle.high)
                    self._report_clamp(order, fill_price, candle, live_mode)
                    return True, fill_price
            else:
                self.print(f"ALARM: Unknown order type: {order.order_side}")
        return False, 0.0

    def _report_clamp(self, order: Order, fill_price: float, candle: Candle, live_mode: bool) -> None:
        """Report when the gap-fill clamp actually trimmed the fill price (the
        order sat outside the candle range and got pulled to a boundary).
        live sim -> Telegram Alerts; local sim -> log. No-op when nothing was
        trimmed (in-range fill, fill_price == order.price)."""
        raw = order.price
        if raw is None or candle is None or raw == 0 or fill_price == raw:
            return
        trim_pct = abs(fill_price - raw) / raw * 100.0
        side = 'BID' if order.order_side == OrderType.BID else 'ASK'
        msg = (f"CLAMP {side}: limit {raw} -> fill {fill_price} "
               f"(trim {trim_pct:.4f}%), candle [{candle.low}, {candle.high}]")
        if live_mode:
            try:
                asyncio.create_task(telegram.async_send_message(msg, TG_Groups.Alerts))
            except Exception:
                try:
                    telegram.send_message(msg, TG_Groups.Alerts)
                except Exception:
                    pass
        else:
            self.print(msg)

    # ---------------- divergence trace (gated by DIVERGENCE_TRACE_DIR) ----------------
    def _div_trace_write(self, record: dict) -> None:
        """Append one per-cycle record to
        <DIVERGENCE_TRACE_DIR>/divergence_trace_<source>.jsonl. No-op if unset."""
        d = os.environ.get("DIVERGENCE_TRACE_DIR")
        if not d:
            return
        try:
            os.makedirs(d, exist_ok=True)
            src = record.get("source", "unknown")
            path = os.path.join(d, f"divergence_trace_{src}.jsonl")
            with open(path, "a", buffering=1) as f:
                f.write(json.dumps(record, default=str, sort_keys=True) + "\n")
        except Exception as e:
            self.print(f"[divtrace] write failed: {e}")

    @staticmethod
    def _div_pred_fields(prediction) -> dict:
        out = {"current_price": getattr(prediction, "current_price", None),
               "timestamp": str(getattr(prediction, "timestamp", None))}
        for base in ("trend_strength", "volatility_score", "atr",
                     "resistance", "support", "bb_upper", "bb_lower"):
            for tf in ("short", "medium", "long", "global"):
                k = f"{base}_{tf}"
                out[k] = getattr(prediction, k, None)
        for extra in ("trend_strength_weighted", "volatility_score_weighted",
                      "current_funding_rate", "funding_score"):
            if hasattr(prediction, extra):
                out[extra] = getattr(prediction, extra)
        return out

    def _div_df_tails(self, n: int = 3, ts=None) -> dict:
        # Slice each frame to rows AT OR BEFORE the cycle timestamp before taking
        # the last n. The offline sim holds the FULL precomputed window, so
        # without this slice the tail is always the window-END, not the current
        # cycle — making it incomparable to the live df (which ends at the
        # current candle).
        tails = {}
        pm = getattr(self.order_web_counter, "prediction_module", None) or getattr(self, "prediction_module", None)
        cdf = getattr(pm, "compute_data_df", None) if pm is not None else None
        if not isinstance(cdf, dict):
            return tails
        _ts = None
        if ts is not None:
            try:
                _ts = pd.Timestamp(ts)
                if _ts.tz is not None:
                    _ts = _ts.tz_localize(None)
            except Exception:
                _ts = None
        for tf in ("short", "medium", "long", "global"):
            df = cdf.get(tf)
            if df is None or len(df) == 0:
                continue
            if _ts is not None:
                df = df[df.index <= _ts]
                if len(df) == 0:
                    continue
            rows = []
            for idx, row in df.iloc[-n:].iterrows():
                r = {"ts_ms": int(pd.Timestamp(idx).value // 1_000_000)}
                for col in df.columns:
                    try:
                        r[col] = float(row.get(col))
                    except Exception:
                        r[col] = None
                rows.append(r)
            tails[tf] = rows
        return tails

    @staticmethod
    def _div_orders(orders) -> list:
        out = []
        for o in (orders or []):
            out.append({
                "index": int(getattr(o, "index", -1)) if getattr(o, "index", None) is not None else -1,
                "price": float(getattr(o, "price", 0) or 0),
                "size": float(getattr(o, "size", 0) or 0),
                "subtype": str(getattr(o, "order_subtype", "")),
                "side": "BID" if getattr(o, "order_side", None) == OrderType.BID else "ASK",
                "client_id": str(getattr(o, "client_id", "")),
                "to_change": bool(getattr(o, "to_change", False)),
            })
        return out

    def _div_state(self) -> dict:
        owc = self.order_web_counter
        return {
            "position": float(self.position.total_size),
            "avg_entry_price": float(getattr(self.position, "avg_entry_price", 0) or 0),
            "balance": float(self.balance),
            "first_bid_price": float(getattr(owc, "first_bid_price", 0) or 0),
            "first_ask_price": float(getattr(owc, "first_ask_price", 0) or 0),
            "similar_counts": int(getattr(owc, "similar_counts", 0)),
            "last_executed_client_id": str(getattr(owc, "last_executed_client_id", "")),
            "trend_follow_active": bool(getattr(owc, "_trend_follow_active", False)),
        }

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

    def get_max_pos(self):
        return self.balance * self.leverage

    def check_stoploss(self, current_price: float, current_time: pd.Timestamp, candle_index: int, prediction: PredictionResult, live_mode: bool = False, df: pd.DataFrame = None):
        """Check and execute stop losses for open positions"""
        # current_price = float(current_price)
        # Only check if there's an open position
        if self.position.is_flat():
            return
        max_pos = self.get_max_pos()
        stoploss_treshold = abs(self.position.total_size * current_price) > max_pos * self.stop_loss_min_pos
        if stoploss_treshold:
            avg_entry_price = self.position.avg_entry_price
            stoploss = self.get_stoploss(prediction)
            # v3 (A4): exit price = breach sample with slippage. Since the fire
            # condition already puts the sample beyond the level, the min/max
            # against stop_loss_price is a guard "never better than the level",
            # not a clamp back to it: in-range breach fills near the sample
            # (slightly worse than the old fill-at-level), gap fills at the far
            # sample — never at a price the path didn't trade. (Dead duplicate
            # `if stoploss_treshold:` removed.)
            if self.position.is_long():
                stop_loss_price = (1 - stoploss) * avg_entry_price * (1 - self.slippage)
                if current_price < stop_loss_price:
                    exit_px = min(stop_loss_price, current_price * (1 - self.slippage))
                    self._close_position(self.position, exit_px, current_time, "stop_loss", candle_index, live_mode)
            else:  # SHORT
                stop_loss_price = (1 + stoploss) * avg_entry_price * (1 + self.slippage)
                if current_price > stop_loss_price:
                    exit_px = max(stop_loss_price, current_price * (1 + self.slippage))
                    self._close_position(self.position, exit_px, current_time, "stop_loss", candle_index, live_mode)
        
        # Check position no-change timeout (close if position hasn't changed for too long)
        if self.position_no_change_timeout > 0 and self._position_last_change_time is not None:
            if not self.position.is_flat():
                time_since_change = (current_time - self._position_last_change_time).total_seconds() / 60.0  # in minutes
                if time_since_change >= self.position_no_change_timeout:
                    self._close_position(self.position, current_price, current_time, "timeout", candle_index, live_mode)

        # EXPERIMENT (env-gated, default off): hard close N min after ORIGINAL open
        if self._open_max_hold_min > 0 and self._position_entry_time is not None and not self.position.is_flat():
            held = (current_time - self._position_entry_time).total_seconds() / 60.0
            if held >= self._open_max_hold_min:
                self._close_position(self.position, current_price, current_time, "timeout", candle_index, live_mode)

    def check_take_profit(self, current_price: float, current_time: pd.Timestamp, candle_index: int, prediction: PredictionResult, live_mode: bool = False):
        """Check TP at any intrabar price point, mimicking the real bot's standing TP limit order.
        
        The real bot places a reduceOnly limit order on the exchange that fills whenever
        price touches the TP level. This method replicates that by checking TP at every
        OHLC point rather than only at candle close.
        """
        if self.position.is_flat():
            return
        max_pos = self.get_max_pos()
        if abs(self.position.total_size * current_price) <= max_pos * self.take_profit_min_pos:
            return
        takeprofit = self.get_takeprofit(prediction)
        avg_entry_price = self.position.avg_entry_price
        # STRICT pessimistic fill — TP is a standing reduceOnly limit on the
        # real exchange; same back-of-queue assumption as regular limits
        # (see should_order_execute). Bare touch is not a fill.
        if self.position.is_long():
            take_profit_price = (1 + takeprofit) * avg_entry_price
            if current_price > take_profit_price:
                self._close_position(self.position, take_profit_price, current_time, "take_profit", candle_index, live_mode)
        elif self.position.is_short():
            take_profit_price = (1 - takeprofit) * avg_entry_price
            if current_price < take_profit_price:
                self._close_position(self.position, take_profit_price, current_time, "take_profit", candle_index, live_mode)

    def execute_order(self, order: Order, 
                            execution_price: float, 
                            execution_time: pd.Timestamp, 
                            candle_index: int, 
                            live_mode: bool = False):
        """Execute an order at the given price"""

        # Prevent double execution
        if order.executed:
            return

        # FLIP EXPERIMENT (B1, env-gated, default OFF): with
        # TRIGGER_LIMIT_REDUCE_ONLY=1 a trigger_limit fill can only REDUCE the
        # position — size is clamped to the reducible amount; an order that
        # cannot reduce (flat or same-direction position) is dropped, like OKX
        # auto-cancels an unreducible reduceOnly limit. Default (env unset):
        # behaviour unchanged — ladder leftovers may flip the position.
        if self._trigger_limit_reduce_only and order.order_subtype == 'trigger_limit':
            pos = self.position.total_size
            reducible = max(0.0, pos) if order.order_side == OrderType.ASK else max(0.0, -pos)
            if reducible <= 0.0:
                order.executed = True
                self._flip_skips += 1
                if order in self.bid_orders:
                    self.bid_orders.remove(order)
                elif order in self.ask_orders:
                    self.ask_orders.remove(order)
                return
            if order.size > reducible:
                self._flip_clamps += 1
                self._flip_clamped_volume += (order.size - reducible) * execution_price
                order.size = reducible

        order.executed = True
        order.execution_price = execution_price
        order.execution_timestamp = execution_time
        # order.size = self.client.fit_size(order.size)
        # self.print(f"Executing {order.order_side.value} order {order.order_id} at {execution_price}")
        current_price = execution_price
        # Snapshot position and realized before execution to extract implicit close PnL
        pos_size_before = self.position.total_size
        was_flat_before = self.position.is_flat()
        realized_before = self.position.realized_pnl
        order_close_pnl = 0.0  # Will store realized PnL from closing portion of this order
        # Calculate fees
        trade_value = execution_price * order.size
        self.volume += trade_value
        self.fill_volume_by_subtype[order.order_subtype] = \
            self.fill_volume_by_subtype.get(order.order_subtype, 0.0) + trade_value
        if order.is_algo_order or order.order_subtype == 'limit_taker' or order.taker_fill:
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
            order_close_pnl = realized_from_close_ex_fee  # Capture for hold time tracking
            if order.order_subtype.startswith('limit'):
                self.limit_orders['i'] += 1
                self.limit_orders['volume'] += execution_price * closed_size
                self.limit_orders['pnl'] += realized_from_close_ex_fee
                self.limit_fills_by_level[order.index] = self.limit_fills_by_level.get(order.index, 0) + 1
                if closed_size > 0:
                    self.limit_orders_pnl_curve.append((candle_index, realized_from_close_ex_fee))
            elif order.order_subtype == 'trigger_limit':
                self.trend_limit['i'] += 1
                self.trend_limit['volume'] += execution_price * closed_size
                self.trend_limit['pnl'] += realized_from_close_ex_fee
                if closed_size > 0:
                    self.trend_limit_pnl_curve.append((candle_index, realized_from_close_ex_fee))
            elif order.order_subtype == 'trigger_close':
                self.trend_trigger_close['i'] += 1
                self.trend_trigger_close['volume'] += execution_price * closed_size
                self.trend_trigger_close['pnl'] += realized_from_close_ex_fee
                if closed_size > 0:
                    self.trend_trigger_close_pnl_curve.append((candle_index, realized_from_close_ex_fee))
            elif order.order_subtype == 'trigger_open':
                self.trend_trigger_open['i'] += 1
                self.trend_trigger_open['volume'] += execution_price * closed_size
                self.trend_trigger_open['pnl'] += realized_from_close_ex_fee
            elif order.order_subtype == 'sl_trigger':
                self.stop_losses['i'] += 1
                self.stop_losses['volume'] += execution_price * closed_size
                self.stop_losses['pnl'] += realized_from_close_ex_fee
                if closed_size > 0:
                    self.stop_loss_pnl_curve.append((candle_index, realized_from_close_ex_fee))
            elif order.order_subtype == 'tp_trigger':
                self.take_profits['i'] += 1
                self.take_profits['volume'] += execution_price * closed_size
                self.take_profits['pnl'] += realized_from_close_ex_fee
                if closed_size > 0:
                    self.take_profit_pnl_curve.append((candle_index, realized_from_close_ex_fee))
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
                message += f"Price {round(current_price, 6)}\n" 
                message += f"Size, coin: {round(change, 5)}\n"
                message += f"Size, USD: {round(trade_value, 2)}\n"
                message += f"Deals P&L, USD: {round(self.position.realized_pnl, 2)}\n"
                message += f"Balance, USD: {round(balance, 2)}\n"
                message += f"Position, coin: {round(self.position.total_size, 5)}\n"
                message += f"Position AvPx, USD: {round(self.position.avg_entry_price, 6)}\n"
                asyncio.create_task(telegram.async_send_message(message, TG_Groups.MainGroup))
                self.print(message)
                # Insert simulator deal into database for comparison with real deals
                if hasattr(self.client, 'database') and self.client.database:
                    self.client.database.insert_simulator_deal(
                        timestamp_ms=int(execution_time.timestamp() * 1000),
                        price=execution_price,
                        size=order.size,
                        side='buy',
                        order_type=order.order_subtype,
                        position_after=self.position.total_size,
                        avg_entry_price=self.position.avg_entry_price,
                        realized_pnl=self.position.realized_pnl,
                        balance=balance,
                        fees=fees
                    )
            else:
                to_print = f"Dt {datetime.datetime.fromtimestamp(execution_time.timestamp()).strftime('%Y-%m-%d %H:%M')} "
                to_print += f"CurPx {round(current_price, 3)} sz {round(change, 5)} Pos {round(self.position.total_size, 5)} "
                to_print += f"AvPx {round(self.position.avg_entry_price, 3)} Bal {balance:.2f} {order.order_subtype} pnl: {pnl} "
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
            order_close_pnl = realized_from_close_ex_fee  # Capture for hold time tracking
            if order.order_subtype.startswith('limit'):
                # Match BOTH 'limit' (maker) and 'limit_taker' (spread-crossing).
                # FFTStrategy uses 'limit_taker' for close-long ASK orders; with
                # strict == 'limit' those fell through every elif branch and
                # their PnL was never bucketed -> tuner saw PnL=$0 across all
                # profitable closes and computed PF=0. Mirrors BID-side branch.
                self.limit_orders['i'] += 1
                self.limit_orders['volume'] += execution_price * closed_size
                self.limit_orders['pnl'] += realized_from_close_ex_fee
                self.limit_fills_by_level[order.index] = self.limit_fills_by_level.get(order.index, 0) + 1
                if closed_size > 0:
                    self.limit_orders_pnl_curve.append((candle_index, realized_from_close_ex_fee))
            elif order.order_subtype == 'trigger_limit':
                self.trend_limit['i'] += 1
                self.trend_limit['volume'] += execution_price * closed_size
                self.trend_limit['pnl'] += realized_from_close_ex_fee
                if closed_size > 0:
                    self.trend_limit_pnl_curve.append((candle_index, realized_from_close_ex_fee))
            elif order.order_subtype == 'trigger_close':
                self.trend_trigger_close['i'] += 1
                self.trend_trigger_close['volume'] += execution_price * closed_size
                self.trend_trigger_close['pnl'] += realized_from_close_ex_fee
                if closed_size > 0:
                    self.trend_trigger_close_pnl_curve.append((candle_index, realized_from_close_ex_fee))
            elif order.order_subtype == 'trigger_open':
                self.trend_trigger_open['i'] += 1
                self.trend_trigger_open['volume'] += execution_price * closed_size
                self.trend_trigger_open['pnl'] += realized_from_close_ex_fee
            elif order.order_subtype == 'sl_trigger':
                self.stop_losses['i'] += 1
                self.stop_losses['volume'] += execution_price * closed_size
                self.stop_losses['pnl'] += realized_from_close_ex_fee
                if closed_size > 0:
                    self.stop_loss_pnl_curve.append((candle_index, realized_from_close_ex_fee))
            elif order.order_subtype == 'tp_trigger':
                self.take_profits['i'] += 1
                self.take_profits['volume'] += execution_price * closed_size
                self.take_profits['pnl'] += realized_from_close_ex_fee
                if closed_size > 0:
                    self.take_profit_pnl_curve.append((candle_index, realized_from_close_ex_fee))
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
                message += f"Price, USD: {round(current_price, 6)}\n" 
                message += f"Size, coin: {round(change, 5)}\n"
                message += f"Size, USD: {round(trade_value, 2)}\n"
                message += f"Deals P&L, USD: {round(self.position.realized_pnl, 2)}\n"
                message += f"Balance, USD: {round(balance, 2)}\n"
                message += f"Position, coin: {round(self.position.total_size, 5)}\n"
                message += f"Position AvPx, USD: {round(self.position.avg_entry_price, 6)}\n"
                asyncio.create_task(telegram.async_send_message(message, TG_Groups.MainGroup))
                self.print(message)
                # Insert simulator deal into database for comparison with real deals
                if hasattr(self.client, 'database') and self.client.database:
                    self.client.database.insert_simulator_deal(
                        timestamp_ms=int(execution_time.timestamp() * 1000),
                        price=execution_price,
                        size=order.size,
                        side='sell',
                        order_type=order.order_subtype,
                        position_after=self.position.total_size,
                        avg_entry_price=self.position.avg_entry_price,
                        realized_pnl=self.position.realized_pnl,
                        balance=balance,
                        fees=fees
                    )
            else:
                to_print = f"Dt {datetime.datetime.fromtimestamp(execution_time.timestamp()).strftime('%Y-%m-%d %H:%M')} "
                to_print += f"CurPx {round(current_price, 3)} sz {round(change, 5)} Pos {round(self.position.total_size, 5)} "
                to_print += f"AvPx {round(self.position.avg_entry_price, 3)} Bal {balance:.2f} {order.order_subtype} pnl: {pnl} "
                to_print += f" i {candle_index} vol {int(self.volume)}"
                self.print(to_print)
            self.position.realized_pnl = 0.0
            self.update_equity_curve(balance, candle_index)
            self.ask_orders.remove(order)
            # Calculate stop loss based on average entry price (2x ATR above avg entry)
        order.executed = True
        self.last_executed_order = order if order.order_subtype.startswith('limit') else None
        # Remove executed order from active orders
        # self.orders = [o for o in self.orders if not o.executed]
        if not self.trend_regime:
            # self.bid_orders, self.ask_orders = self.order_web_counter.expand_web_side(order.order_side, 
            #                                                                         order.size,
            #                                                                         execution_price, 
            #                                                                         execution_time, 
            #                                                                         self.position.total_size,
            #                                                                         self.bid_orders,
            #      
            # self.order_web_counter.update_market_indicators(candle_index=candle_index, current_price=self.prediction.current_price, prediction=self.prediction)
            if live_mode:
                balance_usd = self.client.get_balance()
                pnl = self.client.position['pnl']
                balance = balance_usd - pnl
            else:
                balance = self.balance
            self.bid_orders, self.ask_orders, self.trend_regime = self.order_web_counter.create_order_web(
                candle_index=candle_index,
                current_price=execution_price, 
                current_time=execution_time, 
                last_executed_order=order,
                position=self.position.total_size,
                balance=balance,
                prediction=self.prediction,
                bid_orders=self.bid_orders,
                ask_orders=self.ask_orders,
                trend_regime=self.trend_regime)
            self._note_regime()
            if live_mode:
                # self.print(f"{self.order_web_counter.bb_upper=} {self.order_web_counter.bb_lower=} {self.order_web_counter.bb_middle=} {self.order_web_counter.bb_position=}")
                message = f"\nTimestamp: {self.prediction.timestamp}\n"
                message += f"Similar counts: {self.order_web_counter.similar_counts}\nFirst bid price: {self.order_web_counter.first_bid_price}\n"
                message += f"First ask price: {self.order_web_counter.first_ask_price}\n"
                message += f"Current price: {execution_price}"
                if self.order_web_counter.trade_params:
                    message += f"\nTrade_params:\nbid_spread: {float(self.order_web_counter.trade_params['bid_spread'])}\nask_spread: {float(self.order_web_counter.trade_params['ask_spread'])}"
                    message += f"\nprofit_spread: {float(self.order_web_counter.trade_params['profit_spread'])}\nbase_size: {float(self.order_web_counter.trade_params['base_size'])}"
                    message += f"\ntrend_strength: {float(self.order_web_counter.trade_params['trend_strength'])}\nmax_position: {float(self.order_web_counter.trade_params['max_position'])}"
                message += f"\nclean_balance: {balance}\nposition: {self.position.total_size}\n\n"
                self.print(message)
                # self.print(f"{order.price=}, {order.size=} {order.order_side=}")
                # self.print('\n\nNEW ORDER WEB')
                # for o in self.ask_orders[:3][::-1]:
                #     self.print(f"{o.order_side}|{o.price}|{o.size}|#{o.index}|chng:{o.to_change}|cl.id:{o.client_id}")
                # self.print(f"----- CURRENT PRICE: {self.prediction.current_price} -----")
                # for o in self.bid_orders[:3]:
                #     self.print(f"{o.order_side}|{o.price}|{o.size}|#{o.index}|chng:{o.to_change}|cl.id:{o.client_id}")
                # self.print(f"{self.unpack_prediction(self.prediction)}")
        if abs(self.position.total_size) <= self.min_size:
            self.position.total_size = 0
            self.position.avg_entry_price = 0.0
            self.position.total_cost = 0.0
            self.position.last_update_time = execution_time
        
        # Track position holding time statistics
        is_flat_now = self.position.is_flat()
        
        if was_flat_before and not is_flat_now:
            # Position opened from flat
            self._track_position_opened(execution_time, execution_price, self.position.total_size)
        elif not was_flat_before and is_flat_now:
            # Position closed to flat through regular orders (not stop loss/take profit)
            # Add the final order's PnL to accumulated, then track closure
            final_pnl = self._position_accumulated_pnl + order_close_pnl
            self._track_position_closed(execution_time, final_pnl)
        elif not was_flat_before and not is_flat_now:
            # Position size changed but not closed
            # Track partial close with its realized PnL (for "hold time without change" stat)
            self._track_position_changed(execution_time, self.position.total_size, order_close_pnl)
        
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
    def close_position_on_trend_change(self, position, exit_price, candle_index, exit_time):
        if position.is_flat():
            # self.print(f"Position already closed, skipping")
            return
        pnl = position.get_pnl(exit_price)
        
        # Apply fees
        trade_value = exit_price * abs(position.total_size)
        self.volume += trade_value
        fees = trade_value * self.exchange_fee_taker
        self.fees += fees
        self.trend_trigger_close['i'] += 1
        self.trend_trigger_close['volume'] += trade_value
        self.trend_trigger_close['pnl'] += pnl
        self.trend_trigger_close_pnl_curve.append((candle_index, pnl))
        self.balance += pnl - fees
        
        message = f"Change trend \n{datetime.datetime.fromtimestamp(exit_time.timestamp()).strftime('%Y-%m-%d %H:%M:%S')} \n sz {round(position.total_size, 5)} \n pnl {round(pnl, 2)} \n fee {round(fees, 2)} \n bal {int(self.balance)} \n px {round(exit_price, 2)} \n avpx {round(position.avg_entry_price, 2)} \n vol {int(self.volume)}"
        self.print(message)
        position.total_size = 0.0
        position.avg_entry_price = 0.0
        position.total_cost = 0.0
        position.last_update_time = exit_time
        self.update_equity_curve(self.balance, candle_index)

    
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
        if reason == "take_profit":
            # v3 (A5): fixed dead branch — the literal was "take profit" (space)
            # while every caller passes "take_profit", so ALL TP closes were
            # silently charged TAKER fee. Live TP is a resting reduceOnly limit
            # -> maker.
            fees = trade_value * self.exchange_fee_maker
        else:
            fees = trade_value * self.exchange_fee_taker
        self.fees += fees
        if reason == "stop_loss":
            self.stop_losses['volume'] += trade_value
            self.stop_losses['pnl'] += pnl
            self.stop_losses['i'] += 1
            self.stop_loss_pnl_curve.append((candle_index, pnl))
            # Activate cooldown after stop loss to prevent cascading losses
            self._activate_cooldown(exit_time)
        elif reason == "take_profit":
            self.take_profits['volume'] += trade_value
            self.take_profits['pnl'] += pnl
            self.take_profits['i'] += 1
            self.take_profit_pnl_curve.append((candle_index, pnl))
        elif reason == "timeout":
            self.timeout_closes['volume'] += trade_value
            self.timeout_closes['pnl'] += pnl
            self.timeout_closes['i'] += 1
            self.timeout_close_pnl_curve.append((candle_index, pnl))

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
            message += f"Price, USD: {round(exit_price, 6)}\n"
            message += f"Position AvPx, USD: {round(position.avg_entry_price, 6)}\n"
            asyncio.create_task(telegram.async_send_message(message, TG_Groups.MainGroup))
            self.print(message)
            # Insert simulator deal into database for comparison with real deals
            # If position was long, closing = sell; if short, closing = buy
            close_side = 'sell' if position.total_size > 0 else 'buy'
            if hasattr(self.client, 'database') and self.client.database:
                self.client.database.insert_simulator_deal(
                    timestamp_ms=int(exit_time.timestamp() * 1000),
                    price=exit_price,
                    size=abs(position.total_size),
                    side=close_side,
                    order_type=reason,
                    position_after=0.0,  # Position is closed
                    avg_entry_price=position.avg_entry_price,
                    realized_pnl=pnl - fees,
                    balance=self.balance,
                    fees=fees
                )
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
        
        # Track position holding time before closing
        # Include accumulated PnL from partial closes plus this final close PnL
        total_position_pnl = self._position_accumulated_pnl + (pnl - fees)
        self._track_position_closed(exit_time, total_position_pnl)
        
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
        # Do NOT force an immediate post-close order-web rebuild. Clearing
        # bid/ask_orders is enough; the new grid is built on the next prediction
        # change (next minute) at that minute's prediction.current_price — kept
        # consistent with live (effective-TP reset returns, waits for count_order_web).
        # Forcing a rebuild here re-anchored on a stale intra-minute price and
        # fabricated reverse-profit re-entries (honest-sim fix 2026-06-19).
        # self.last_prediction = None
        # Reset trend regime to start fresh with market making
        self.trend_regime = False
        self._note_regime()

        # Live mode: the shadow sim no longer force-closes the real position nor
        # syncs cooldown (the async bot.close_position() here fired mid grid
        # rebuild and wiped batch_orders_response -> re-placed client_ids ->
        # 51016 storm; it also let the sim drive live risk). Shadow and live are
        # expected to diverge — the SHADOW DISAGREES notifier added only noise.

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
    
    def plot_performance(self, save_path: str | None = "trading_performance.png", historical_data: pd.DataFrame = None, *, return_fig: bool = False):
        """Plot trading performance visualization"""
        
        # Create figure with structured subplots (Equity | Summaries)
        fig = plt.figure(figsize=(16, 10), constrained_layout=True)
        gs = GridSpec(2, 2, figure=fig, height_ratios=[1.2, 1.0])
        
        # X-axis as actual candle indices where balance changed
        x_indices = np.array(self.equity_curve_indices)
        
        # 1. Balance Curve (top, full width) with Price Curve on secondary y-axis
        ax_equity = fig.add_subplot(gs[0, :])
        ax_equity.plot(x_indices, self.equity_curve, 'b-', linewidth=1.5, label='Account Balance')
        ax_equity.axhline(y=self.start_balance, color='r', linestyle='--', alpha=0.7, label='Starting Balance')
        ax_equity.set_title('Account Balance and Coin Price Over Time', fontsize=14, fontweight='bold')
        ax_equity.set_ylabel('Balance ($)', fontsize=12, color='b')
        ax_equity.tick_params(axis='y', labelcolor='b')
        ax_equity.set_xlabel('Candle Index', fontsize=12)
        ax_equity.grid(True, alpha=0.3)
        if len(x_indices) > 0:
            ax_equity.set_xlim(x_indices[0], x_indices[-1])
        
        # Add price curve on secondary y-axis if historical_data is provided
        if historical_data is not None and 'close' in historical_data.columns:
            # Extract close prices for the indices where balance changed
            price_values = []
            valid_indices = []
            for idx in x_indices:
                if 0 <= idx < len(historical_data):
                    price_values.append(historical_data['close'].iloc[idx])
                    valid_indices.append(idx)
                else:
                    # If index is out of bounds, skip or use last available price
                    continue
            
            if len(price_values) > 0:
                ax_price = ax_equity.twinx()
                ax_price.plot(valid_indices, price_values, 'g-', linewidth=1.5, alpha=0.7, label='Coin Price')
                ax_price.set_ylabel('Price ($)', fontsize=12, color='g')
                ax_price.tick_params(axis='y', labelcolor='g')
                
                # Update legend to include both curves
                lines1, labels1 = ax_equity.get_legend_handles_labels()
                lines2, labels2 = ax_price.get_legend_handles_labels()
                ax_equity.legend(lines1 + lines2, labels1 + labels2, loc='upper left')
        else:
            # If no historical data, keep original legend
            ax_equity.legend()
        
        # Calculate drawdown series for summary stats
        drawdown_series = []
        peak = self.start_balance
        for balance in self.equity_curve:
            if balance > peak:
                peak = balance
            drawdown = (peak - balance) / peak * 100
            drawdown_series.append(drawdown)
        
        # Calculate returns for summary stats
        returns = np.diff(self.equity_curve)
        
        # 2a. Performance Metrics (bottom-left)
        ax_summary = fig.add_subplot(gs[1, 0])
        ax_summary.axis('off')
        
        # Calculate metrics
        total_return = (self.balance - self.start_balance) / self.start_balance * 100
        # v3 (A3): report the worse of curve-derived DD and the per-bar
        # intrabar-adverse tracker (open-position drawdown between fills).
        max_drawdown = max(max(drawdown_series), self._eq_max_dd * 100.0)
        
        # Use non-zero returns for trade statistics (same threshold as histogram)
        threshold = 0.01
        non_zero_returns = returns[np.abs(returns) > threshold]
        total_trades = len(non_zero_returns)
        winning_trades = len([r for r in non_zero_returns if r > 0])
        losing_trades = len([r for r in non_zero_returns if r < 0])
        win_rate = winning_trades / total_trades * 100 if total_trades > 0 else 0
        
        avg_win = np.mean([r for r in non_zero_returns if r > 0]) if winning_trades > 0 else 0
        avg_loss = np.mean([r for r in non_zero_returns if r < 0]) if losing_trades > 0 else 0
        
        # Extract start and end dates from historical_data if available
        start_date_str = "N/A"
        end_date_str = "N/A"
        if historical_data is not None and len(historical_data) > 0:
            try:
                # Get first and last index (should be datetime)
                start_date = historical_data.index[0]
                end_date = historical_data.index[-1]
                # Format dates nicely
                if hasattr(start_date, 'strftime'):
                    start_date_str = start_date.strftime('%Y-%m-%d %H:%M:%S')
                else:
                    start_date_str = str(start_date)
                if hasattr(end_date, 'strftime'):
                    end_date_str = end_date.strftime('%Y-%m-%d %H:%M:%S')
                else:
                    end_date_str = str(end_date)
            except Exception:
                pass  # Keep default "N/A" if extraction fails
        
        # FillVol block: wrap to <=2 items per line so the summary box never
        # overflows horizontally into the SETTINGS panel of the PDF (a single
        # joined line with all subtypes ran ~110 chars and clipped, 2026-06-12).
        _fv_items = [f"{k}: {int(v)}" for k, v in sorted(self.fill_volume_by_subtype.items())]
        _fv_lines = [' | '.join(_fv_items[i:i + 2]) for i in range(0, len(_fv_items), 2)] or ['(none)']
        _fv_block = ('\n' + ' ' * 8).join(_fv_lines)

        # Create text summary
        summary_text = f"""
        PERFORMANCE SUMMARY
        
        Start Date: {start_date_str}
        End Date: {end_date_str}
        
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

        Flip guard: {'ON' if self._trigger_limit_reduce_only else 'off'} | skips: {self._flip_skips} | clamps: {self._flip_clamps} | clamped vol: {int(self._flip_clamped_volume)}
        FillVol by subtype (full turnover; 'Vol' below = closing leg):
        {_fv_block}
        Stop Losses: {self.stop_losses['i']}  | Vol: {int(self.stop_losses['volume'])}  | PnL: {int(self.stop_losses['pnl'])}
        Take Profits: {self.take_profits['i']}  | Vol: {int(self.take_profits['volume'])}  | PnL: {int(self.take_profits['pnl'])}
        Timeout Closes: {self.timeout_closes['i']}  | Vol: {int(self.timeout_closes['volume'])}  | PnL: {int(self.timeout_closes['pnl'])}
        Trend Limit: {self.trend_limit['i']}  | Vol: {int(self.trend_limit['volume'])}  | PnL: {int(self.trend_limit['pnl'])}
        Trend Trigger Close: {self.trend_trigger_close['i']}  | Vol: {int(self.trend_trigger_close['volume'])}  | PnL: {int(self.trend_trigger_close['pnl'])}
        Trend Trigger Open: {self.trend_trigger_open['i']}  | Vol: {int(self.trend_trigger_open['volume'])}  | PnL: {int(self.trend_trigger_open['pnl'])}
        Limit Orders: {self.limit_orders['i']}  | Vol: {int(self.limit_orders['volume'])}  | PnL: {int(self.limit_orders['pnl'])}
        Fees Paid: {int(self.fees)}
        Total Vol, $: {int(self.volume)}
        """
        
        ax_summary.text(0.05, 0.95, summary_text, transform=ax_summary.transAxes, fontsize=12,
                        verticalalignment='top', fontfamily='monospace',
                        bbox=dict(boxstyle="round,pad=0.5", facecolor="lightgray", alpha=0.8))

        # 2b. Settings (two columns) (bottom-right)
        ax_stats = fig.add_subplot(gs[1, 1])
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
        
        if save_path:
            plt.savefig(save_path, dpi=300, bbox_inches='tight')
            print(f"Performance chart saved to: {save_path}")
        print(summary_text)
        if return_fig:
            return fig
        plt.close(fig)
    
    def get_monthly_returns_data(self, historical_data: pd.DataFrame = None) -> Optional[Dict]:
        """Return monthly returns data for export/combine. Returns None if insufficient data."""
        if historical_data is None or len(self.equity_curve_indices) <= 1:
            return None
        monthly_data = {}
        for eq_idx, candle_idx in enumerate(self.equity_curve_indices):
            if 0 <= candle_idx < len(historical_data):
                ts = historical_data.index[candle_idx]
                if hasattr(ts, 'year'):
                    month_key = (ts.year, ts.month)
                    balance = self.equity_curve[eq_idx]
                    if month_key not in monthly_data:
                        monthly_data[month_key] = {'first_balance': balance, 'last_balance': balance}
                    else:
                        monthly_data[month_key]['last_balance'] = balance
        if len(monthly_data) < 1:
            return None
        sorted_months = sorted(monthly_data.keys())
        month_labels = []
        monthly_returns = []
        prev_balance = self.start_balance
        for month_key in sorted_months:
            month_end = monthly_data[month_key]['last_balance']
            pct = ((month_end - prev_balance) / prev_balance * 100) if prev_balance > 0 else 0.0
            month_labels.append(f"{month_key[0]}-{month_key[1]:02d}")
            monthly_returns.append(round(pct, 4))
            prev_balance = month_end
        return {
            'months': month_labels,
            'returns': monthly_returns,
            'start_balance': self.start_balance,
            'final_balance': self.balance,
            'equity_curve': self.equity_curve,
            'equity_curve_indices': self.equity_curve_indices,
        }

    def plot_monthly_returns(self, save_path: str | None = "monthly_returns.png", historical_data: pd.DataFrame = None, *, return_fig: bool = False):
        """Plot monthly returns with drawdown and returns distribution"""
        
        if historical_data is None or len(self.equity_curve_indices) <= 1:
            msg = "No historical data available for monthly returns chart"
            print(msg)
            fig = plt.figure(figsize=(12, 8))
            fig.text(0.5, 0.5, msg, ha='center', va='center', fontsize=14)
            fig.suptitle("Monthly Returns", fontsize=16, fontweight='bold')
            if save_path:
                plt.savefig(save_path, dpi=300, bbox_inches='tight')
                print(f"Monthly returns chart saved to: {save_path}")
            if return_fig:
                return fig
            plt.close(fig)
            return None
        
        # Build a mapping of candle index -> timestamp and collect monthly data
        monthly_data = {}
        
        for eq_idx, candle_idx in enumerate(self.equity_curve_indices):
            if 0 <= candle_idx < len(historical_data):
                ts = historical_data.index[candle_idx]
                if hasattr(ts, 'year'):
                    month_key = (ts.year, ts.month)
                    balance = self.equity_curve[eq_idx]
                    
                    if month_key not in monthly_data:
                        monthly_data[month_key] = {'first_balance': balance, 'last_balance': balance}
                    else:
                        monthly_data[month_key]['last_balance'] = balance
        
        if len(monthly_data) < 1:
            msg = "Not enough monthly data to display"
            print(msg)
            fig = plt.figure(figsize=(12, 8))
            fig.text(0.5, 0.5, msg, ha='center', va='center', fontsize=14)
            fig.suptitle("Monthly Returns", fontsize=16, fontweight='bold')
            if save_path:
                plt.savefig(save_path, dpi=300, bbox_inches='tight')
                print(f"Monthly returns chart saved to: {save_path}")
            if return_fig:
                return fig
            plt.close(fig)
            return None
        
        # Calculate % returns for each month (shared logic for plot and get_monthly_returns_data)
        sorted_months = sorted(monthly_data.keys())
        month_labels = []
        monthly_returns = []
        
        prev_month_end_balance = self.start_balance
        
        for month_key in sorted_months:
            data = monthly_data[month_key]
            month_end_balance = data['last_balance']
            
            if prev_month_end_balance > 0:
                pct_return = ((month_end_balance - prev_month_end_balance) / prev_month_end_balance) * 100
            else:
                pct_return = 0.0
            
            month_labels.append(f"{month_key[0]}-{month_key[1]:02d}")
            monthly_returns.append(pct_return)
            prev_month_end_balance = month_end_balance
        
        # Create figure with GridSpec for layout: Monthly returns (top), Drawdown + Returns Distribution (bottom)
        num_months = len(month_labels)
        fig_width = max(14, num_months * 0.5)
        fig = plt.figure(figsize=(fig_width, 12), constrained_layout=True)
        gs = GridSpec(2, 2, figure=fig, height_ratios=[1.0, 1.0])
        
        # 1. Monthly Returns Bar Chart (top, full width)
        ax_monthly = fig.add_subplot(gs[0, :])
        colors = ['#2ecc71' if r >= 0 else '#e74c3c' for r in monthly_returns]
        bars = ax_monthly.bar(range(num_months), monthly_returns, color=colors, alpha=0.8, edgecolor='black', linewidth=0.5)
        
        # Add value labels on bars
        for bar, val in zip(bars, monthly_returns):
            height = bar.get_height()
            ax_monthly.annotate(f'{val:.1f}%',
                       xy=(bar.get_x() + bar.get_width() / 2, height),
                       xytext=(0, 3 if height >= 0 else -12),
                       textcoords="offset points",
                       ha='center', va='bottom' if height >= 0 else 'top',
                       fontsize=9, fontweight='bold')
        
        ax_monthly.set_xticks(range(num_months))
        ax_monthly.set_xticklabels(month_labels, rotation=45, ha='right', fontsize=10)
        ax_monthly.axhline(y=0, color='black', linestyle='-', linewidth=1)
        ax_monthly.set_title('Monthly Returns (% profit from 1st to 1st of each month)', fontsize=16, fontweight='bold', pad=20)
        ax_monthly.set_ylabel('Return (%)', fontsize=12)
        ax_monthly.set_xlabel('Month', fontsize=12)
        ax_monthly.grid(True, alpha=0.3, axis='y')
        
        # Add summary stats box
        avg_monthly = np.mean(monthly_returns)
        positive_months = len([r for r in monthly_returns if r > 0])
        total_return = ((self.balance - self.start_balance) / self.start_balance) * 100
        max_gain = max(monthly_returns)
        max_loss = min(monthly_returns)
        
        stats_text = (f'Avg Monthly Return: {avg_monthly:.2f}%\n'
                     f'Positive Months: {positive_months}/{num_months} ({positive_months/num_months*100:.1f}%)\n'
                     f'Best Month: {max_gain:.2f}%\n'
                     f'Worst Month: {max_loss:.2f}%\n'
                     f'Total Return: {total_return:.2f}%')
        
        ax_monthly.text(0.02, 0.98, stats_text, transform=ax_monthly.transAxes, verticalalignment='top', fontsize=11,
               bbox=dict(boxstyle="round,pad=0.5", facecolor="white", alpha=0.9, edgecolor='gray'))
        
        # 2. Drawdown Chart (bottom-left)
        ax_draw = fig.add_subplot(gs[1, 0])
        x_indices = np.array(self.equity_curve_indices)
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
        
        # 3. Returns Distribution (bottom-right)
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
        
        if save_path:
            plt.savefig(save_path, dpi=300, bbox_inches='tight')
            print(f"Monthly returns chart saved to: {save_path}")
        if return_fig:
            return fig
        plt.close(fig)

    def plot_order_type_performance(self, save_path: str | None = "order_type_performance.png", 
                                     historical_data: pd.DataFrame = None, *, return_fig: bool = False):
        """Plot cumulative realized PnL for each order type with BTC price on secondary y-axis"""
        
        # Collect all order type data
        order_types_data = [
            ('Stop Losses', self.stop_loss_pnl_curve, '#e74c3c', self.stop_losses),
            ('Take Profits', self.take_profit_pnl_curve, '#2ecc71', self.take_profits),
            ('Limit Orders', self.limit_orders_pnl_curve, '#3498db', self.limit_orders),
            ('Trend Limits', self.trend_limit_pnl_curve, '#9b59b6', self.trend_limit),
            ('Trend Trigger Close', self.trend_trigger_close_pnl_curve, '#f39c12', self.trend_trigger_close),
        ]
        
        # Check if we have any data to plot
        has_data = any(len(data[1]) > 0 for data in order_types_data)
        if not has_data:
            msg = "No order type performance data available"
            print(msg)
            fig = plt.figure(figsize=(16, 20))
            fig.text(0.5, 0.5, msg, ha='center', va='center', fontsize=14)
            fig.suptitle("Order Type Performance", fontsize=16, fontweight='bold')
            if save_path:
                plt.savefig(save_path, dpi=300, bbox_inches='tight')
                print(f"Order type performance chart saved to: {save_path}")
            if return_fig:
                return fig
            plt.close(fig)
            return None
        
        # Create figure with 5 subplots (one for each order type)
        fig, axes = plt.subplots(5, 1, figsize=(16, 20), constrained_layout=True)
        fig.suptitle('Order Type Performance - Cumulative Realized PnL', fontsize=16, fontweight='bold')
        
        # Calculate global min/max indices across ALL order types for consistent x-axis
        all_indices = []
        for _, pnl_curve, _, _ in order_types_data:
            if len(pnl_curve) > 0:
                all_indices.extend([d[0] for d in pnl_curve])
        
        if all_indices:
            global_min_idx = min(all_indices)
            global_max_idx = max(all_indices)
        else:
            global_min_idx = 0
            global_max_idx = len(historical_data) - 1 if historical_data is not None else 0
        
        # Pre-compute global price curve once (for consistent display across all subplots)
        global_price_indices = []
        global_price_values = []
        if historical_data is not None and 'close' in historical_data.columns:
            global_price_indices = list(range(global_min_idx, min(global_max_idx + 1, len(historical_data)), 
                                              max(1, (global_max_idx - global_min_idx) // 500)))
            for idx in global_price_indices:
                if 0 <= idx < len(historical_data):
                    global_price_values.append(historical_data['close'].iloc[idx])
                else:
                    global_price_indices.remove(idx)
        
        for ax_idx, (name, pnl_curve, color, stats) in enumerate(order_types_data):
            ax = axes[ax_idx]
            
            if len(pnl_curve) == 0:
                ax.text(0.5, 0.5, f'No {name} data available', ha='center', va='center', 
                       transform=ax.transAxes, fontsize=12)
                ax.set_title(f'{name} - Cumulative Realized PnL', fontsize=12, fontweight='bold')
                ax.set_ylabel('Cumulative PnL ($)', fontsize=10, color=color)
                # Still show price curve for empty order types
                if len(global_price_values) > 0:
                    ax.set_xlim(global_min_idx, global_max_idx)
                    ax_price = ax.twinx()
                    ax_price.plot(global_price_indices, global_price_values, 'gray', linewidth=0.8, 
                                 alpha=0.5, label='BTC Price')
                    ax_price.set_ylabel('BTC Price ($)', fontsize=10, color='gray')
                    ax_price.tick_params(axis='y', labelcolor='gray')
                continue
            
            # Sort by candle index and compute cumulative PnL
            sorted_data = sorted(pnl_curve, key=lambda x: x[0])
            indices = [d[0] for d in sorted_data]
            pnls = [d[1] for d in sorted_data]
            cumulative_pnl = np.cumsum(pnls)
            
            # Plot cumulative PnL
            ax.plot(indices, cumulative_pnl, color=color, linewidth=1.5, label=f'{name} Cumulative PnL')
            ax.axhline(y=0, color='gray', linestyle='--', alpha=0.5)
            ax.fill_between(indices, cumulative_pnl, 0, alpha=0.2, color=color)
            
            ax.set_title(f'{name} - Cumulative Realized PnL', fontsize=12, fontweight='bold')
            ax.set_ylabel('Cumulative PnL ($)', fontsize=10, color=color)
            ax.tick_params(axis='y', labelcolor=color)
            ax.grid(True, alpha=0.3)
            
            # Set x-axis limits to global range for consistent comparison
            ax.set_xlim(global_min_idx, global_max_idx)
            
            # Add BTC price on secondary y-axis using global price curve
            ax_price = None
            if len(global_price_values) > 0:
                ax_price = ax.twinx()
                ax_price.plot(global_price_indices, global_price_values, 'gray', linewidth=0.8, 
                             alpha=0.5, label='BTC Price')
                ax_price.set_ylabel('BTC Price ($)', fontsize=10, color='gray')
                ax_price.tick_params(axis='y', labelcolor='gray')
            
            # Add statistics box
            total_deals = stats['i']
            total_pnl = stats['pnl']
            avg_pnl = total_pnl / total_deals if total_deals > 0 else 0
            
            stats_text = (f"Deals: {total_deals}\n"
                         f"Total PnL: ${total_pnl:,.2f}\n"
                         f"Avg PnL: ${avg_pnl:,.2f}")
            
            ax.text(0.02, 0.98, stats_text, transform=ax.transAxes, verticalalignment='top', 
                   fontsize=9, bbox=dict(boxstyle="round,pad=0.3", facecolor="white", alpha=0.9))
            
            # Add legend
            lines1, labels1 = ax.get_legend_handles_labels()
            if ax_price is not None:
                lines2, labels2 = ax_price.get_legend_handles_labels()
                ax.legend(lines1 + lines2, labels1 + labels2, loc='upper right', fontsize=8)
            else:
                ax.legend(loc='upper right', fontsize=8)
        
        # Set common x-label for the last subplot
        axes[-1].set_xlabel('Candle Index', fontsize=12)
        
        if save_path:
            plt.savefig(save_path, dpi=300, bbox_inches='tight')
            print(f"Order type performance chart saved to: {save_path}")
        if return_fig:
            return fig
        plt.close(fig)
        return None

    def plot_hold_time_statistics(self, save_path: str | None = "hold_time_statistics.png", *, return_fig: bool = False):
        """
        Plot position holding time statistics with 4 scatter plots:
        1. Position hold time (over 50% of max position) vs PnL
        2. Position hold time without change vs PnL
        3. Position hold time (under 50% of max position) vs PnL
        4. Position hold time (all sizes) vs PnL
        """
        
        fig = plt.figure(figsize=(16, 12), constrained_layout=True)
        gs = GridSpec(2, 2, figure=fig)
        fig.suptitle('Position Holding Time Statistics', fontsize=16, fontweight='bold')
        
        def plot_scatter(ax, data: List[tuple], title: str, color: str):
            """Helper to plot a scatter chart with regression line."""
            if not data:
                ax.text(0.5, 0.5, 'No data available', ha='center', va='center', 
                       transform=ax.transAxes, fontsize=12)
                ax.set_title(title, fontsize=12, fontweight='bold')
                return
            
            hold_times = np.array([d[0] for d in data])
            pnls = np.array([d[1] for d in data])
            
            # Convert hold times to minutes for better readability
            hold_times_min = hold_times / 60.0
            
            # Scatter plot
            scatter = ax.scatter(hold_times_min, pnls, c=color, alpha=0.6, s=30, edgecolors='black', linewidths=0.5)
            
            # Add horizontal line at y=0
            ax.axhline(y=0, color='black', linestyle='--', alpha=0.5, linewidth=1)
            
            # Add regression line if enough data points
            if len(data) >= 3:
                try:
                    z = np.polyfit(hold_times_min, pnls, 1)
                    p = np.poly1d(z)
                    x_line = np.linspace(hold_times_min.min(), hold_times_min.max(), 100)
                    ax.plot(x_line, p(x_line), 'r--', linewidth=2, alpha=0.8, label=f'Trend: {z[0]:.2f}$/min')
                    ax.legend(loc='upper right', fontsize=9)
                except Exception:
                    pass
            
            # Calculate statistics
            avg_hold = np.mean(hold_times_min)
            avg_pnl = np.mean(pnls)
            total_pnl = np.sum(pnls)
            win_count = np.sum(pnls > 0)
            loss_count = np.sum(pnls < 0)
            
            # Add statistics text
            stats_text = f'Count: {len(data)}\n'
            stats_text += f'Avg Hold: {avg_hold:.1f} min\n'
            stats_text += f'Avg PnL: ${avg_pnl:.2f}\n'
            stats_text += f'Total PnL: ${total_pnl:.2f}\n'
            stats_text += f'Win/Loss: {win_count}/{loss_count}'
            ax.text(0.02, 0.98, stats_text, transform=ax.transAxes, fontsize=9,
                   verticalalignment='top', fontfamily='monospace',
                   bbox=dict(boxstyle='round,pad=0.3', facecolor='white', alpha=0.8))
            
            ax.set_xlabel('Hold Time (minutes)', fontsize=10)
            ax.set_ylabel('PnL ($)', fontsize=10)
            ax.set_title(title, fontsize=12, fontweight='bold')
            ax.grid(True, alpha=0.3)
        
        # 1. Position hold time (over 50% of max position) vs PnL
        ax1 = fig.add_subplot(gs[0, 0])
        plot_scatter(ax1, self.hold_time_over_50_pct, 
                    'Hold Time vs PnL (Position >50% Max)', '#e74c3c')
        
        # 2. Position hold time without change vs PnL
        ax2 = fig.add_subplot(gs[0, 1])
        plot_scatter(ax2, self.hold_time_no_change, 
                    'Hold Time Without Change vs PnL', '#3498db')
        
        # 3. Position hold time (under 50% of max position) vs PnL
        ax3 = fig.add_subplot(gs[1, 0])
        plot_scatter(ax3, self.hold_time_under_50_pct, 
                    'Hold Time vs PnL (Position <50% Max)', '#2ecc71')
        
        # 4. Position hold time (all sizes) vs PnL
        ax4 = fig.add_subplot(gs[1, 1])
        plot_scatter(ax4, self.hold_time_all, 
                    'Hold Time vs PnL (All Positions)', '#9b59b6')
        
        if save_path:
            plt.savefig(save_path, dpi=300, bbox_inches='tight')
            print(f"Hold time statistics chart saved to: {save_path}")
        if return_fig:
            return fig
        plt.close(fig)
        return None

    def check_asks(self, price, timestamp, candle_index, live_mode: bool = False, candle: Candle = None,
                   is_open_step: bool = False, _depth: int = 0):
        if _depth > 100:
            print(f"WARN: check_asks recursion depth > 100 at ts={timestamp} price={price} — breaking")
            return
        # price = float(price) if isinstance(price, str) else price
        for ask_order in list(self.ask_orders):
            should_execute, execution_price = self.should_order_execute(
                ask_order, price, is_open_step=is_open_step, candle=candle, live_mode=live_mode)
            if should_execute:
                self.execute_order(ask_order, execution_price, timestamp, candle_index, live_mode)
                # Cascade against the SAME input `price`, not `execution_price`.
                # When the bar touches `price`, ALL asks with ask.price < price
                # got crossed and must fire — not just the closest one. Previously
                # the recursion passed `execution_price` (= filled order's limit,
                # strictly below `price`), so on the next iteration the predicate
                # `ask.price < execution_price` excluded other crossed levels and
                # they were silently skipped — a latent under-fill bug.
                # is_open_step is NOT re-asserted: the marketable-at-open clamp
                # applies only to the first call.
                self.check_asks(price, timestamp, candle_index, live_mode, candle,
                                _depth=_depth + 1)
                break
            # else:
            #     return
        # self.check_top_pnl(price, timestamp, candle_index)

    def check_bids(self, price, timestamp, candle_index, live_mode: bool = False, candle: Candle = None,
                   is_open_step: bool = False, _depth: int = 0):
        if _depth > 100:
            print(f"WARN: check_bids recursion depth > 100 at ts={timestamp} price={price} — breaking")
            return
        # price = float(price) if isinstance(price, str) else price
        for bid_order in list(self.bid_orders):
            should_execute, execution_price = self.should_order_execute(
                bid_order, price, is_open_step=is_open_step, candle=candle, live_mode=live_mode)
            if should_execute:
                self.execute_order(bid_order, execution_price, timestamp, candle_index, live_mode)
                # Cascade against the SAME input `price`, not `execution_price`.
                # Symmetric to check_asks: bid.price > price means a touch of `price`
                # crossed multiple bids above; recursing with `execution_price`
                # (= filled bid's limit, strictly above `price`) made the next
                # predicate `bid.price > execution_price` and dropped lower bids
                # that were also crossed.
                self.check_bids(price, timestamp, candle_index, live_mode, candle,
                                _depth=_depth + 1)
                break
            # else:
            #     return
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

    def simulate_candle(self, candle: Candle, prediction: PredictionResult, candle_index: int, live_mode: bool = False, df: pd.DataFrame = None):
        if live_mode:
            candle.open = float(candle.open)
            candle.high = float(candle.high)
            candle.low = float(candle.low)
            candle.close = float(candle.close)
            candle.timestamp = self._normalize_timestamp(candle.timestamp)
        """Simulate trading for a single candle"""
        self.prediction = prediction
        if os.environ.get("DIVERGENCE_TRACE_DIR"):
            self._recent_1s.append({"ts": str(candle.timestamp), "o": float(candle.open),
                                    "h": float(candle.high), "l": float(candle.low),
                                    "c": float(candle.close)})
        # Get current market conditions
        # Create order web only if we don't have any orders
        # Execute orders that are triggered by the candle
        #
        # STEP 0 (always first): bar OPEN price.
        # Marketable limits (BID > open, ASK < open) fill at OPEN price — matches
        # real-world taker behaviour when our resting limit takes liquidity at bar
        # open. Non-marketable limits do not fill here; they wait for low/high.
        # is_open_step=True activates the open-price clamp inside should_order_execute.
        self.check_bids(candle.open, candle.timestamp, candle_index, live_mode, candle, is_open_step=True)
        self.check_asks(candle.open, candle.timestamp, candle_index, live_mode, candle, is_open_step=True)
        self.check_take_profit(candle.open, candle.timestamp, candle_index, prediction, live_mode)
        # v3 (A4): SL also checked at OPEN — a bar gapping through the stop
        # level must fill near the open sample, not at an untraded level later.
        self.check_stoploss(candle.open, candle.timestamp, candle_index, prediction, live_mode)

        # IF OPEN IS HIGHER THAN CLOSE:
        if candle.open >= candle.close:
        # FIRST MOVE FROM OPEN TO HIGH (ASKS)

            self.check_bids(candle.high, candle.timestamp, candle_index, live_mode, candle)
            self.check_asks(candle.high, candle.timestamp, candle_index, live_mode, candle)
            self.check_take_profit(candle.high, candle.timestamp, candle_index, prediction, live_mode)
            self.check_stoploss(candle.high, candle.timestamp, candle_index, prediction, live_mode)

        # SECOND MOVE FROM HIGH TO LOW (BIDS)
            self.check_asks(candle.low, candle.timestamp, candle_index, live_mode, candle)
            self.check_bids(candle.low, candle.timestamp, candle_index, live_mode, candle)
            self.check_take_profit(candle.low, candle.timestamp, candle_index, prediction, live_mode)
            self.check_stoploss(candle.low, candle.timestamp, candle_index, prediction, live_mode)

            # LAST MOVE FROM LOW TO CLOSE
            self.check_bids(candle.close, candle.timestamp, candle_index, live_mode, candle)
            self.check_asks(candle.close, candle.timestamp, candle_index, live_mode, candle)
            self.check_take_profit(candle.close, candle.timestamp, candle_index, prediction, live_mode)
            # v3 (A4): SL checked at every intrabar sample with the SAMPLE price
            # (was: candle.close on all steps) — intrabar breaches no longer
            # slip past, gap fills clamp to the breach sample (see check_stoploss).
            self.check_stoploss(candle.close, candle.timestamp, candle_index, prediction, live_mode)

        elif candle.open <= candle.close:
            # self.check_asks(candle.open, candle.timestamp, candle_index, live_mode)
            # self.check_bids(candle.open, candle.timestamp, candle_index, live_mode)
            # self.check_take_profit(candle.open, candle.timestamp, candle_index, prediction, live_mode)

            self.check_bids(candle.low, candle.timestamp, candle_index, live_mode, candle)
            self.check_asks(candle.low, candle.timestamp, candle_index, live_mode, candle)
            self.check_take_profit(candle.low, candle.timestamp, candle_index, prediction, live_mode)
            self.check_stoploss(candle.low, candle.timestamp, candle_index, prediction, live_mode)

        # SECOND MOVE FROM LOW TO HIGH (ASKS)
            self.check_asks(candle.high, candle.timestamp, candle_index, live_mode, candle)
            self.check_bids(candle.high, candle.timestamp, candle_index, live_mode, candle)
            self.check_take_profit(candle.high, candle.timestamp, candle_index, prediction, live_mode)
            self.check_stoploss(candle.high, candle.timestamp, candle_index, prediction, live_mode)

            # LAST MOVE FROM HIGH TO CLOSE
            self.check_bids(candle.close, candle.timestamp, candle_index, live_mode, candle)
            self.check_asks(candle.close, candle.timestamp, candle_index, live_mode, candle)
            self.check_take_profit(candle.close, candle.timestamp, candle_index, prediction, live_mode)
            # v3 (A4): SL checked at every intrabar sample with the SAMPLE price
            # (was: candle.close on all steps) — see check_stoploss.
            self.check_stoploss(candle.close, candle.timestamp, candle_index, prediction, live_mode)

        #     # FIRST MOVE FROM OPEN TO LOW (BIDS)
        #     # self.check_bids(candle.low, candle.timestamp)
        #     self.check_asks(candle.low, candle.timestamp, candle_index)
        #     # SECOND MOVE FROM LOW TO HIGH (ASKS)
        #     # self.check_asks(candle.high, candle.timestamp)
        #     self.check_bids(candle.high, candle.timestamp, candle_index)
        #     # LAST MOVE FROM HIGH TO CLOSE (BIDS)
        #     # self.check_bids(candle.close, candle.timestamp)
        #     self.check_asks(candle.close, candle.timestamp, candle_index)
        
        # Indicator-driven recalculation each candle (no regime) or on regime change
        # Indicator-only mode: recalc spreads/sizes and rebuild web EVERY candle
        # Skip order placement during BREAKOUT only in regime-mode

        # v3 (A3): intrabar-adverse equity drawdown tracker. O(1) per bar, no
        # per-bar curve growth: an open position is marked at its WORST
        # intrabar price (long -> bar low, short -> bar high; spec by Nikita
        # 2026-06-11), flat -> cash balance. A curve point is appended ONLY
        # when max DD deepens, so open-position drawdown between fills becomes
        # visible to the report/plots at minimal memory cost.
        if self.position.is_flat():
            _eq = self.balance
        else:
            _adverse_px = candle.low if self.position.total_size > 0 else candle.high
            _eq = self.balance + self.position.get_pnl(_adverse_px)
        if _eq > self._eq_peak:
            self._eq_peak = _eq
        elif self._eq_peak > 0:
            _dd = (self._eq_peak - _eq) / self._eq_peak
            if _dd > self._eq_max_dd:
                self._eq_max_dd = _dd
                self.equity_curve.append(_eq)
                self.equity_curve_indices.append(candle_index)

        # Create/refresh order web BEFORE simulating intrabar price path so triggers can fire
        # Check cooldown before creating new orders (prevents cascading stop losses)
        current_time = pd.to_datetime(candle.timestamp, unit='ms') if isinstance(candle.timestamp, (int, float)) else candle.timestamp
        if self._check_cooldown(current_time, prediction):
            # In cooldown - don't create new orders, keep position flat
            self.bid_orders = []
            self.ask_orders = []
            self.last_prediction = prediction
            self._was_in_cooldown = True
            return  # Skip order creation during cooldown
        if getattr(self, '_was_in_cooldown', False):
            # C2 mirror: cooldown ended THIS bar. The cooldown branch above
            # assigned last_prediction, so the `last_prediction != prediction`
            # rebuild gate below would stay closed until the NEXT minute's
            # prediction. Live now rebuilds within seconds of cooldown end —
            # drop the gate so the sim rebuilds on the same bar.
            self._was_in_cooldown = False
            self.last_prediction = None

        if self.last_prediction != prediction:
            # if df is not None:
            #     self.order_web_counter.update_market_indicators(df=df, candle_index=candle_index, prediction=prediction)
            # else:
            #     self.order_web_counter.update_market_indicators(candle_index=candle_index, current_price=prediction.current_price, prediction=prediction)
            if live_mode:
                balance_usd = self.client.get_balance()
                pnl = self.client.position['pnl']
                balance = balance_usd - pnl
            else:
                balance = self.balance
            _div_on = bool(os.environ.get("DIVERGENCE_TRACE_DIR"))
            _div_state_in = self._div_state() if _div_on else None
            _div_existing_bids = self._div_orders(self.bid_orders) if _div_on else None
            _div_existing_asks = self._div_orders(self.ask_orders) if _div_on else None
            if _div_on:
                self.order_web_counter._div_trace_on = True
                self.order_web_counter._trace_sink = {}
            last_trend = self.trend_regime
            bid_orders, ask_orders, self.trend_regime = self.order_web_counter.create_order_web(
                                                                candle_index=candle_index,
                                                                current_price=prediction.current_price,
                                                                current_time=candle.timestamp, 
                                                                last_executed_order=self.last_executed_order,
                                                                position=self.position.total_size,
                                                                balance=balance,
                                                                prediction=prediction,
                                                                bid_orders=self.bid_orders,
                                                                ask_orders=self.ask_orders,
                                                                trend_regime=self.trend_regime)  # No orderbook data in simulation
            # if last_trend != self.trend_regime:
            #     self.close_position_on_trend_change(self.position, candle.close, candle_index, candle.timestamp)

            self._note_regime()
            if _div_on:
                self.order_web_counter._div_trace_on = False
                try:
                    _ts_ms = int(pd.Timestamp(prediction.timestamp).value // 1_000_000)
                except Exception:
                    _ts_ms = None
                _tp = dict(self.order_web_counter.trade_params) if getattr(self.order_web_counter, 'trade_params', None) else {}
                self._div_trace_write({
                    "ts_ms": _ts_ms,
                    "candle_index": int(candle_index) if candle_index is not None else None,
                    "source": "shadow" if live_mode else "local",
                    "state_in": _div_state_in,
                    "state_out": self._div_state(),
                    "trigger_candle_1s": {"ts": str(candle.timestamp), "open": float(candle.open),
                                          "high": float(candle.high), "low": float(candle.low),
                                          "close": float(candle.close)},
                    "recent_1s": list(self._recent_1s),
                    "prediction": self._div_pred_fields(prediction),
                    "df_tails": self._div_df_tails(3, getattr(prediction, "timestamp", None)),
                    "trade_params": {k: (float(v) if isinstance(v, (int, float)) else v) for k, v in _tp.items()},
                    "calc_chain": dict(self.order_web_counter._trace_sink),
                    "grid_bids": self._div_orders(bid_orders),
                    "grid_asks": self._div_orders(ask_orders),
                    "existing_bids_in": _div_existing_bids,
                    "existing_asks_in": _div_existing_asks,
                    "balance_used": float(balance),
                })
            if live_mode:
                # self.print(f"{self.order_web_counter.bb_upper=} {self.order_web_counter.bb_lower=} {self.order_web_counter.bb_middle=} {self.order_web_counter.bb_position=}")
                message = f"\nTimestamp: {prediction.timestamp}\n"
                message += f"Similar counts: {self.order_web_counter.similar_counts}\nFirst bid price: {self.order_web_counter.first_bid_price}\n"
                message += f"First ask price: {self.order_web_counter.first_ask_price}\n"
                message += f"Current price: {prediction.current_price}"
                if self.order_web_counter.trade_params:
                    message += f"\nTrade_params:\nbid_spread: {float(self.order_web_counter.trade_params['bid_spread'])}\nask_spread: {float(self.order_web_counter.trade_params['ask_spread'])}"
                    message += f"\nprofit_spread: {float(self.order_web_counter.trade_params['profit_spread'])}\nbase_size: {float(self.order_web_counter.trade_params['base_size'])}"
                    message += f"\ntrend_strength: {float(self.order_web_counter.trade_params['trend_strength'])}\nmax_position: {float(self.order_web_counter.trade_params['max_position'])}"
                message += f"\nclean_balance: {balance}\nposition: {self.position.total_size}\n\n"
                self.print(message)
                self.print(self.unpack_prediction(prediction))
                # if self.last_executed_order:
                #     self.print(f"{self.last_executed_order.price=}, {self.last_executed_order.size=} {self.last_executed_order.order_side=}")
                # else:
                #     self.print(f"No last executed order")
            # Per-cycle grid dump — debug only (env GRID_DEBUG=1). ~93% of sim
            # log volume when enabled; not needed in normal runs (live or sim).
            if os.getenv('GRID_DEBUG'):
                self.print(f'\n\nNEW ORDER WEB dt:{candle.timestamp} {datetime.datetime.timestamp(candle.timestamp)}')
                for o in ask_orders[:3][::-1]:
                    self.print(f"{o.order_side}|{o.price}|{o.size}|#{o.index}|chng:{o.to_change}|cl.id:{o.client_id}")
                self.print(f"----- CURRENT PRICE: {prediction.current_price} -----")
                for o in bid_orders[:3]:
                    self.print(f"{o.order_side}|{o.price}|{o.size}|#{o.index}|chng:{o.to_change}|cl.id:{o.client_id}")
                # self.print(f"{self.unpack_prediction(self.prediction)}")
            if hasattr(self.order_web_counter, '_debug') and self.order_web_counter._debug:
                self.print(f"[SIM_DBG] create_order_web returned: bids={len(bid_orders)} asks={len(ask_orders)} "
                           f"candle_index={candle_index} ts={candle.timestamp} "
                           f"price={prediction.current_price:.2f} "
                           f"position={self.position.total_size:.6f} balance={balance:.2f}")
            if bid_orders or ask_orders:
                self.bid_orders = bid_orders
                self.ask_orders = ask_orders
            elif abs(self.position.total_size) < self.min_size_treshold:
                self.bid_orders = []
                self.ask_orders = []
        else:
            if hasattr(self.order_web_counter, '_debug') and self.order_web_counter._debug:
                if candle_index % 5000 == 0:
                    self.print(f"[SIM_DBG] candle_index={candle_index} — prediction unchanged, orders not regenerated. "
                               f"bids={len(self.bid_orders)} asks={len(self.ask_orders)}")
        self.last_prediction = prediction
        if not live_mode:
            import os as _os, pandas as _pd
            if _os.environ.get("COMPLIANCE_GRID_TRACE_DIR"):
                try:
                    _ts_ms = int(_pd.Timestamp(prediction.timestamp).value // 1_000_000)
                except Exception:
                    _ts_ms = int(getattr(candle, "timestamp", 0) or 0)
                _grid_trace_write(
                    source="local",
                    ts_ms=_ts_ms,
                    current_price=prediction.current_price,
                    position=float(self.position.total_size),
                    owc=self.order_web_counter,
                    bid_orders=self.bid_orders,
                    ask_orders=self.ask_orders,
                    trend_regime=self.trend_regime,
                    trace_dir=_os.environ.get("COMPLIANCE_GRID_TRACE_DIR"),
                )

    def _note_regime(self):
        """Additive instrumentation: tally True<->False trend_regime flips.
        Called right after every self.trend_regime mutation. Pure counting —
        does not alter any trading logic."""
        if self.trend_regime != self._prev_trend_regime:
            self._trend_regime_transitions += 1
            self._prev_trend_regime = self.trend_regime

    def simulate_single_candle(self, candle: Candle, prediction: PredictionResult = None):
        """
        Live-mode helper: simulate one incoming 1s candle.
        Keeps an internal monotonically increasing index for equity curve / stats.
        """
        if not hasattr(self, "_live_candle_index"):
            self._live_candle_index = 0
        self.simulate_candle(
            candle=candle,
            prediction=prediction,
            candle_index=int(self._live_candle_index),
            live_mode=True,
            df=None,
        )
        self._live_candle_index += 1

    def get_results(self) -> TradingResult:
        """Calculate and return final trading results"""
        
        # For now, use simplified statistics since we don't track individual trades
        # In a real implementation, you'd track each position close as a trade
        
        # Calculate basic statistics based on equity curve
        # pnl = self.position.get_pnl(self.prediction_module.compute_data_df.iloc[-1].close)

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
        # v3 (A3): include per-bar intrabar-adverse DD (fraction units here).
        max_drawdown = max(max_drawdown, self._eq_max_dd)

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
            stop_losses=self.stop_losses,
            take_profits=self.take_profits,
            timeout_closes=self.timeout_closes,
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
            # Build column definitions from prediction_fields
            # 'timestamp' is TEXT, all others are REAL
            col_defs = []
            for field in prediction_fields:
                if field == 'timestamp':
                    col_defs.append('timestamp TEXT')
                else:
                    col_defs.append(f'{field} REAL')
            columns_sql = ',\n                    '.join(col_defs)
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS predictions (
                    ts INTEGER PRIMARY KEY,
                    i INTEGER,
                    {columns_sql}
                )
                """
            )

            conn.execute("CREATE INDEX IF NOT EXISTS idx_predictions_i ON predictions(i)")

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
        method = f"""
            INSERT OR REPLACE INTO predictions(
                ts, i, {', '.join(prediction_fields)}
            ) VALUES(?, ?, {', '.join(['?'] * len(prediction_fields))})
            """
        conn.executemany(
            method,
            rows
        )
        conn.commit()

    def existing_indicator_keys(self) -> set:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute("SELECT ts FROM indicators")
            return {int(r[0]) for r in cur.fetchall()}

    def get_prediction_by_ts(self, ts_ms: int, conn: sqlite3.Connection) -> Optional[PredictionResult]:
        cur = conn.execute(
            f"SELECT {', '.join(prediction_fields)} FROM predictions WHERE ts=?",
            (int(ts_ms),)
        )
        row = cur.fetchone()
        if not row:
            return None
        return PredictionResult(**dict(zip(prediction_fields, row)))
        # ts_parsed = pd.to_datetime(ts) if ts else None
        # return PredictionResult(
        #     volatility_score=float(vol) if vol is not None else 0.0,
        #     trend_strength=float(trend) if trend is not None else 0.0,
        #     timestamp=ts_parsed,
        #     resistance=res,
        #     support=sup,
        #     bb_upper=bb_u,
        #     bb_lower=bb_l,
        #     atr_upper=atr_u,
        #     atr_lower=atr_l,
        #     extreme_low=extreme_low,
        #     extreme_high=extreme_high,
        #     atr_long=atr_long,
        #     bb_upper_long=bb_upper_long,
        #     bb_lower_long=bb_lower_long,
        #     start_price=start_price
        # )

def _ranges_from_sorted_list(sorted_list):
    if not sorted_list:
        return []
    ranges_local = []
    start = prev = sorted_list[0]
    for x in sorted_list[1:]:
        if x == prev + 1:
            prev = x
            continue
        ranges_local.append((int(start), int(prev + 1)))
        start = prev = x
    ranges_local.append((int(start), int(prev + 1)))
    return ranges_local

def compute_predictions(to_compute: list[int], 
                        idx_to_ts: dict[int, int], 
                        cache_db: PredictionCacheDB, 
                        cache_db_path: str, 
                        meta: dict, 
                        lookback_size: int,
                        compute_data_df: pd.DataFrame, 
                        prediction_module: PredictionModule):
    """
    Compute predictions using real trading model simulation:
    - Process candles sequentially (one at a time)
    - Append each candle, cut to lookback_size daily
    - Compute indicators and extremes only on past data
    - This matches live mode behavior exactly
    """
    print(f"Computing {len(to_compute)} predictions using real trading model simulation")
    timeframe = int(config['SETTINGS']['SHORT_TIMEFRAME'])
    # Ensure compute_data_df index is datetime
    if not isinstance(compute_data_df['short'].index, pd.DatetimeIndex):
        compute_data_df['short'].index = pd.to_datetime(compute_data_df['short'].index)
    
    to_compute.sort()
    
    # Split into independent chunks for multiprocessing
    # Each chunk processes its own sequence independently
    sim_procs = os.cpu_count()
    chunk_size = max(1, len(to_compute) // sim_procs)
    chunks = []
    for i in range(0, len(to_compute), chunk_size):
        chunk_indices = to_compute[i:i + chunk_size]
        if chunk_indices:
            chunks.append(chunk_indices)
    
    print(f"Split into {len(chunks)} independent chunks for parallel processing (chunk size: {chunk_size})")
    
    is_linux = platform.system() == 'Linux'
    if is_linux:
        try:
            mp.set_start_method('fork', force=True)
        except RuntimeError:
            pass
    
    # Process sequentially (multiprocessing doesn't help with sequential processing)
    # Each prediction depends on the previous state, so we can't parallelize easily
    # However, we can still process in chunks for better progress tracking
    print("Processing predictions by day (compute indicators once per day, then predict each candle)...")
    
    # Group indices by day for batch processing
    indices_by_date = {}
    for abs_idx in to_compute:
        ts = compute_data_df['short'].index[abs_idx]
        date = ts.date()
        if date not in indices_by_date:
            indices_by_date[date] = []
        indices_by_date[date].append(abs_idx)
    
    # Sort dates
    sorted_dates = sorted(indices_by_date.keys())
    print(f"Processing {len(sorted_dates)} days with {len(to_compute)} total predictions")
    
    results = []
    total_saved = 0
    total_processed = 0
    
    # Process each day
    with sqlite3.connect(cache_db_path) as conn:
        for day_num, current_date in enumerate(sorted_dates):
            day_indices = sorted(indices_by_date[current_date])
            print(f"  Day {day_num + 1}/{len(sorted_dates)} ({current_date}): {len(day_indices)} predictions")
            
            first_day_idx = day_indices[0]
            if first_day_idx < lookback_size + 1:
                print(f"    Skipping day {current_date}: Not enough historical data ({first_day_idx} < {lookback_size} candles)")
                continue
            last_day_idx = day_indices[-1]
            first_day_ts = compute_data_df['short'].index[first_day_idx]
            last_day_ts = compute_data_df['short'].index[last_day_idx]
            
            # Mask dataset for extremes calculation: UPPER BOUND ONLY.
            # MarketExtremesCalculator.fetch_and_calculate_extremes →
            # _calculate_all_extremes:73-78 internally does
            # `iloc[-data_timespan_candles:]` per-TF, where
            # data_timespan_candles is per-TF from core/enums.data_timespan
            # (7d short, 21d medium, 30d long, 45d global). Previously this
            # block lower-bounded the slice to `[first_day_idx - lookback_size]`
            # = 25 days uniformly across all TFs — that's only 150 bars on
            # global TF, but the calc expects 270 (45 days). Double-trim
            # starved long/global TFs of bars the calc needed, producing
            # different percentile baselines from prod (which gives the calc
            # the full bootstrap snapshot and lets it pick the right per-TF
            # window). Removing the lower bound here aligns local-sim
            # extremes window with prod's per-TF window. Per-day refresh
            # policy preserved — extremes are still recomputed each iteration
            # of the outer day loop.
            # Lower-bound the extremes window so per-day cost is CONSTANT, not
            # growing with the day. fetch_and_calculate_extremes uses only
            # iloc[-data_timespan:] per-TF (max = global 45d), and the recursive
            # indicators converge well within ~46d (proven: prod's ~46d loaded
            # window matches the full-history extremes). 60d covers the 45d data
            # window plus warm-up margin, so extremes VALUES are unchanged while
            # the build stays linear instead of O(N^2). (Regression: badc71e
            # dropped the lower bound entirely, so extremes_data and
            # _add_technical_indicators on it grew O(day) over a multi-year build.)
            _ext_lower_ts = first_day_ts - pd.Timedelta(days=60)
            extremes_data = {}
            for frame in compute_data_df.keys():
                mask = (compute_data_df[frame].index >= _ext_lower_ts) & (compute_data_df[frame].index <= first_day_ts)
                extremes_data[frame] = compute_data_df[frame][mask].copy()
            # print(f"    Extremes data: {len(extremes_data['short'])=} candles")
            # print(f"    Extremes data: {len(extremes_data['medium'])=} candles")
            # print(f"    Extremes data: {len(extremes_data['long'])=} candles")
            # print(f"    Extremes data: {len(extremes_data['global'])=} candles")
            # Compute indicators on extremes_data first (extremes calculation needs indicators)
            extremes_pm = PredictionModule(compute_data_df=extremes_data, tests=True, extremes_calculator=None)
            for frame in extremes_pm.compute_data_df.keys():
                extremes_pm.compute_data_df[frame] = extremes_pm._add_technical_indicators(
                    extremes_pm.compute_data_df[frame].copy(), frame
                )
            # print(f"    Extremes data after indicators: {len(extremes_pm.compute_data_df['short'])=} candles")
            # print(f"    Extremes data after indicators: {len(extremes_pm.compute_data_df['medium'])=} candles")
            # print(f"    Extremes data after indicators: {len(extremes_pm.compute_data_df['long'])=} candles")
            # print(f"    Extremes data after indicators: {len(extremes_pm.compute_data_df['global'])=} candles")
            # Calculate extremes on this dataset (now with indicators)
            extremes_calc = MarketExtremesCalculator()
            extremes = extremes_calc.fetch_and_calculate_extremes(extremes_pm.compute_data_df)
            # Diagnostic: dump extremes (same gate as prediction_module.py)
            _dump_path = os.environ.get('EXTREMES_DUMP_PATH')
            if _dump_path and extremes is not None and day_num == 0:
                try:
                    os.makedirs(os.path.dirname(_dump_path) or '.', exist_ok=True)
                    with open(_dump_path, 'w') as _f:
                        json.dump(extremes, _f, indent=2, default=float)
                    print(f"[EXTREMES_DUMP] sim: wrote {len(extremes)} groups to {_dump_path}")
                except Exception as _e:
                    print(f"[EXTREMES_DUMP] sim: failed: {_e!r}")


            # Mask dataset for indicators and predictions: from (first_day_idx - lookback_size) to last_day_idx
            indicators_start_idx = max(0, first_day_idx - lookback_size)
            indicators_start_ts = compute_data_df['short'].index[indicators_start_idx]
            indicators_end_ts = last_day_ts
            
            # Mask dataset for indicators and predictions
            day_data = {}
            for frame in compute_data_df.keys():
                mask = (compute_data_df[frame].index >= indicators_start_ts) & (compute_data_df[frame].index <= indicators_end_ts)
                day_data[frame] = compute_data_df[frame][mask].copy()
            
            # Create prediction module with day's data
            pm = PredictionModule(compute_data_df=day_data, tests=True, extremes_calculator=extremes_calc)
            # Set extremes (required for predictions)
            pm.extremes_calculator.extremes = extremes
            
            # Compute indicators once for the entire day's data
            for frame in pm.compute_data_df.keys():
                pm.compute_data_df[frame] = pm._add_technical_indicators(
                    pm.compute_data_df[frame].copy(), frame
                )
            
            # Map absolute indices to relative indices in pm.compute_data_df
            abs_to_rel_idx = {}
            for abs_idx in day_indices:
                ts = compute_data_df['short'].index[abs_idx]
                if ts in pm.compute_data_df['short'].index:
                    rel_idx = pm.compute_data_df['short'].index.get_loc(ts)
                    abs_to_rel_idx[abs_idx] = rel_idx
            
            # Make predictions for each candle in this day
            for abs_idx in day_indices:
                ts_ms = idx_to_ts.get(abs_idx)
                if ts_ms is None:
                    continue
                
                rel_idx = abs_to_rel_idx.get(abs_idx)
                if rel_idx is None or rel_idx < pm.lookback_size:
                    continue
                
                pr = pm._predict_single_candle(rel_idx)
                if pr is not None:
                    # Build DB row
                    values = []
                    for field in prediction_fields:
                        v = getattr(pr, field, None)
                        if field == 'timestamp' and v is not None:
                            try:
                                v = pd.Timestamp(v).isoformat()
                            except Exception:
                                v = str(v)
                        elif isinstance(v, np.generic):
                            v = v.item()
                        values.append(v)
                    results.append((int(ts_ms), int(abs_idx), *values))
                    total_processed += 1
            # Save in batches
            if len(results) >= 1000:
                cache_db.insert_predictions(results, conn)
                total_saved += len(results)
                print(f"    Saved {len(results)} predictions (total: {total_saved})")
                results = []
            
            print(f"    Processed {len(day_indices)} predictions for {current_date}")
        # Save remaining results
        if results:
            cache_db.insert_predictions(results, conn)
            total_saved += len(results)
            print(f"  Saved final {len(results)} predictions")
        
        print(f"Total saved: {total_saved} predictions")
    
    # Save meta and report
    cache_db.write_meta(meta)
    total = cache_db.count_predictions()
    print(f"Saved/updated {total} predictions to {cache_db_path}")
    telegram.send_message(f"Saved/updated {total} predictions to {cache_db_path}", TG_Groups.MainGroup)

      
def get_cache_db_path() -> tuple[str, str]:
    timeframe_short = int(config['SETTINGS']['SHORT_TIMEFRAME'])
    timeframe_medium = int(config['SETTINGS']['MEDIUM_TIMEFRAME'])
    timeframe_long = int(config['SETTINGS']['LONG_TIMEFRAME'])
    timeframe_global = int(config['SETTINGS']['GLOBAL_TIMEFRAME'])
    tf_label = f"{timeframe_short}-{timeframe_medium}-{timeframe_long}-{timeframe_global}"
    # Cache name independent of source file, keyed by timeframe only.
    # Optional PREDICTION_CACHE_SUFFIX env-var lets isolated test runs use a
    # separate physical .db file without touching the production cache
    # (e.g. when switching candle source from Binance to OKX, or to avoid
    # sqlite single-writer contention across parallel workers). Empty by
    # default → production path preserved bit-identical.
    suffix = os.environ.get("PREDICTION_CACHE_SUFFIX", "")
    cache_name = f"pred_cache_{config['SETTINGS']['COIN']}_{tf_label}{suffix}"
    cache_db_path = f"{cache_name}.db"
    return cache_db_path, tf_label

def get_lookback_size_candles() -> int:
    windows = indicators_windows.copy()
    global_w = windows['global']
    global_timeframe = int(config['SETTINGS']['GLOBAL_TIMEFRAME'])
    short_timeframe = int(config['SETTINGS']['SHORT_TIMEFRAME'])
    lookback_size = (global_w * 5) * global_timeframe / short_timeframe
    return int(lookback_size)

def build_sim_candles(historical_data: pd.DataFrame, lite_mode: bool) -> list[Candle]:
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
                float(row.get('volume_coin', 0.0)),
                float(row.get('volume_usd', 0.0)),
            ]))
    return sim_candles

def check_if_cache_is_valid(cache_db: PredictionCacheDB, 
                            cache_db_path: str,
                            tf_label: str) -> dict:
    meta = {'tf_label': tf_label}
    existing_meta = cache_db.read_meta()
    valid = str(existing_meta.get('tf_label')) == str(meta['tf_label']) if existing_meta else False
    if valid:
        existing_count = cache_db.count_predictions()
        print(f"Existing cache contains {existing_count} predictions in {cache_db_path}")
    else:
        cache_db.write_meta(meta)
    return meta

def simulate_market_making(historical_data: pd.DataFrame, 
                          compute_data: dict[str, pd.DataFrame],
                          start_balance: float = 1000,
                          lite_mode: bool = True,
                          start_position: float = 0.0,
                          start_pos_price: float = 0.0,
                          last_executed_order: Order = None,
                          source_name: str = None) -> TradingResult:
    """Run the complete market making simulation"""
    # ensure minimal memory usage for simulation dataframe
    # Ensure datetime index

    lookback_size = get_lookback_size_candles()
    total_rows = len(historical_data)
    print(f"len_df={total_rows}")
    # Derive indicator windows from config (mirror PredictionModule)
    # Build Candle list only when not in lite mode (heavy memory)
    print(f"Candles added")
    simulator = MarketMakingSimulator(
        start_balance=start_balance,
        exchange_fee_maker=float(config['SETTINGS']['FEE_MAKER']) * (1 - float(config['SETTINGS']['FEE_DISCOUNT'])),
        exchange_fee_taker=float(config['SETTINGS']['FEE_TAKER']) * (1 - float(config['SETTINGS']['FEE_DISCOUNT'])),
        lite_mode=lite_mode,
        lookback_override=lookback_size,
        start_position=start_position,
        start_pos_price=start_pos_price,
        last_executed_order=last_executed_order
    )
    print(f"Simulator initialized")
    prediction_module = simulator.prediction_module
    # Make per-timeframe OHLCV DataFrames accessible to strategies that need raw
    # OHLC windows (FFTStrategy, etc.). Strategies which only consume PredictionResult
    # fields (POC, Classic, EMA grid) will simply ignore this. Lite-mode StubPM gets
    # the same attribute via dynamic assignment — safe in Python.
    try:
        prediction_module.compute_data_df = compute_data
    except Exception as _e:
        print(f"WARN: could not attach compute_data to prediction_module: {_e}")
    # Cap BLAS/NumPy thread usage inside each process to avoid oversubscription
    for _var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ.setdefault(_var, "1")
    # Expose prediction module to forked children so they reuse parent's memory pages
    # Build cache filename for precomputed predictions based on data source and settings
    cache_db_path, tf_label = get_cache_db_path()
    print(f"cache_db_path='{cache_db_path}'")
    slice_size = int(1440 / int(config['SETTINGS']['SHORT_TIMEFRAME']))
    # Initialize SQLite prediction cache
    cache_db = PredictionCacheDB(cache_db_path)
    # Validate existing cache metadata if present
    meta = check_if_cache_is_valid(cache_db, cache_db_path, tf_label)
    try:
        have = cache_db.existing_keys()
    except Exception:
        have = set()
    # Build map index->timestamp ms for keying
    # Determine which indices are missing in the DB to compute only those
    total_rows_compute = len(compute_data['short'])
    idx_to_ts = {}
    indices = list(range(lookback_size + 1, total_rows_compute))
    for i in indices:
        ts = compute_data['short'].index[i]
        ts_ms = int(pd.Timestamp(ts).value // 1_000_000)
        idx_to_ts[i] = ts_ms
    to_compute = [i for i in indices if idx_to_ts[i] not in have]
    if not to_compute:
        print(f"All {len(indices)} predictions already cached in {cache_db_path}")
    else:
        compute_predictions(to_compute, 
                            idx_to_ts, 
                            cache_db, 
                            cache_db_path, 
                            meta, 
                            lookback_size,
                            compute_data,
                            prediction_module)
    # Run simulation on historical data (always 1s timeframe)
    return run_simulation(simulator, 
                        historical_data, 
                        total_rows, 
                        lookback_size, 
                        cache_db_path, 
                        cache_db,
                        source_name=source_name)

def run_simulation(simulator: MarketMakingSimulator, 
                   historical_data: pd.DataFrame, 
                   total_rows: int,
                   lookback_size: int,
                   cache_db_path: str,
                   cache_db: PredictionCacheDB,
                   source_name: str = None,
                   ) -> None:
    """
    Run market making simulation
    
    Args:
        use_optimized: If True, use optimized batch loading (10-50x faster)
                      Set to False to use original version for debugging
    """
    tot_len = total_rows
    percents = []
    last_prediction = None
    with sqlite3.connect(cache_db_path) as conn:
        for i in range(total_rows):
            percent = (i / tot_len * 100) // 1 if i > 0 else 0
            if percent not in percents:
                percents.append(percent)
                print(f"Progress: {percent}%")
                print(f"Stop Losses: {simulator.stop_losses['i']} Volume: ${simulator.stop_losses['volume']:,.2f} PnL: ${simulator.stop_losses['pnl']:,.2f}")
                print(f"Take Profits: {simulator.take_profits['i']} Volume: ${simulator.take_profits['volume']:,.2f} PnL: ${simulator.take_profits['pnl']:,.2f}")
                print(f"Timeout Closes: {simulator.timeout_closes['i']} Volume: ${simulator.timeout_closes['volume']:,.2f} PnL: ${simulator.timeout_closes['pnl']:,.2f}")
                print(f"Trend Limit Orders: {simulator.trend_limit['i']} Volume: ${simulator.trend_limit['volume']:,.2f} PnL: ${simulator.trend_limit['pnl']:,.2f}")
                print(f"Trend Trigger Close: {simulator.trend_trigger_close['i']} Volume: ${simulator.trend_trigger_close['volume']:,.2f} PnL: ${simulator.trend_trigger_close['pnl']:,.2f}")
                print(f"Trend Trigger Open: {simulator.trend_trigger_open['i']} Volume: ${simulator.trend_trigger_open['volume']:,.2f} PnL: ${simulator.trend_trigger_open['pnl']:,.2f}")
                print(f"Limit Orders: {simulator.limit_orders['i']} Volume: ${simulator.limit_orders['volume']:,.2f} PnL: ${simulator.limit_orders['pnl']:,.2f}")
                print(f"Fees: ${simulator.fees:,.2f}")
            ts = historical_data.index[i]
            ts_ms = int(pd.Timestamp(ts).value // 1_000_000)
            # TIME ALIGNMENT: apply the prediction of the LAST CLOSED short
            # candle, not the current (still-forming) minute's. The live bot
            # computes prediction[M] only when candle M closes and applies it
            # during M+1. Looking up by the raw 1s ts activated prediction[M]
            # from M's OPEN — one SHORT_TIMEFRAME early (lookahead) and ~1 candle
            # ahead of prod, which shifted every fill and cascaded into full
            # divergence. Lag the lookup by one SHORT_TIMEFRAME so fills are
            # checked against the same 1s window the live bot used.
            _short_ms = int(config['SETTINGS']['SHORT_TIMEFRAME']) * 60_000
            _active_ts_ms = (ts_ms // _short_ms) * _short_ms - _short_ms
            prediction = cache_db.get_prediction_by_ts(_active_ts_ms, conn)
            if prediction is None:
                prediction = last_prediction
                if last_prediction is None:
                    continue
            last_prediction = prediction
            row = historical_data.iloc[i]
            candle = Candle([
                historical_data.index[i],
                float(row['open']),
                float(row['high']),
                float(row['low']),
                float(row['close']),
                float(row.get('volume_coin', 0.0)),
                float(row.get('volume_usd', 0.0)),
            ])
            simulator.simulate_candle(candle, prediction, i)

    # Plot performance visualization
    # Finalize with last close from historical data
    pnl = simulator.position.get_pnl(float(historical_data['close'].iloc[-1]))
    simulator.balance = simulator.balance + pnl
    # Additive instrumentation: total True<->False trend_regime flips over the
    # whole run (proxy for grid cancel/rebuild / placement-module load).
    print(f"TREND_REGIME_TRANSITIONS={simulator._trend_regime_transitions}")

    # Create folder structure: ./trading_performances/{clean_name}/
    # source_name often arrives as 'historical_1m/1m_BTC_3y_binance.csv' — the
    # naive replace('historical_', '').replace('.csv','') leaves a slash inside
    # clean_name (e.g. '1m/1m_BTC_3y_binance'), which then gets baked into the
    # PDF filename → PdfPages tries to open a non-existent nested directory.
    # Use basename+splitext so clean_name is always a single path segment.
    if source_name:
        clean_name = os.path.splitext(os.path.basename(source_name))[0]
    else:
        clean_name = 'unknown_source'

    output_dir = os.path.join('trading_performances', clean_name)
    os.makedirs(output_dir, exist_ok=True)
    timestamp_now = int(time.time())
    # One report file with two pages (PDF): performance + monthly returns
    report_path = os.path.join(output_dir, f"{clean_name}_report_{timestamp_now}.pdf")
    # Defensive: ensure the parent dir exists even if a future caller passes
    # a path-like clean_name. Cheap, idempotent.
    os.makedirs(os.path.dirname(report_path), exist_ok=True)
    with PdfPages(report_path) as pdf:
        fig1 = simulator.plot_performance(save_path=None, historical_data=historical_data, return_fig=True)
        if fig1 is not None:
            pdf.savefig(fig1)
            plt.close(fig1)
        fig2 = simulator.plot_monthly_returns(save_path=None, historical_data=historical_data, return_fig=True)
        if fig2 is not None:
            pdf.savefig(fig2)
            plt.close(fig2)
        fig3 = simulator.plot_order_type_performance(save_path=None, historical_data=historical_data, return_fig=True)
        if fig3 is not None:
            pdf.savefig(fig3)
            plt.close(fig3)
        fig4 = simulator.plot_hold_time_statistics(save_path=None, return_fig=True)
        if fig4 is not None:
            pdf.savefig(fig4)
            plt.close(fig4)
    print(f"Report saved to: {report_path}")
    
    # Export monthly returns JSON for combine_performances.py
    monthly_data = simulator.get_monthly_returns_data(historical_data)
    if monthly_data:
        json_path = os.path.join(output_dir, "monthly_returns.json")
        with open(json_path, "w") as f:
            json.dump(monthly_data, f, indent=2)
        print(f"Monthly returns exported to: {json_path}")
    
    # Display breakout statistics
    # simulator.print_breakout_statistics()

    # Diag B: inventory distribution + Phase 2 suppress-fire counters.
    # Strategies (ClassicStrategy etc) wrap OrderWebCounter as ._owc.
    owc = getattr(simulator.order_web_counter, '_owc', simulator.order_web_counter)
    inv = getattr(owc, '_inventory_samples', [])
    if inv:
        arr = np.array(inv)
        cap = getattr(owc, 'max_inventory_ratio', None)
        print("\n=== Inventory distribution ===")
        print(f"  samples:  {len(arr)} (1:10 downsampled)")
        print(f"  mean:     {arr.mean():.4f}")
        print(f"  median:   {np.median(arr):.4f}")
        print(f"  p95:      {np.percentile(arr, 95):.4f}")
        print(f"  p99:      {np.percentile(arr, 99):.4f}")
        print(f"  max:      {arr.max():.4f}")
        print(f"  cap (MAX_INVENTORY_RATIO): {cap}")
        if cap is not None:
            print(f"  fraction at-or-above cap: {(arr >= cap).mean():.6f}")
    bid_fires = getattr(owc, '_suppress_bid_fires', 0)
    ask_fires = getattr(owc, '_suppress_ask_fires', 0)
    total_fires = getattr(owc, '_suppress_fires', 0)
    print(f"  suppress_bid_fires: {bid_fires}")
    print(f"  suppress_ask_fires: {ask_fires}")
    print(f"  total suppress fires: {total_fires}")

    lvl = getattr(simulator, 'limit_fills_by_level', {}) or {}
    if lvl:
        total = sum(lvl.values())
        print("\n=== Limit fills by web level ===")
        for idx in sorted(lvl):
            n = lvl[idx]
            print(f"  level {idx:>2}: {n:>6} ({n/total:.1%})")
        print(f"  total fills: {total}")

    return simulator.get_results()

def build_dataframe_from_csv_source(compute_source_name: str) -> dict[str, pd.DataFrame]:
    compute_data = pd.read_csv(compute_source_name, index_col=0, parse_dates=True)
    if not isinstance(compute_data.index, pd.DatetimeIndex):
        compute_data.index = pd.to_datetime(compute_data.index)
    # Remove duplicate timestamps (keep last occurrence) before processing
    duplicates = compute_data.index.duplicated().sum()
    if duplicates > 0:
        print(f"WARNING: Found {duplicates} duplicate timestamps in compute_data, removing (keeping last)")
        compute_data = compute_data[~compute_data.index.duplicated(keep='last')]
        compute_data = compute_data.sort_index()
        # Rewrite the file with fixed data
        compute_data.to_csv(compute_source_name, index=True)
        print(f"Fixed data saved back to: {compute_source_name}")
    return compute_data

if __name__ == "__main__":
    # Load historical data
    # compute_source_name = 'historical_3m_BTC_4y_composed.csv'
    # source_name = 'historical_1s_BTC_2021-2023.csv'
    # source_name = 'historical_1s_BTC_2023-2026.csv'

    # compute_source_name = 'historical_1m_BTC_binance_2022-2023.csv'
    # source_name = 'historical_1s_BTC_binance_2022-2023.csv'
    # compute_source_name = 'historical_1m_BTC_420d.csv'
    # source_name = 'historical_1s_BTC_binance_2023-2024.csv'
    # 
    historical_data = build_dataframe_from_csv_source(config['SETTINGS']['SEC_CANDLES'])
    
    short_timeframe_minutes = int(config['SETTINGS']['SHORT_TIMEFRAME'])
    compute_data = build_dataframe_from_csv_source(config['SETTINGS']['COMPUTE_CANDLES'])
    compute_data = build_timeframe_ohlcv_dataframes_from_short_timeframe(
        short_timeframe_ohlcv=compute_data,
        short_timeframe_minutes=short_timeframe_minutes,
        timeframe_minutes_by_group_name={
        'short': short_timeframe_minutes,
        'medium': int(config['SETTINGS']['MEDIUM_TIMEFRAME']),
        'long': int(config['SETTINGS']['LONG_TIMEFRAME']),
        'global': int(config['SETTINGS']['GLOBAL_TIMEFRAME']),
    },
    )
    print(f"{len(compute_data['short'])=}")
    print(f"{compute_data['short'].tail()=}")
    print(f"{len(compute_data['medium'])=}")
    print(f"{compute_data['medium'].tail()=}")
    print(f"{len(compute_data['long'])=}")
    print(f"{compute_data['long'].tail()=}")
    print(f"{len(compute_data['global'])=}")
    print(f"{compute_data['global'].tail()=}")

    print(f"==CONFIG==")
    for key, value in config['SETTINGS'].items():
        print(f"    {key}: {value}")
    # Run simulation
    last_executed_order = Order(order_side=OrderType.ASK, 
                                order_subtype="limit", 
                                price=73682.9, 
                                size=-0.0016)

    # last_executed_order = None
    results = simulate_market_making(historical_data=historical_data, 
                                    compute_data=compute_data, 
                                    start_balance=100000,
                                    lite_mode=False,
                                    start_position=0, #-0.0697,
                                    start_pos_price=0, #99833.25,
                                    last_executed_order=last_executed_order, #last_executed_order,
                                    source_name=config['SETTINGS']['SEC_CANDLES'])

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
    print(f"Timeout Closes: {results.timeout_closes['i']} Volume: ${results.timeout_closes['volume']:,.2f} PnL: ${results.timeout_closes['pnl']:,.2f}")
    # EXPERIMENT observability (env-gated A/B; print-only, no effect on sim). Not for commit.
    _w, _l = results.winning_trades, results.losing_trades
    _pf = abs(results.avg_win * _w / (results.avg_loss * _l)) if (_l and results.avg_loss) else 0.0
    print("EXP_JSON=" + json.dumps({
        "hold_min": float(os.environ.get('TRIGGER_OPEN_MAX_HOLD_MIN', 0)),
        "total_return_pct": (results.final_balance - (results.final_balance - results.total_pnl)) / (results.final_balance - results.total_pnl) * 100,
        "final_balance": results.final_balance,
        "total_pnl": results.total_pnl,
        "max_drawdown_pct": results.max_drawdown * 100,
        "win_rate_pct": results.win_rate * 100,
        "winning_trades": _w, "losing_trades": _l,
        "profit_factor": _pf,
        "stop_losses": results.stop_losses,
        "take_profits": results.take_profits,
        "timeout_closes": results.timeout_closes,
    }))
