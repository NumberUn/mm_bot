from dataclasses import dataclass
import pandas as pd
import numpy as np
from clients.okx import OKXClient
from prediction_module import PredictionModule
from core.enums import OrderType, Candle, Order, OrderStatus, PredictionResult, indicators_windows
from order_web_counter import OrderWebCounter
from strategies import create_strategy
import threading
import traceback
import json

import configparser
import sys
import asyncio
import inspect
import datetime
import time
import signal
import atexit
from core.wrappers import try_exc_async, try_exc_regular
import sqlite3
import os
from core.telegram import Telegram, TG_Groups
from database import Database
from market_extremes_calculator import MarketExtremesCalculator
from core.timeframe_candles import build_timeframe_ohlcv_dataframes_from_short_timeframe
from math import isfinite
from prediction_cache import PredictionCacheManager
# Use the FRESH multi-TF PredictionCacheDB defined inside trade_simulator
# (schema auto-built from core.enums.prediction_fields — 67 columns, all
# TF-suffixed: volatility_score_short/medium/long/global, etc.). The legacy
# class in prediction_cache.py is single-TF (17 columns, scalar names) and
# does NOT match current PredictionResult — keeping its import would silently
# create a wrong-schema .db on first live run.
from trade_simulator import MarketMakingSimulator, PredictionCacheDB
from core.enums import prediction_fields
import fcntl
import subprocess
from core.enums import timeframes, data_timespan
from core.grid_trace import write_short_grid as _grid_trace_write


config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']

class MMBot:
    def __init__(self):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.telegram = Telegram()
        # Expose the [SETTINGS] block as self.settings so methods (run_modules,
        # OKX watchdog) can read it without relying on the module-level global.
        # The module-level `settings = config['SETTINGS']` (line 36) is kept for
        # legacy code paths that read it directly.
        self.settings = settings
        # Watchdog flag in clients/okx.py:_watch_closed_candles_freshness checks
        # this to skip its check during a soft-reload. Initialised False;
        # set to True only inside the (currently disabled) soft-reload codepath.
        self._soft_reload_in_progress = False
        self.debug = False
        self.bid_orders = []
        self.ask_orders = []
        # Exchange switch: settings['EXCHANGE'] selects the client (default okx).
        # HyperliquidClient mirrors OKXClient's interface — see HYPERLIQUID_CLIENT_PLAN.md.
        # Imported lazily so the okx path never pulls Hyperliquid-only deps
        # (eth_account/eth_utils/msgpack), which aren't installed on prod.
        _exchange = str(settings.get('EXCHANGE', 'okx')).strip().lower()
        if _exchange in ('hyperliquid', 'hl'):
            from clients.hyperliquid import HyperliquidClient
            self.client = HyperliquidClient(config['HYPERLIQUID'], settings, self)
        else:
            self.client = OKXClient(config['OKX'], settings, self)
        self.min_size = self.client.get_min_size()
        self.running = True
        self.take_profit_multiplier = float(settings['TAKE_PROFIT_MULTIPLIER'])
        self.stop_loss_multiplier = float(settings['STOP_LOSS_MULTIPLIER'])
        self.stop_loss_min_pos = float(settings['STOP_LOSS_MIN_POS'])
        self.take_profit_min_pos = float(settings['TAKE_PROFIT_MIN_POS'])
        # Position no-change timeout in minutes (0 = disabled)
        self.position_no_change_timeout = float(settings.get('POSITION_NO_CHANGE_TIMEOUT', 0))
        self.min_size_treshold = self.min_size * float(settings['MIN_SIZE_TRESHOLD'])
        self.leverage = float(settings['LEVERAGE'])
            # Order web counter (shared logic with simulator
        self.last_sent_order = None
            # Last executed order for web anchoring
        self.last_executed_order = self.get_last_order()
        self.batch_orders_response = dict()
        if self.last_executed_order:
            self.print(f"""Last executed order: 
                            {self.last_executed_order.order_side} 
                            {self.last_executed_order.price} 
                            {self.last_executed_order.size} 
                            {self.last_executed_order.client_id}
                            {self.last_executed_order.order_id}""")
            self.print(f"Order subtype: {self.last_executed_order.order_subtype}")

        self.take_profit_order = {'client_id': None, 'price': None, 'size': None, 'side': None}
        self.stop_loss_order = {'client_id': None, 'price': None, 'size': None, 'side': None}
        self.sent_orders_exp_px = {}
        # Old algo client_ids whose place failed and got regenerated — cancelled
        # AFTER the new grid is placed, so a stale (possibly resting) duplicate
        # under the old id doesn't linger. Flushed at the end of manage_orders.
        self._stale_algo_cancel_ids = []
        # In-flight guard (size-forensics root 1, 2026-06-12): manage cycles
        # run on several event loops/threads (candle flow + WS fill rebuilds);
        # on a regime flip two cycles both passed `not o.placed` before either
        # POST landed -> double algo placement with one algoClOrdId (OKX
        # accepted both). Set+lock makes check-and-claim atomic across threads.
        self._algo_inflight = set()
        self._algo_inflight_lock = threading.Lock()
        # ASYNC_ALGO_PLACEMENT=1 arms the trigger-algo entry ladder CONCURRENTLY
        # (asyncio.gather) instead of one sync REST per order. Stress test
        # 2026-06-22 (prod): 10 concurrent ~70ms vs ~600ms sequential, no
        # rate-limit. Default 0 = legacy sequential (reversible). I/O is
        # concurrent; response/state processing stays sequential on the loop.
        self.async_algo_placement = int(settings.get('ASYNC_ALGO_PLACEMENT', 0))
        self.trend_regime = False
        self.prediction = None
        self.prediction_native = None
        self.ready = False
        self.historical_short_df: pd.DataFrame | None = None
        self.historical_df: dict[str, pd.DataFrame] | None = None
        
        # Stop loss cooldown settings (prevents cascading stop losses during flash crashes)
        self.cooldown_min_seconds = 180  # 3 minutes minimum cooldown
        self.cooldown_max_seconds = 600  # 10 minutes maximum cooldown
        self.cooldown_volatility_threshold = 2.0  # Wait until ATR < 2x normal
        self.cooldown_until: pd.Timestamp | None = None  # Timestamp when cooldown ends
        self.cooldown_base_atr: float | None = None  # ATR at time of stop loss for comparison
        self.in_cooldown = False
        self.slippage = float(settings['SLIPPAGE'])

    # =========================================================================
    # HISTORICAL CANDLES CSV MANAGEMENT (2-week rolling window)
    # =========================================================================
  
    def _historical_csv_path(self) -> str:
        """Get path to historical candles CSV file."""
        coin = settings['COIN']
        timeframe = settings['SHORT_TIMEFRAME']
        if timeframe == '0':
            sec_mult = settings.get('SEC_CANDLE_MULTIPLIER', '1')
            return f"historical_candles_{coin}_{timeframe}s_secx{sec_mult}.csv"
        else:
            return f"historical_candles_{coin}_{timeframe}m.csv"
    
    def _required_short_candles(self) -> int:
        # Mirror PredictionModule lookback size requirement (short candles count)
        return int(PredictionModule.get_lookback_size_candles()) + 1

    def _required_short_days(self) -> float:
        short_minutes = int(settings['SHORT_TIMEFRAME'])
        required = self._required_short_candles()
        return (required * short_minutes) / 1440.0

    def _prepare_short_df(self, df: pd.DataFrame) -> pd.DataFrame:
        """Ensure short timeframe dataframe is clean and compatible with downstream aggregation."""
        df = df[df.index.notna()].sort_index()
        # Ensure required columns exist
        for col in ['open', 'high', 'low', 'close', 'volume_coin', 'volume_usd']:
            if col not in df.columns:
                self.print(f"Column {col} not found in dataframe")
                raise ValueError(f"Column {col} not found in dataframe")
        # `core.timeframe_candles` expects a `volume` column; we use coin volume as base volume.
        df = df[['open', 'high', 'low', 'close', 'volume_coin', 'volume_usd']].copy()
        df['volume'] = df['volume_coin']
        return df

    def load_and_check_historical_csv(self) -> pd.DataFrame:
        """
        Step 1: Check if historical CSV exists and get first/last candle timestamps.
        Returns: (first_ts, last_ts, num_candles) or (None, None, 0) if file doesn't exist.
        """
        csv_path = self._historical_csv_path()
        if not os.path.exists(csv_path) or os.path.getsize(csv_path) == 0:
            # No bootstrap from empty DF: fetch enough short candles immediately, then build DF from them.
            self.print(f"Historical CSV missing/empty: {csv_path}. Bootstrapping from API...")
            required_days = float(self._required_short_days()) + 2.0
            timeframe = int(settings['SHORT_TIMEFRAME'])
            max_candles = self._required_short_candles() + 500
            df = self._fetch_candles_incremental(
                timeframe=timeframe,
                days=required_days,
                csv_path=csv_path,
                max_candles=max_candles,
                dataframe=None,
            )
            if df is None or len(df) == 0:
                raise ValueError(f"Failed to bootstrap historical data from API for {csv_path}")
            return self._prepare_short_df(df)

        df = pd.read_csv(csv_path, index_col=0, parse_dates=True, on_bad_lines='skip')
        # Ensure index is datetime-like (required by downstream aggregation)
        if not isinstance(df.index, pd.DatetimeIndex):
            df.index = pd.to_datetime(df.index, errors='coerce')
        return self._prepare_short_df(df)
    
    def _convert_candle_timestamp(self, candle: Candle) -> pd.Timestamp:
        ts_raw = candle.timestamp
        """Convert candle timestamp (might be ms string/int/float) to pd.Timestamp."""
        try:
            ts_num = float(ts_raw)
            if ts_num > 1e12:
                return pd.to_datetime(ts_num, unit='ms')
            elif ts_num > 1e9:
                return pd.to_datetime(ts_num, unit='s')
            else:
                return pd.to_datetime(ts_raw)
        except (ValueError, TypeError):
            return pd.to_datetime(ts_raw)
    
    def _save_candles_to_csv(self, candles: list, csv_path: str, max_candles: int, dataframe: pd.DataFrame) -> pd.DataFrame:
        """Save candles to CSV, merging with existing data. Uses file locking."""
        # for c in candles:
        #     self.append_candle_to_csv(c)
        new_candles = []
        for c in candles:
            new_candles.append({
                'timestamp': self._convert_candle_timestamp(c),
                'open': float(c.open),
                'high': float(c.high),
                'low': float(c.low),
                'close': float(c.close),
                'volume_coin': float(c.volume_coin),
                'volume_usd': float(c.volume_usd),
            })
        new_df = pd.DataFrame(new_candles).set_index('timestamp').sort_index()
        # Merge with existing
        if dataframe is not None and len(dataframe) > 0:
            combined_df = pd.concat([dataframe, new_df])
            combined_df = combined_df[~combined_df.index.duplicated(keep='last')]
            combined_df = combined_df.sort_index()
        else:
            combined_df = new_df
        
        # Trim to max size
        if len(combined_df) > max_candles:
            combined_df = combined_df.iloc[-max_candles:]
        
        # Save
        # Check if file exists to determine if we need headers
        file_exists = os.path.exists(csv_path)
        with open(csv_path, 'a') as file:
            file.write(new_df.to_csv(index=True, header=not file_exists))
        # combined_df.to_csv(csv_path, index=True)
        return combined_df

    def _get_last_candle_timestamp(self, csv_path: str) -> pd.Timestamp:
        result = subprocess.run(['tail', '-n', '1', csv_path], 
                        capture_output=True, text=True, timeout=2)
        if result.returncode == 0 and result.stdout.strip():
            last_line = result.stdout.strip()
            parts = last_line.split(',')
            if len(parts) >= 2:
                return pd.to_datetime(parts[0], errors='coerce')
        return None
    
    def _check_gaps_in_dataframe(self, df: pd.DataFrame, timeframe: int) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
        """
        Check for gaps (missing candles) in the middle of a dataframe.
        Returns list of (gap_start, gap_end) tuples for gaps that need filling.
        Only returns gaps smaller than 12 hours to avoid massive fetches.
        """
        if df is None or df.empty or len(df) < 2:
            return []
        
        idx = df.index
        if not isinstance(idx, pd.DatetimeIndex):
            try:
                idx = pd.to_datetime(idx)
            except Exception:
                return []
        
        # Ensure sorted ascending
        idx = idx.sort_values()
        
        # Expected step between candles
        expected_seconds = 1 if timeframe == 0 else timeframe * 60
        expected_step = pd.Timedelta(seconds=expected_seconds)
        
        # Find gaps larger than expected step
        diffs = idx.to_series().diff().dropna()
        # Use 1.5x threshold to account for minor variations
        gaps = diffs[diffs > expected_step * 1.5]
        
        if gaps.empty:
            return []
        
        # Collect gaps as (start, end) tuples
        # Max gap to fill: 12 hours (to avoid huge fetches)
        MAX_GAP_SECONDS = 12 * 3600
        result = []
        for end_ts, delta in gaps.items():
            gap_seconds = delta.total_seconds()
            if gap_seconds <= MAX_GAP_SECONDS:
                start_ts = end_ts - delta
                # Add a small buffer to avoid boundary issues
                start_ts = start_ts + pd.Timedelta(seconds=expected_seconds)
                result.append((start_ts, end_ts))
                self.print(f"[GAP] Found middle gap: {start_ts} -> {end_ts} ({gap_seconds:.0f}s)")
            else:
                self.print(f"[GAP] Skipping large gap: {end_ts - delta} -> {end_ts} ({gap_seconds/3600:.1f}h > 12h)")
        
        return result
        
    def update_historical_csv_from_api(self, dataframe: pd.DataFrame) -> pd.DataFrame:
        """
        Step 2: Update historical CSV with candles from API.
        Fetches missing candles and ensures we have 2 weeks of data.
        SAVES INCREMENTALLY after each batch to prevent data loss on kill.
        Returns the updated dataframe.
        """
        
        csv_path = self._historical_csv_path()
        max_candles = self._required_short_candles() + 500
        
        # Determine how much to fetch
        now = pd.Timestamp.now(tz='UTC').tz_localize(None)
        timeframe = int(settings['SHORT_TIMEFRAME'])
        global_tf = int(settings['GLOBAL_TIMEFRAME'])
        global_sig = timeframes[global_tf]
        lookback_days = max(float(data_timespan[global_sig]) + 1.0, float(self._required_short_days()) + 1.0)
        # Always work with 14-day window from NOW
        two_weeks_ago = now - pd.Timedelta(days=lookback_days)
        target_start_ms = int(two_weeks_ago.timestamp() * 1000)
        now_ms = int(now.timestamp() * 1000)
        
        # OPTIMIZATION: Only read first and last rows to get timestamps, not entire file
        first_ts = None
        last_ts = None

        # If the CSV doesn't exist (or is empty), treat as "no data" and fetch fresh.
        # This prevents FileNotFoundError on first run.
        if os.path.exists(csv_path) and os.path.getsize(csv_path) > 0:
            # Read only first row (very fast - just 1 row)
            first_row = pd.read_csv(csv_path, nrows=1, index_col=0, on_bad_lines='skip')
            if len(first_row) > 0:
                first_ts = pd.to_datetime(first_row.index[0], errors='coerce')
            # Read only last row using tail command (very fast)
            last_ts = self._get_last_candle_timestamp(csv_path)
        else:
            self.print(f"Historical CSV missing/empty ({csv_path}); fetching fresh window from API")
        # Skip trimming on init - it's expensive. Trimming happens during append_candle_to_csv
        # which maintains the 2-week window automatically. Only check if first_ts is way too old.
        combined_df = None
        if first_ts is not None and last_ts is not None and pd.notna(first_ts) and pd.notna(last_ts):
            # Calculate what we need to fetch
            # Gap at start (from 14 days ago to first candle)
            start_gap_seconds = (first_ts - two_weeks_ago).total_seconds()
            # Gap at end (from last candle to now)
            end_gap_seconds = (now - last_ts).total_seconds()
            
            self.print(f"CSV has ~{len(dataframe)} candles. Gaps: {start_gap_seconds/3600:.1f}h at start, {end_gap_seconds/3600:.1f}h at end")
            
            # If start_gap_seconds < 0, we have excess old data - trim it
            if start_gap_seconds < 0:
                excess_hours = abs(start_gap_seconds) / 3600
                self.print(f"Trimming {excess_hours:.1f}h of excess old data from start")
                dataframe = dataframe[dataframe.index >= two_weeks_ago]
                self.print(f"After trim: {len(dataframe)} candles")
                # Save trimmed dataframe back to CSV
                dataframe.to_csv(csv_path, index=True)
                self.print(f"Saved trimmed CSV: {len(dataframe)} candles")
            
            # Fetch only the gaps, not the whole 14 days
            if start_gap_seconds > 0:
                # Fetch gap at start: from 14 days ago to first candle
                start_fetch_end = int(first_ts.timestamp() * 1000)
                days_to_fetch = start_gap_seconds / (24 * 60 * 60) + 0.01
                self.print(f"Fetching START gap: {days_to_fetch:.2f} days")
                combined_df = self._fetch_candles_incremental(
                    timeframe, days_to_fetch, csv_path, max_candles,
                    start_ms=target_start_ms, end_ms=start_fetch_end,
                    dataframe=dataframe
                )
            
            if end_gap_seconds > 0:
                # Fetch gap at end: from last candle to now
                end_fetch_start = int(last_ts.timestamp() * 1000)
                days_to_fetch = end_gap_seconds / (24 * 60 * 60) + 0.01
                self.print(f"Fetching END gap: {days_to_fetch:.2f} days")
                combined_df = self._fetch_candles_incremental(
                    timeframe, days_to_fetch, csv_path, max_candles,
                    start_ms=end_fetch_start, end_ms=now_ms,
                    dataframe=dataframe
                )
            
            # Check for and fill middle gaps
            df_to_check = combined_df if combined_df is not None else dataframe
            if df_to_check is not None and len(df_to_check) > 0:
                middle_gaps = self._check_gaps_in_dataframe(df_to_check, timeframe)
                if middle_gaps:
                    self.print(f"Found {len(middle_gaps)} middle gaps during initialization, filling...")
                    for gap_start, gap_end in middle_gaps:
                        gap_start_ms = int(gap_start.timestamp() * 1000)
                        gap_end_ms = int(gap_end.timestamp() * 1000)
                        gap_seconds = (gap_end - gap_start).total_seconds()
                        days_to_fetch = gap_seconds / (24 * 60 * 60) + 0.01
                        self.print(f"Filling middle gap: {gap_start} -> {gap_end} ({gap_seconds:.0f}s)")
                        df_to_check = self._fetch_candles_incremental(
                            timeframe, days_to_fetch, csv_path, max_candles,
                            start_ms=gap_start_ms, end_ms=gap_end_ms,
                            dataframe=df_to_check
                        )
                    combined_df = df_to_check
        elif first_ts is None or last_ts is None or pd.isna(first_ts) or pd.isna(last_ts):
            # No valid data or all data was too old, fetch fresh
            if first_ts is None:
                self.print(f"No existing data - fetching {lookback_days} days fresh")
            else:
                self.print(f"Existing data invalid - fetching 14 days fresh")
            combined_df = self._fetch_candles_incremental(timeframe, lookback_days, csv_path, max_candles,
                                                          start_ms=target_start_ms, end_ms=now_ms,
                                                          dataframe=dataframe)
        else:
            # No existing data - fetch full 14 days
            self.print(f"Creating new CSV: fetching {lookback_days} days")
            combined_df = self._fetch_candles_incremental(timeframe, lookback_days, csv_path, max_candles,
                                                          start_ms=target_start_ms, end_ms=now_ms,
                                                          dataframe=dataframe)
        
        if combined_df is not None:
            self.print(f"Total: {len(combined_df)} candles in {csv_path}")
            return combined_df
        else:
            return dataframe
    
    @try_exc_regular
    def _fetch_candles_incremental(self, timeframe: int, days: float, csv_path: str, max_candles: int,
                                     start_ms: int = None, end_ms: int = None, dataframe: pd.DataFrame = None) -> pd.DataFrame:
        """
        Fetch candles from API - collect in memory, save periodically to prevent data loss.
        OPTIMIZED: Only saves every 100 batches instead of every batch.
        
        Args:
            start_ms: Optional start timestamp in ms. If not provided, calculated from days.
            end_ms: Optional end timestamp in ms. If not provided, uses current time.
        """
        self.print(f"Fetching candles: {timeframe=} {days=:.2f}")
        # Determine candle type and step size
        
        # Calculate time range
        now = int(time.time() * 1000)
        if start_ms is not None and end_ms is not None:
            after = start_ms
            target_end = end_ms
        else:
            days_to_ms = int(days * 24 * 60 * 60 * 1000)
            after = int(now - days_to_ms)
            target_end = now + 60000
        
        pause = 2 / 20
        # OKX history-candles returns up to 300 candles per request (see OKXClient._candles_request limit=300).
        # So we must advance `after` by exactly one "page" to avoid enormous overlap.
        tf_ms = 1000 if timeframe == 0 else int(timeframe) * 60_000
        step_in_ms = int(tf_ms * 300)
        candle_type = timeframes[timeframe]
        # Collect all candles in memory first
        all_candles = []
        batch_count = 0
        
        total_batches = int((target_end - after) / step_in_ms) + 1
        self.print(f"  Fetching from {pd.to_datetime(after, unit='ms')} to {pd.to_datetime(target_end, unit='ms')} (~{total_batches} batches)")
        # Start from the first page boundary
        after += step_in_ms
        for i in range(total_batches):
            # Fetch one batch
            batch_candles = []
            while not batch_candles:
                try:
                    batch_candles = self.client._candles_request([], candle_type, after)
                except Exception as e:
                    time.sleep(pause)
                    continue
            
            if batch_candles:
                self.print(f"  Batch fetched {self._convert_candle_timestamp(batch_candles[0])} - {self._convert_candle_timestamp(batch_candles[-1])}")
                all_candles.extend(batch_candles)
                batch_count += 1
                
                if batch_count % 50 == 0:
                    progress = (after - start_ms) / (target_end - start_ms) * 100 if start_ms else 0
                    self.print(f"  Batch {batch_count}/{total_batches} ({progress:.1f}%): {len(all_candles)} candles collected")
                
                # Save checkpoint every 100 batches to prevent data loss
                if batch_count % 100 == 0:
                    self.client.candles.extend(all_candles)
                    self._save_candles_to_csv(all_candles, csv_path, max_candles, dataframe)
                    self.print(f"  Checkpoint saved at batch {batch_count}")
            
            after += step_in_ms
            time.sleep(pause)
        
        self.print(f"Fetched {batch_count} batches, {len(all_candles)} candles total")
        
        # Final save - merge all collected candles with existing CSV
        # OPTIMIZED: Convert candles to DataFrame in bulk instead of one-by-one
        if all_candles:
            # Add all candles to client.candles list at once (faster than append in loop)
            self.client.candles.extend(all_candles)
            
            # Convert candles to DataFrame rows in bulk using list comprehensions (faster than append in loop)
            df_new = pd.DataFrame({
                'timestamp': [self._convert_candle_timestamp(c) for c in all_candles],
                'open': [float(c.open) for c in all_candles],
                'high': [float(c.high) for c in all_candles],
                'low': [float(c.low) for c in all_candles],
                'close': [float(c.close) for c in all_candles],
                'volume_coin': [float(c.volume_coin) for c in all_candles],
                'volume_usd': [float(c.volume_usd) for c in all_candles]
            })
            df_new.set_index('timestamp', inplace=True)
            df_new.sort_index(inplace=True)
            if dataframe is not None and len(dataframe) > 0:
                combined_df = pd.concat([dataframe, df_new])
                combined_df = combined_df[~combined_df.index.duplicated(keep='last')]
                combined_df = combined_df.sort_index()
            else:
                combined_df = df_new
            # Check if file exists to determine if we need headers
            file_exists = os.path.exists(csv_path)
            with open(csv_path, 'a') as file:
                file.write(df_new.to_csv(index=True, header=not file_exists))
                self.print(f"Saved {len(combined_df)} candles to CSV")
            return combined_df
    
    def _fetch_gap_candles(self, gap_start: pd.Timestamp, gap_end: pd.Timestamp) -> list:
        """
        Fetch candles to fill a gap between gap_start and gap_end.
        Uses client._candles_request to fetch from API.
        Returns list of Candle objects.
        """
        if not hasattr(self, 'client') or not self.client:
            return []
        
        try:
            timeframe = int(settings['SHORT_TIMEFRAME'])
            if timeframe >= 60:
                candle_type = str(int(timeframe / 60)) + 'H'
            elif timeframe == 0:
                candle_type = '1s'
            else:
                candle_type = str(timeframe) + 'm'
            
            # Convert timestamps to milliseconds
            start_ms = int(gap_start.timestamp() * 1000)
            end_ms = int(gap_end.timestamp() * 1000)
            
            # Calculate how many candles we need
            gap_seconds = (gap_end - gap_start).total_seconds()
            # timeframe is in minutes (or 0 for 1s mode)
            timeframe_seconds = (timeframe * 60) if timeframe > 0 else 1
            expected_candles = int(gap_seconds / timeframe_seconds)
            
            if expected_candles > 1000:
                # Too many candles, skip
                self.print(f"Gap too large ({expected_candles} candles), skipping incremental fill")
                return []
            
            # Fetch candles using _candles_request
            # We need to fetch in batches of 300 (API limit)
            gap_candles = []
            after = start_ms
            timeframe_seconds_ms = timeframe_seconds * 1000
            max_iterations = 10  # Safety limit
            
            iteration = 0
            while after < end_ms and iteration < max_iterations:
                iteration += 1
                
                # Fetch one batch - _candles_request appends to the list
                batch_candles = []
                while not batch_candles:
                    try:
                        batch_candles = self.client._candles_request([], candle_type, after)
                    except Exception as e:
                        time.sleep(0.05)
                        continue
                
                if not batch_candles:
                    break
                
                # Filter candles within our gap range and add to gap_candles
                for c in batch_candles:
                    c_ts_ms = self._convert_candle_timestamp(c).timestamp() * 1000
                    if start_ms < c_ts_ms < end_ms:
                        gap_candles.append(c)
                
                # Move to next batch
                last_ts = int(batch_candles[-1].timestamp) if float(batch_candles[-1].timestamp) > 1e12 else int(float(batch_candles[-1].timestamp) * 1000)
                after = last_ts + timeframe_seconds_ms
                
                # Safety limit
                if len(gap_candles) > 1000:
                    break
            
            # Sort by timestamp (ascending)
            gap_candles.sort(key=lambda c: int(c.timestamp) if float(c.timestamp) > 1e12 else int(float(c.timestamp) * 1000))
            
            return gap_candles
            
        except Exception as e:
            self.print(f"Error fetching gap candles: {e}")
            traceback.print_exc()
            return []
    
    def append_candle_to_csv(self, candle: Candle):
        """
        Called on each candle update to append to CSV and maintain 2-week window.
        Pops oldest candle to maintain size.
        Uses file locking to prevent race conditions.
        """
        # Don't append if historical data is not ready yet
        csv_path = self._historical_csv_path()
        candle_ts = self._convert_candle_timestamp(candle)
        last_ts = self._get_last_candle_timestamp(csv_path)
        if last_ts is not None and pd.notna(last_ts):
            gap_seconds = (candle_ts - last_ts).total_seconds()
            short_minutes = int(settings['SHORT_TIMEFRAME'])
            expected_step = 1.0 if short_minutes == 0 else float(short_minutes * 60)
            # Only treat as a "gap" if we missed at least one whole candle interval.
            # Normal next candle for 3m is exactly 180s and should be appended.
            if gap_seconds > expected_step * 1.5:
                if self.ready:
                    # REST backfill returns OHLCV only — indicators on the new rows
                    # are NaN. _update_indicators_for_last_row on the next live candle
                    # reads prev_row.get('ema'/'macd_signal'/...) = NaN and propagates
                    # via calculate_recursive_ema → trend_strength_short = NaN until
                    # supervisor restart. Re-attach indicators here so the next live
                    # candle sees a clean prev-row state.
                    refreshed_short = self.update_historical_csv_from_api(
                        self.prediction_module.compute_data_df['short']
                    )
                    self._resync_frames_after_backfill(refreshed_short)
                else:
                    self.historical_df = self.update_historical_csv_from_api(self.historical_df)
                self.print(f"Gap detected: {gap_seconds:.1f}s between {last_ts} and {candle_ts}. Skip updating CSV")
                return
        # Use file locking to prevent race conditions
        # Check if file exists to determine if we need headers
        file_exists = os.path.exists(csv_path)
        with open(csv_path, 'a') as file:
            new_row = pd.DataFrame({
                'open': [float(candle.open)],
                'high': [float(candle.high)],
                'low': [float(candle.low)],
                'close': [float(candle.close)],
                'volume_coin': [float(candle.volume_coin)],
                'volume_usd': [float(candle.volume_usd)]
            }, index=[candle_ts])
            
            # Fast append - no full file read needed
            file.write(new_row.to_csv(index=True, header=not file_exists))

    def _resync_frames_after_backfill(self, refreshed_short: pd.DataFrame) -> None:
        """Rebuild medium/long/global from a freshly REST-backfilled short frame,
        attach indicators on all 4 frames, and resync last_index_by_frame.

        Why: update_historical_csv_from_api returns OHLCV only. If we just assigned
        it to compute_data_df['short'], the next live candle's
        _update_indicators_for_last_row would read prev_row['ema']/['macd_signal']
        = NaN and propagate NaN into trend_strength_short / volatility_score_short
        until supervisor restart. Higher-TF frames were also left pointing at
        pre-gap aggregates — predictions for medium/long/global silently went stale.

        Cost: _add_technical_indicators on full short slice (~80k bars on 1m × 2w
        window) is ~13-15s. This is a rare event (WS gap), and the pause is the
        right tradeoff vs continuing to trade on NaN predictions.
        """
        pm = self.prediction_module
        short_timeframe_minutes = int(settings['SHORT_TIMEFRAME'])
        rebuilt = build_timeframe_ohlcv_dataframes_from_short_timeframe(
            short_timeframe_ohlcv=refreshed_short,
            short_timeframe_minutes=short_timeframe_minutes,
            timeframe_minutes_by_group_name={
                'short': short_timeframe_minutes,
                'medium': int(settings['MEDIUM_TIMEFRAME']),
                'long': int(settings['LONG_TIMEFRAME']),
                'global': int(settings['GLOBAL_TIMEFRAME']),
            },
        )
        for frame in ('short', 'medium', 'long', 'global'):
            pm.compute_data_df[frame] = pm._add_technical_indicators(
                rebuilt[frame].copy(), frame
            )
            pm.last_index_by_frame[frame] = pm.compute_data_df[frame].index[-1]
        self.print(
            "[resync] indicators re-attached on all frames after REST backfill; "
            f"short rows={len(pm.compute_data_df['short'])}, "
            f"last short ts={pm.last_index_by_frame['short']}"
        )

    def fill_csv_gaps(self, gaps: list[tuple[pd.Timestamp, pd.Timestamp]]) -> tuple[bool, list]:
        """
        Step 6: Fill gaps in historical CSV by fetching from API.
        Only fills gaps smaller than 0.5 days.
        Returns (success: bool, fetched_candles: list[Candle]) - candles fetched for incremental processing.
        Uses file locking to prevent race conditions.
        """
        
        if not gaps:
            return True
        
        csv_path = self._historical_csv_path()
        lock_path = csv_path + '.lock'
        MAX_GAP_DAYS = 0.5  # Don't fetch gaps larger than this
        fetched_candles_list = []  # Collect fetched candles for incremental processing
        
        try:
            with open(lock_path, 'w') as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    df = pd.read_csv(csv_path, index_col=0, on_bad_lines='skip')
                    df.index = pd.to_datetime(df.index, errors='coerce')
                    df = df[df.index.notna()]
                    df = df.sort_index()
                    
                    for gap_start, gap_end in gaps:
                        # Calculate exact gap size
                        gap_seconds = (gap_end - gap_start).total_seconds()
                        days_to_fetch = gap_seconds / (24 * 60 * 60)
                        
                        # Skip gaps larger than 0.5 days
                        if days_to_fetch > MAX_GAP_DAYS:
                            self.print(f"Skipping large gap: {gap_start} -> {gap_end} ({days_to_fetch:.2f} days > {MAX_GAP_DAYS} days)")
                            continue
                        
                        # Calculate exact number of candles needed
                        timeframe_seconds = int(settings['SHORT_TIMEFRAME']) if int(settings['SHORT_TIMEFRAME']) > 0 else 1
                        expected_candles = int(gap_seconds / timeframe_seconds)
                        
                        self.print(f"Filling gap: {gap_start} -> {gap_end} ({gap_seconds:.0f}s, ~{expected_candles} candles)")
                        
                        # Fetch candles for this period using exact time range (not days)
                        try:
                            # Use _fetch_gap_candles which fetches only the exact gap range
                            fetched = self._fetch_gap_candles(gap_start, gap_end)
                            if fetched:
                                # Convert to dataframe and collect candles for incremental processing
                                gap_data = []
                                gap_candles_for_incremental = []  # Collect Candle objects
                                for c in fetched:
                                    # Handle timestamp that might be in milliseconds (int, float, or string)
                                    ts_raw = c.timestamp
                                    try:
                                        ts_num = float(ts_raw)
                                        if ts_num > 1e12:
                                            ts = pd.to_datetime(ts_num, unit='ms')
                                        elif ts_num > 1e9:
                                            ts = pd.to_datetime(ts_num, unit='s')
                                        else:
                                            ts = pd.to_datetime(ts_raw)
                                    except (ValueError, TypeError):
                                        ts = pd.to_datetime(ts_raw)
                                    
                                    # Include candles in the gap range (use <= to include boundaries)
                                    if gap_start <= ts <= gap_end:
                                        gap_data.append({
                                            'timestamp': ts,
                                            'open': c.open,
                                            'high': c.high,
                                            'low': c.low,
                                            'close': c.close,
                                            'volume_coin': c.volume_coin,
                                            'volume_usd': c.volume_usd
                                        })
                                        # Also collect the Candle object for incremental processing
                                        gap_candles_for_incremental.append(c)
                                
                                # If no candles matched the strict range, collect all fetched candles
                                # (they should be in the right time range from the API call)
                                if not gap_candles_for_incremental and fetched:
                                    self.print(f"Warning: No candles matched strict gap range, collecting all {len(fetched)} fetched candles")
                                    gap_candles_for_incremental = fetched
                                    # Also add them to gap_data
                                    for c in fetched:
                                        ts_raw = c.timestamp
                                        try:
                                            ts_num = float(ts_raw)
                                            if ts_num > 1e12:
                                                ts = pd.to_datetime(ts_num, unit='ms')
                                            elif ts_num > 1e9:
                                                ts = pd.to_datetime(ts_num, unit='s')
                                            else:
                                                ts = pd.to_datetime(ts_raw)
                                        except (ValueError, TypeError):
                                            ts = pd.to_datetime(ts_raw)
                                        gap_data.append({
                                            'timestamp': ts,
                                            'open': c.open,
                                            'high': c.high,
                                            'low': c.low,
                                            'close': c.close,
                                            'volume_coin': c.volume_coin,
                                            'volume_usd': c.volume_usd
                                        })
                                
                                if gap_data:
                                    gap_df = pd.DataFrame(gap_data)
                                    gap_df = gap_df.set_index('timestamp')
                                    df = pd.concat([df, gap_df])
                                    df = df[~df.index.duplicated(keep='last')]
                                    df = df.sort_index()
                                    self.print(f"  Filled {len(gap_data)} candles")
                                    # Add to collected candles list (sorted by timestamp)
                                    fetched_candles_list.extend(gap_candles_for_incremental)
                        except Exception as e:
                            self.print(f"  Error filling gap: {e}")
                            return False, []
                    
                    # Final duplicate check and cleanup
                    duplicates_before = len(df)
                    df = df[~df.index.duplicated(keep='last')]
                    df = df.sort_index()
                    duplicates_removed = duplicates_before - len(df)
                    if duplicates_removed > 0:
                        self.print(f"Removed {duplicates_removed} duplicate candles")
                    
                    # Save updated dataframe
                    df.to_csv(csv_path)
                    self.print(f"Saved updated CSV with {len(df)} candles")
                    self.print(f"Returning {len(fetched_candles_list)} candles for incremental processing")
                    return True, fetched_candles_list
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            
        except Exception as e:
            self.print(f"Error filling CSV gaps: {e}")
            return False, []
    
    def fill_gap_incrementally(self, gap_candles: list) -> bool:
        """
        Fill small gaps by incrementally updating indicators using predict().
        This is much faster than recalculating the entire dataframe.
        Only use for gaps <= 1000 candles.
        
        Args:
            gap_candles: List of Candle objects already fetched (from fill_csv_gaps)
        """
        if not self.prediction_module:
            self.print("No prediction module, cannot fill incrementally")
            return False
        
        if not gap_candles:
            return True
        
        try:
            # Sort candles by timestamp to process in order
            gap_candles_sorted = sorted(gap_candles, key=lambda c: int(c.timestamp) if float(c.timestamp) > 1e12 else int(float(c.timestamp) * 1000))
            
            self.print(f"Incrementally processing {len(gap_candles_sorted)} gap candles...")
            
            for candle in gap_candles_sorted:
                # Add to client candles list
                if hasattr(self, 'client') and self.client:
                    self.client.candles.append(candle)
                
                # Use predict() to incrementally update indicators
                # This maintains the indicator state without full recalculation
                self.prediction_module.predict(candle)
            
            self.print(f"Incrementally filled {len(gap_candles_sorted)} candles")
            return True
            
        except Exception as e:
            self.print(f"Error filling gap incrementally: {e}")
            traceback.print_exc()
            return False
    
    def load_candles_from_csv(self, dataframe: pd.DataFrame) -> list[Candle]:
        """Load candles from historical CSV file."""
        candles = []
        for ts, row in dataframe.iterrows():
            # Convert pandas Timestamp to milliseconds integer for Candle
            ts_ms = int(ts.timestamp() * 1000)
            candles.append(Candle([
                ts_ms,
                float(row['open']),
                float(row['high']),
                float(row['low']),
                float(row['close']),
                float(row.get('volume_coin', 0)),
                float(row.get('volume_usd', 0))
            ]))
        return candles
    
    def initialize_historical_data(self) -> pd.DataFrame:
        """
        Main initialization function for historical data.
        Called before run_modules().
        Steps 1-2: Check CSV, update from API.
        """
        self.print("=== Initializing Historical Data ===")
        
        # Step 1: Check existing CSV
        short_df = self.load_and_check_historical_csv()
        
        # Step 2: Update from API
        short_df = self.update_historical_csv_from_api(short_df)
        short_df = self._prepare_short_df(short_df)
        # Ensure we have enough candles for PredictionModule lookback
        required = self._required_short_candles()
        if len(short_df) < required:
            self.print(f"WARNING: short history still too small ({len(short_df)}<{required}). Fetching fresh window...")
            days = float(self._required_short_days()) + 2.0
            csv_path = self._historical_csv_path()
            short_df = self._fetch_candles_incremental(int(settings['SHORT_TIMEFRAME']), days, csv_path, max(required + 500, 10_000), dataframe=short_df)
            short_df = self._prepare_short_df(short_df)
        self.historical_short_df = short_df
        self.historical_df = build_timeframe_ohlcv_dataframes_from_short_timeframe(
            short_timeframe_ohlcv=short_df,
            short_timeframe_minutes=int(settings['SHORT_TIMEFRAME']),
            timeframe_minutes_by_group_name={
                'short': int(settings['SHORT_TIMEFRAME']),
                'medium': int(settings['MEDIUM_TIMEFRAME']),
                'long': int(settings['LONG_TIMEFRAME']),
                'global': int(settings['GLOBAL_TIMEFRAME']),
            },
        )
        
        if self.historical_df is None or len(self.historical_df.get('short', [])) == 0:
            self.print("ERROR: Failed to load/create historical data!")
            raise ValueError("Failed to load/create historical data!")
        
        return self.historical_df
    
    def update_missing_indicators_incrementally(self, last_candle_ts: pd.Timestamp):
        
        # # Sort candles by timestamp to process in chronological order
        sorted_candles = sorted(
            self.client.candles,
            key=lambda c: int(c.timestamp) if float(c.timestamp) > 1e12 else int(float(c.timestamp) * 1000)
        )
        
        short_minutes = int(settings['SHORT_TIMEFRAME'])
        expected_gap_seconds = 1 if short_minutes == 0 else short_minutes * 60
        processed_count = 0
        for candle in sorted_candles:
            candle_ts = self._convert_candle_timestamp(candle)
            diff = (int(candle.timestamp) - int(last_candle_ts.timestamp()) * 1000) // 1000
            
            # Skip candles that are older than or equal to last_candle_ts
            if diff <= 0:
                # self.client.candles.remove(candle)
                continue
            # If we have sub-interval candles (e.g. 1s) in the queue, drop them.
            # Only SHORT_TIMEFRAME candles should be processed here.
            if diff < expected_gap_seconds:
                self.client.candles.remove(candle)
                continue
            
            # Now process the current candle (should be exactly one SHORT_TIMEFRAME step after last_candle_ts)
            if diff == expected_gap_seconds:
                self.prediction_module.predict(candle)
                # self.client.candles.remove(candle)
                last_candle_ts = candle_ts
                processed_count += 1
            else:
                # This shouldn't happen if gap filling worked, but log it
                self.print(f"Unexpected: candle {candle_ts} has diff={diff} after gap fill")
        
        if processed_count > 0:
            self.print(f"Processed {processed_count} candles from client.candles queue")

    def calculate_indicators_on_init(self):
        """
        Step 4: Calculate indicators. If it takes > 1 second, 
        update with missed candles up to current moment.
        """
        # Calculate indicators
        extremes_calc = MarketExtremesCalculator()
        short_timeframe_minutes = int(settings['SHORT_TIMEFRAME'])
        candles_by_timeframe_group = build_timeframe_ohlcv_dataframes_from_short_timeframe(
            short_timeframe_ohlcv=self.historical_short_df,
            short_timeframe_minutes=short_timeframe_minutes,
            timeframe_minutes_by_group_name={
                'short': short_timeframe_minutes,
                'medium': int(settings['MEDIUM_TIMEFRAME']),
                'long': int(settings['LONG_TIMEFRAME']),
                'global': int(settings['GLOBAL_TIMEFRAME']),
            },
        )
        self.prediction_module = PredictionModule(
            compute_data_df=candles_by_timeframe_group,
            extremes_calculator=extremes_calc
        )
        # Update with missed candles - fetch from the last candle timestamp to now
        last_candle_ts = self.prediction_module.compute_data_df['short'].index[-1]
        self.update_missing_indicators_incrementally(last_candle_ts)
        self.ready = True

    def run_modules(self):
        self.print(f"Running modules. {len(self.client.candles)=}")
        
        # Step 4: Calculate indicators (with missed candle update if > 1s)
        
        last_id = int(self.last_executed_order.client_id) if self.last_executed_order else 0
        strategy_name = self.settings.get('STRATEGY', 'CLASSIC')
        self.order_web_counter = create_strategy(
            strategy_name,
            prediction_module=self.prediction_module,
            settings=settings,
            maker_fee=self.client.fee_maker,
            taker_fee=self.client.fee_taker,
            min_size=self.client.get_min_size(),
            last_id=int(last_id),
            client=self.client
        )
        self.print(f"Order web counter initialized")
        self.simulator = MarketMakingSimulator(
            start_balance=self.client.get_balance(),
            exchange_fee_maker=self.client.fee_maker,
            exchange_fee_taker=self.client.fee_taker,
            start_position=self.client.get_position(),
            start_pos_price=self.client.position.get('entry_price', 0),
            lite_mode=False,
            live_mode=True,
            # Shadow-parity (H1): the local compliance replay starts with
            # last_executed_order=None and anchors its first web off the
            # current market. Seeding the shadow with the pre-restart DB
            # order gave it a stale anchor at init (web ~$1060 off until the
            # first re-anchor, 2026-06-11). None = behave like local replay;
            # self.last_executed_order is still used for live anchoring and
            # client-id seeding, only the shadow seed changes.
            last_executed_order=None,
            order_web_counter=self.order_web_counter,
            client=self.client
        )
        if settings.get('TRACE_DIR'):
            _orig_ssc = self.simulator.simulate_single_candle
            def _traced_ssc(candle, prediction=None):
                _prev_bids = self.simulator.bid_orders
                _prev_asks = self.simulator.ask_orders
                _orig_ssc(candle, prediction=prediction)
                if (self.simulator.bid_orders is not _prev_bids
                        or self.simulator.ask_orders is not _prev_asks):
                    _ts = prediction.timestamp if prediction is not None else None
                    _ts_ms = (int(pd.Timestamp(_ts).value // 1_000_000) if _ts is not None
                              else int(getattr(candle, "timestamp", 0) or 0))
                    _grid_trace_write(
                        source="shadow",
                        ts_ms=_ts_ms,
                        current_price=(prediction.current_price if prediction is not None
                                       else float(getattr(candle, "close", 0) or 0)),
                        position=float(self.simulator.position.total_size),
                        owc=self.order_web_counter,
                        bid_orders=self.simulator.bid_orders,
                        ask_orders=self.simulator.ask_orders,
                        trend_regime=self.simulator.trend_regime,
                        trace_dir=settings.get('TRACE_DIR'),
                    )
            self.simulator.simulate_single_candle = _traced_ssc
        # Live prediction cache. Mirrors trade_simulator.get_cache_db_path()
        # naming so we can diff live-written rows against the simulator's
        # pre-built oneshot cache. PREDICTION_CACHE_SUFFIX env-var defaults
        # to "_live" here to avoid clobbering the sim cache on hosts that
        # run both processes.
        tf_label = (
            f"{settings['SHORT_TIMEFRAME']}-{settings['MEDIUM_TIMEFRAME']}-"
            f"{settings['LONG_TIMEFRAME']}-{settings['GLOBAL_TIMEFRAME']}"
        )
        pred_cache_suffix = os.environ.get("PREDICTION_CACHE_SUFFIX", "_live")
        self.pred_cache_db_path = (
            f"pred_cache_{settings['COIN']}_{tf_label}{pred_cache_suffix}.db"
        )
        try:
            self.pred_cache_db = PredictionCacheDB(self.pred_cache_db_path)
            self.print(
                f"Live prediction cache initialized: {self.pred_cache_db_path}"
            )
        except Exception as e:
            self.print(f"WARN: pred cache init failed: {e!r}; live writes disabled")
            self.pred_cache_db = None
        short_df = self.prediction_module.compute_data_df['short']
        self._check_time_gaps_df(short_df, label="candles_df_short")
        # Kick one initial order-web calculation using the last fully-built SHORT candle.
        # NOTE: Candle expects a list-like payload [ts_ms, o, h, l, c, volume_coin, volume_usd].
        # ts = short_df.index[-1]
        # row = short_df.iloc[-1]
        # try:
        #     loop = asyncio.get_event_loop()
        #     if loop.is_running():
        #         loop.create_task(self.count_order_web(float(row['close'])))
        #     else:
        #         loop.run_until_complete(self.count_order_web(float(row['close'])))
        # except RuntimeError:
        #     asyncio.run(self.count_order_web(float(row['close'])))

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2026-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    def _check_time_gaps_df(self, df: pd.DataFrame, label: str = "df", dataframe: pd.DataFrame = None):
        if df is None or df.empty:
            self.print(f"[GAPS] {label}: empty")
            return dataframe
        idx = df.index
        if not isinstance(idx, pd.DatetimeIndex):
            try:
                idx = pd.to_datetime(idx)
            except Exception:
                self.print(f"[GAPS] {label}: index not datetime-like, skip")
                return dataframe
        # Ensure sorted ascending
        idx = idx.sort_values()
        timeframe = int(settings.get('SHORT_TIMEFRAME', 0))
        expected = pd.Timedelta(seconds=1 if timeframe == 0 else timeframe * 60)
        diffs = idx.to_series().diff().dropna()
        gaps = diffs[diffs > expected]
        if gaps.empty:
            self.print(f"[GAPS] {label}: no gaps; rows={len(idx)} range={idx[0]}→{idx[-1]}")
            return dataframe
        # Report summary and first few gaps
        self.print(f"[GAPS] {label}: gaps={len(gaps)} max_gap={gaps.max()} first_gap_end={gaps.index[0]}")
        for end_ts, delta in gaps.items():
            start_ts = end_ts - delta
            missed = max(0, int(delta / expected) - 1)
            self.print(f"[GAPS] {label}: {start_ts} → {end_ts} delta={delta} missed_intervals={missed}")
            if label == 'CSV':
                # Fetch gap in the middle: from last candle to now
                start_ts = int(start_ts.timestamp() * 1000)
                end_ts = int(end_ts.timestamp() * 1000)
                self.print(f"Fetching middle gap: {start_ts} → {end_ts}")
                csv_path = self._historical_csv_path()
                max_candles = self.prediction_module.lookback_size
                dataframe = self._fetch_candles_incremental(
                    1, 0.01, csv_path, max_candles,
                    start_ms=start_ts, end_ms=end_ts,
                    dataframe=dataframe
                )
        return dataframe
            

    def get_stoploss(self, prediction: PredictionResult):
        atr = prediction.atr_global / prediction.current_price # TODO: apply this ATR
        # atr = prediction.atr_long / current_price
        stoploss = atr * self.stop_loss_multiplier
        return stoploss

    @try_exc_regular
    def get_takeprofit(self, prediction: PredictionResult):
        atr = prediction.atr_global / prediction.current_price # TODO: apply this ATR
        # atr = prediction.atr_long / current_price
        takeprofit = atr * self.take_profit_multiplier
        return takeprofit

    def _activate_cooldown(self):
        """Activate cooldown after stop loss to prevent cascading losses during flash crashes."""
        self.in_cooldown = True
        self.cooldown_until = pd.Timestamp.now() + pd.Timedelta(seconds=self.cooldown_min_seconds)
        # Store current ATR for volatility-based cooldown extension
        if self.prediction is not None:
            self.cooldown_base_atr = self.prediction.atr_short
        self.print(f"[COOLDOWN] Activated until {self.cooldown_until} (min {self.cooldown_min_seconds}s)")
        # Send notification
        loop = asyncio.get_event_loop()
        loop.create_task(self.telegram.async_send_message(
            f"[COOLDOWN] Stop loss triggered - cooldown activated for {self.cooldown_min_seconds}s",
            TG_Groups.MainGroup
        ))
        # C2: arm the immediate web rebuild for the moment this cooldown ends.
        loop.create_task(self._cooldown_end_rebuild())

    def _check_cooldown(self) -> bool:
        """
        Check if we're still in cooldown period.
        Returns True if in cooldown (should NOT trade), False if cooldown ended.
        
        Cooldown ends when BOTH conditions are met:
        1. Minimum time has passed (cooldown_min_seconds)
        2. Volatility has dropped below threshold OR max time reached
        """
        if not self.in_cooldown:
            return False
        
        current_time = pd.Timestamp.now()
        
        # Check if minimum time has passed
        if current_time < self.cooldown_until:
            return True  # Still in minimum cooldown
        
        # Minimum time passed - check volatility
        if self.prediction is not None and self.cooldown_base_atr is not None:
            current_atr = self.prediction.atr_short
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
        loop = asyncio.get_event_loop()
        loop.create_task(self.telegram.async_send_message(
            f"[COOLDOWN] Ended - trading resumed", 
            TG_Groups.MainGroup
        ))
        return False

    @try_exc_async
    async def count_order_web(self, last_price: float = None):
        # last_price is supplied by clients/okx.py callers (latest candle close)
        # but the dispatch uses self.prediction.current_price recomputed below,
        # so the kwarg is accepted for caller compatibility and otherwise unused.
        if not self.ready or getattr(self, 'simulator', None) is None:
            self.print(f"Not ready to count order web")
            return
        
        # Check cooldown - skip order creation during cooldown period
        if self._check_cooldown():
            # Still update prediction for monitoring, but don't create orders
            df = self.prediction_module.compute_data_df
            self.prediction = self.prediction_module.predict(len(df['short']) - 1)
            self._write_prediction_to_cache(len(df['short']) - 1, self.prediction)
            self.print(f"In cooldown, skipping order web")
            return

        df = self.prediction_module.compute_data_df
        self.prediction = self.prediction_module.predict(len(df['short']) - 1)
        self._write_prediction_to_cache(len(df['short']) - 1, self.prediction)

        def _fmt_num(x: float) -> str:
            # Human-readable floats (no scientific notation)
            if pd.isna(x):
                return "NaN"
            ax = abs(float(x))
            if ax >= 1000:
                return f"{x:,.2f}"
            if ax >= 1:
                return f"{x:,.4f}"
            return f"{x:,.8f}"

        if self.debug:
            self.print(f"Last candles in dataframes:")
            for tf_name in ("short", "medium", "long", "global"):
                tf_df = self.prediction_module.compute_data_df.get(tf_name)
                if tf_df is None or tf_df.empty:
                    self.print(f"{tf_name}: <empty>\n")
                else:
                    # NOTE: df[-1] tries to access a column named -1; last row is df.iloc[-1]
                    row = tf_df.iloc[-1]
                    index = tf_df.index[-1]
                    self.print(f"Index: {index}")
                    # Series.to_string(float_format=callable) keeps it compact and readable.
                    self.print(f"{tf_name}:\n{row.to_string(float_format=_fmt_num)}\n")
        df = self.prediction_module.compute_data_df
        if df is None or df['short'].empty:
            self.print(f"No dataframe")
            return [], []
        candle_index = len(df['short']) - 1
        await self.create_and_manage_order_web(candle_index=candle_index, current_price=self.prediction.current_price)
        # Trace AFTER grid rebuild so first_bid_price/first_ask_price reflect the
        # new cycle. Without this call, live trace fires only on fill events
        # (line 1603), missing every "cycle without fill" — causing asymmetric
        # event counts between live and local in step 08 comparison.
        await self.check_takeprofit()
        self._compliance_trace_log(candle_index, self.prediction.current_price, self.prediction)
        _grid_trace_write(
            source="live",
            ts_ms=int(pd.Timestamp(self.prediction.timestamp).value // 1_000_000),
            current_price=self.prediction.current_price,
            position=float(self.client.get_position()),
            owc=self.order_web_counter,
            bid_orders=self.bid_orders,
            ask_orders=self.ask_orders,
            trend_regime=self.trend_regime,
            trace_dir=settings.get('TRACE_DIR'),
        )

    async def create_and_manage_order_web(self, candle_index: int, current_price: float, last_executed_order: Order = None):
        # self.order_web_counter.update_market_indicators(df=df, candle_index=candle_index, prediction=self.prediction)
        self.print(self.unpack_prediction(self.prediction))
        self.print(f"Current price: {current_price}\n")
        position = float(self.client.get_position())
        balance_usd = self.client.get_balance()
        pnl = self.client.position['pnl']
        clean_balance = balance_usd - pnl
        # TEMPORARY: removed simulator last executed order passing to order web counter
        last_deal = self.simulator.last_executed_order if last_executed_order is None else last_executed_order
        # self.print(f"{self.order_web_counter.bb_upper=} {self.order_web_counter.bb_lower=} {self.order_web_counter.bb_middle=} {self.order_web_counter.bb_position=}")
        # if last_deal:
        #     self.print(f"{last_deal.price=}, {last_deal.size=} {last_deal.order_side=}")
        # else:
        #     self.print(f"No last executed order in main")
        # if self.last_executed_order:
        #     self.print(f"{self.last_executed_order.price=}, {self.last_executed_order.size=} {self.last_executed_order.order_side=}")
        # else:
        #     self.print(f"No last executed order in main")
        # if self.simulator.last_executed_order:
        #     self.print(f"{self.simulator.last_executed_order.price=}, {self.simulator.last_executed_order.size=} {self.simulator.last_executed_order.order_side=}")
        # else:
        #     self.print(f"No last executed order in simulator")
        bid_orders, ask_orders, trend_regime = self.order_web_counter.create_order_web(
            candle_index=candle_index,
            current_price=current_price,
            current_time=pd.Timestamp.now(),
            last_executed_order=last_deal,
            position=position,
            balance=clean_balance,
            prediction=self.prediction,
            bid_orders=self.bid_orders,
            ask_orders=self.ask_orders,
            trend_regime=self.trend_regime
        )
        message = f"\nTimestamp: {self.prediction.timestamp}\n"
        message += f"Similar counts: {self.order_web_counter.similar_counts}\nFirst bid price: {self.order_web_counter.first_bid_price}\n"
        message += f"First ask price: {self.order_web_counter.first_ask_price}"
        if self.order_web_counter.trade_params:
            message += f"\nTrade_params:\nbid_spread: {float(self.order_web_counter.trade_params['bid_spread'])}\nask_spread: {float(self.order_web_counter.trade_params['ask_spread'])}"
            message += f"\nprofit_spread: {float(self.order_web_counter.trade_params['profit_spread'])}\nbase_size: {float(self.order_web_counter.trade_params['base_size'])}"
            message += f"\ntrend_strength: {float(self.order_web_counter.trade_params['trend_strength'])}\nmax_position: {float(self.order_web_counter.trade_params['max_position'])}"
        message += f"\nclean_balance: {clean_balance}\nposition: {position}\n\n"
        self.print(message)
        if trend_regime != self.trend_regime:
            cancel_orders = self.bid_orders + self.ask_orders
            if len(cancel_orders) > 0:
                self._cancel_orders_mixed(cancel_orders)
                self.bid_orders = []
                self.ask_orders = []
        self.trend_regime = trend_regime
        # self.print('\n\nNEW ORDER WEB')
        # for o in ask_orders[:3][::-1]:
        #     self.print(f"{o.order_side}|{o.price}|{o.size}|#{o.index}|chng:{o.to_change}|plc:{o.placed}|cl.id:{o.client_id}|ord.id:{o.order_id}")
        # self.print(f"----- CURRENT PRICE: {self.prediction.current_price} -----")
        # for o in bid_orders[:3]:
        #     self.print(f"{o.order_side}|{o.price}|{o.size}|#{o.index}|chng:{o.to_change}|plc:{o.placed}|cl.id:{o.client_id}|ord.id:{o.order_id}")
        # self.print(f"{self.unpack_prediction(self.prediction)}")
        # if bid_orders == self.bid_orders and ask_orders == self.ask_orders:
        #     self.print(f"No changes in order web {self.trend_regime=}")
        #     return
        if bid_orders or ask_orders:
            # CHECK IF WE STILL NEED TO ADJUST THE ORDER SIZES
            # pos_simulator = self.simulator.position.total_size
            # pos_difference = position - pos_simulator
            # if pos_difference > 0 and len(ask_orders) > 0: # TODO: check if this is needed
            #     pos_difference = min(pos_difference, ask_orders[0].size)
            #     ask_orders[0].size = self.client.fit_size(ask_orders[0].size + pos_difference)
            #     # bid_orders[0].size = min(self.client.fit_size(bid_orders[0].size - pos_difference), self.min_size)
            # elif pos_difference < 0 and len(bid_orders) > 0:
            #     pos_difference = min(abs(pos_difference), bid_orders[0].size)
            #     bid_orders[0].size = self.client.fit_size(bid_orders[0].size + pos_difference)
            self.bid_orders = bid_orders
            self.ask_orders = ask_orders
            await self.manage_orders()
        else:
            if self.min_size_treshold > abs(position):
                if len(self.bid_orders + self.ask_orders) > 0:
                    self._cancel_orders_mixed(self.bid_orders + self.ask_orders)
                self.bid_orders = []
                self.ask_orders = []

    @try_exc_async
    async def close_position(self, orderbook, reason: str = 'Unknown'):
        self.order_web_counter.first_bid_price = 0
        self.order_web_counter.first_ask_price = 0
        self.last_executed_order = None
        client_id = self.order_web_counter.get_client_id()
        # OKXClient.get_orderbook() returns the cached flat-shape dict
        # {'ask_price': float, 'bid_price': float} (see _update_orderbook).
        # Earlier this site assumed the deep get_orderbook_http() shape
        # ({'bids': [[px, sz], ...], 'asks': [...]}) and crashed with
        # KeyError 'bids' the first time SL fired live → close skipped,
        # cooldown still armed. Read from flat shape with safe fallback;
        # exp_price is only metadata for sent_orders_exp_px (slippage/
        # ping calc), the market order itself goes through the queue.
        exp_price = orderbook.get('bid_price', 0) or 0
        if self.client.get_position() > self.min_size:
            self.queue.put_nowait(('create_order', {'price': 0,
                                                    'size': self.client.get_position(),
                                                    'side': OrderType.ASK,
                                                    'client_id': client_id,
                                                    'reduceOnly': True}))
            # ord_id = await self.client.create_order(0, self.client.get_position(), 'sell', 'market')
            self.sent_orders_exp_px[client_id] = {'price': exp_price,
                                        'reason': reason,
                                        'timestamp': time.time()}
            message = f"Closed long position {self.client.get_position()} {client_id=} {reason=}"
            loop = asyncio.get_event_loop()
            loop.create_task(self.telegram.async_send_message(message, TG_Groups.MainGroup))
            self.print(message)
        elif self.client.get_position() < self.min_size:
            exp_price = orderbook.get('ask_price', 0) or 0
            self.queue.put_nowait(('create_order', {'price': 0, 
                                                    'size': abs(self.client.get_position()), 
                                                    'side': OrderType.BID, 
                                                    'client_id': client_id,
                                                    'reduceOnly': True}))
            # ord_id = await self.client.create_order(0, abs(self.client.get_position()), 'buy', 'market')
            self.sent_orders_exp_px[client_id] = {'price': exp_price,
                                            'reason': reason,
                                            'timestamp': time.time()}
            message = f"Closed short position {self.client.get_position()} {client_id=} {reason=}"
            loop = asyncio.get_event_loop()
            loop.create_task(self.telegram.async_send_message(message, TG_Groups.MainGroup))
            self.print(message)
        if len(self.bid_orders + self.ask_orders) > 0:
            self._cancel_orders_mixed(self.bid_orders + self.ask_orders)
        self.bid_orders = []
        self.ask_orders = []
        # self.client.position['top_pnl'] = 0
        # self.client.position['entry_price'] = 0
        self.client.position['amount'] = 0
        self.client.position['amount_usd'] = 0
        self.trend_regime = False
        # Local state says flat from here on, but the reduceOnly market order
        # above is only QUEUED — if it never executes (WS drop, queue stall),
        # the real position stays open while SL monitoring is off. Verify via
        # REST shortly after; restore state + alert if not actually flat.
        # reduceOnly on the close order makes a repeated close attempt safe
        # (it can never flip the position).
        asyncio.get_event_loop().create_task(self._verify_position_closed(reason))
        # Don't create new order web if in cooldown (will be created after cooldown ends)
        # if not self._check_cooldown():
        #     await self.create_and_manage_order_web(self.prediction_module.compute_data_df,
        #                                            len(self.prediction_module.compute_data_df['short']) - 1,
        #                                            exp_price)

    @try_exc_async
    async def _verify_position_closed(self, reason: str):
        await asyncio.sleep(3)
        loop = asyncio.get_event_loop()
        fresh = await loop.run_in_executor(None, self.client.get_http_position)
        if not fresh:
            self.print(f"WARN _verify_position_closed: REST position fetch failed ({reason=})")
            return
        amount = float(fresh.get('amount') or 0)
        if abs(amount) >= float(self.client.instrument['step_size']):
            msg = (f"CLOSE INCOMPLETE ({reason}): exchange still holds {amount} "
                   f"after close_position — restoring local state, SL re-armed")
            self.print(msg)
            self.client.position.update(fresh)
            loop.create_task(self.telegram.async_send_message(msg, TG_Groups.Alerts))
        else:
            # C2: close CONFIRMED — rebuild the web now (seconds after close),
            # not at the next minute boundary. count_order_web is cooldown-aware:
            # after an SL it prints "In cooldown, skipping order web" and the
            # rebuild is instead fired by _cooldown_end_rebuild at cooldown end.
            self.print(f"C2 post-close web rebuild ({reason=})")
            await self.count_order_web()

    @try_exc_async
    async def _cooldown_end_rebuild(self):
        """C2: rebuild the web the moment cooldown ends instead of waiting for
        the next minute candle. Sleeps out the minimum window, then polls
        _check_cooldown (which owns the volatility extension and the state
        flip) every 5s; when it reports ended, rebuild via the standard
        count path. If the per-minute path already ended the cooldown, the
        loop exits on in_cooldown=False and the extra rebuild is a no-op
        diff against the freshly built web."""
        while self.in_cooldown:
            now = pd.Timestamp.now()
            if self.cooldown_until is not None and now < self.cooldown_until:
                await asyncio.sleep(min((self.cooldown_until - now).total_seconds() + 0.1, 60))
                continue
            if not self._check_cooldown():
                break
            await asyncio.sleep(5)
        self.print("C2 cooldown-end web rebuild")
        await self.count_order_web()

    @try_exc_async
    async def check_stop_loss(self, current_price, position, stop_loss):
        entry_price = position['entry_price']
        size = position['amount']
        # top_pnl = position['top_pnl']
        if size > 0:
            # pnl = (price - entry_price) * size
            stop_loss_price = (1 - stop_loss) * entry_price * (1 - self.slippage)
            if current_price <= stop_loss_price:
                orderbook = self.client.get_orderbook()
                self._activate_cooldown()
                await self.close_position(orderbook, reason='Stop loss reached')
                # Activate cooldown after stop loss
                return True
        elif size < 0:
            stop_loss_price = (1 + stop_loss) * entry_price * (1 + self.slippage)
            if current_price >= stop_loss_price:
                orderbook = self.client.get_orderbook()
                self._activate_cooldown()
                await self.close_position(orderbook, reason='Stop loss reached')
                # Activate cooldown after stop loss
                return True
        return False

    # @try_exc_async
    # async def check_takeprofit(self, current_price, entry_price, size, take_profit):
    #     if size > 0:
    #         take_profit_price = entry_price * (1 + take_profit)
    #         if current_price >= take_profit_price:
    #             orderbook = self.client.get_orderbook()
    #             await self.close_position(orderbook, reason='Take profit')
    #             message = f"Take profit reached for {size} {entry_price} {current_price}"
    #             self.telegram.send_message(message, TG_Groups.MainGroup)
    #             self.print(message)
    #     elif size < 0:
    #         take_profit_price = entry_price * (1 - take_profit)
    #         if current_price <= take_profit_price:
    #             orderbook = self.client.get_orderbook()
    #             await self.close_position(orderbook, reason='Take profit')
    #             message = f"Take profit reached for {size} {entry_price} {current_price}"
    #             self.telegram.send_message(message, TG_Groups.MainGroup)
    #             self.print(message)

    @try_exc_regular
    def get_max_pos(self):
        return self.client.get_balance() * self.leverage

    @try_exc_async
    async def check_takeprofit(self):
        position = self.client.position
        max_pos = self.get_max_pos()
        takeprofit_treshold = abs(position['amount_usd']) > max_pos * self.take_profit_min_pos
        current_tp_order = self.take_profit_order
        if takeprofit_treshold:
            position_size = position['amount']
            take_profit = self.get_takeprofit(self.prediction)
            if position_size > 0:
                take_profit_price = self.client.fit_price(position['entry_price'] * (1 + take_profit))
                side = OrderType.ASK
            elif position_size < 0:
                take_profit_price = self.client.fit_price(position['entry_price'] * (1 - take_profit))
                side = OrderType.BID
            if current_tp_order['price'] != take_profit_price or current_tp_order['size'] != abs(position_size):
                if current_tp_order['client_id'] != None:
                    self.queue.put_nowait(('cancel_order', {'order_id': None, 'client_id': current_tp_order['client_id']}))
                client_id = self.order_web_counter.get_client_id()
                self.take_profit_order = {'client_id': client_id, 
                            'price': take_profit_price, 
                            'size': abs(position_size), 
                            'side': side}
                self.queue.put_nowait(('create_order', {'price': take_profit_price, 
                                                        'size': abs(position_size), 
                                                        'side': side, 
                                                        'client_id': client_id,
                                                        'reduceOnly': True}))
                self.print(f"Take profit order created/replaced:\n{self.take_profit_order}")
        else:
            if current_tp_order['client_id'] != None:
                self.queue.put_nowait(('cancel_order', {'order_id': None, 'client_id': str(current_tp_order['client_id'])}))
                self.take_profit_order = {'client_id': None, 'price': None, 'size': None, 'side': None}
                self.print(f"Take profit order cancelled. Position size too low")

    @try_exc_async
    async def manage_stop_loss(self, current_price):
        position = self.client.position
        max_pos = self.get_max_pos()
        stoploss_treshold = abs(position['amount_usd']) > max_pos * self.stop_loss_min_pos
        # takeprofit_treshold = abs(position['amount_usd']) > max_pos * self.take_profit_min_pos
        if stoploss_treshold:
            pos = position['amount']
            entry_price = position['entry_price']
            if self.prediction == None:
                return
            if entry_price != 0:
                stop_loss = self.get_stoploss(self.prediction)
                # take_profit = self.get_takeprofit(self.prediction)
                if not self.bid_orders and not self.ask_orders and pos == 0:
                    return
                if stoploss_treshold:
                    await self.check_stop_loss(current_price, position, stop_loss)
                # if takeprofit_treshold:
                #     await self.check_takeprofit(current_price, entry_price, pos, take_profit)
        
        # Check position no-change timeout (close if position hasn't changed for too long)
        if self.position_no_change_timeout > 0 and position['amount'] != 0:
            last_change_time_ms = position.get('last_change_time', 0)
            if last_change_time_ms > 0:
                current_time_ms = int(time.time() * 1000)
                time_since_change_minutes = (current_time_ms - last_change_time_ms) / 60000.0
                if time_since_change_minutes >= self.position_no_change_timeout:
                    orderbook = self.client.get_orderbook()
                    await self.close_position(orderbook, reason=f'Position timeout ({int(time_since_change_minutes)} min)')
                    message = f"Position closed due to no change timeout: {time_since_change_minutes:.1f} min >= {self.position_no_change_timeout} min"
                    self.print(message)
                    await self.telegram.async_send_message(message, TG_Groups.AlertGroup)

    @try_exc_async
    async def check_for_triggers(self, orderbook):
        price = orderbook['asks'][0][0]
        for o in self.bid_orders:
            if o.trigger_price != None:
                if o.trigger_price <= price and not o.placed:
                    o.placed = True
                    self.queue.put_nowait(('create_order', 
                                        {'price': 0, 
                                        'size': o.size, 
                                        'side': OrderType.BID, 
                                        'client_id': o.client_id,
                                        'reduceOnly': False}))
                    self.print(f"Trigger price {o.trigger_price} reached for order {o.client_id}")
                    self.sent_orders_exp_px[o.client_id] = {'price': o.trigger_price,
                                        'reason': 'Trigger price reached',
                                        'timestamp': time.time()}
                    self.bid_orders.remove(o)
                    if o.order_subtype.startswith('trigger'):
                        self.client.position['top_pnl'] = 0
        price = orderbook['bids'][0][0]
        for o in self.ask_orders:
            if o.trigger_price != None:
                if o.trigger_price >= price and not o.placed:
                    o.placed = True
                    self.queue.put_nowait(('create_order', 
                                                {'price': 0, 
                                                'size': o.size, 
                                                'side': OrderType.ASK, 
                                                'client_id': o.client_id,
                                                'reduceOnly': False}))
                    # ord_id = await self.client.create_order(o.trigger_price, o.size, 'sell', 'market')
                    self.print(f"Trigger price {o.trigger_price} reached for order {o.client_id}")
                    self.sent_orders_exp_px[o.client_id] = {'price': o.trigger_price,
                                                            'reason': 'Trigger price reached',
                                                            'timestamp': time.time()}
                    self.ask_orders.remove(o)
                    if o.order_subtype.startswith('trigger'):
                        self.client.position['top_pnl'] = 0
    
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

    @try_exc_regular
    def get_last_order(self):
        db = Database(settings['COIN'])
        last_deal = db.get_last_deal()
        db.close()
        if last_deal is None:
            return None
        self.last_executed_order = Order(
            order_id=last_deal[5],
            client_id=int(last_deal[7]) if last_deal[7] != '' else 0,
            order_side=OrderType.BID if last_deal[3] == 'buy' else OrderType.ASK,
            price=last_deal[1],
            size=last_deal[2],
            timestamp=last_deal[0],
            execution_price=last_deal[1],
            execution_timestamp=last_deal[0],
            executed=True,
            placed=True,
            order_subtype=last_deal[8],
            to_delete=False)
        return self.last_executed_order

    def _write_prediction_to_cache(self, candle_index, prediction):
        """Insert one prediction row into the live PredictionCacheDB.

        Schema and row format mirror trade_simulator.PredictionCacheDB
        exactly: column order is `(ts, i, *prediction_fields)` where
        prediction_fields is the canonical list in core/enums.py. That makes
        live writes row-for-row diffable with the simulator's oneshot cache
        keyed by `ts`.

        The earlier version of this helper imported the LEGACY single-TF
        PredictionCacheDB from prediction_cache.py and read scalar
        attributes (`volatility_score`, `trend_strength`, …) which no
        longer exist on PredictionResult — every call self-disabled with
        AttributeError. This version uses getattr over prediction_fields
        and stays in lock-step with the dataclass.

        `timestamp` is stored as ISO-8601 string (matches simulator).
        All other fields are floats or None — sqlite handles None as NULL.

        Never raises — any error self-disables the writer for this session.
        """
        if prediction is None:
            return
        if getattr(self, 'pred_cache_db', None) is None:
            return
        if getattr(self, '_pred_cache_disabled', False):
            return
        try:
            ts = prediction.timestamp
            if ts is None:
                return
            ts_ms = int(pd.Timestamp(ts).value // 1_000_000)
            # Build payload in canonical prediction_fields order. The first
            # two slots are (ts, i); the rest follow prediction_fields 1:1.
            #
            # STRICT (feedback_no_silent_fallbacks): every prediction field
            # MUST be either a finite float or an explicit timestamp. We
            # used to coerce TypeError/ValueError to NULL silently — that
            # masked broken predictions on prod (27 NULL trend_strength_short
            # rows in pred_cache_BTC_1-15-60-240_live.db went unnoticed
            # for days). If a field is None or non-numeric, fail loudly so
            # the upstream prediction bug is visible.
            values = [ts_ms, int(candle_index) if candle_index is not None else None]
            import math as _math
            for field in prediction_fields:
                v = getattr(prediction, field, None)
                if field == 'timestamp':
                    if v is None:
                        raise ValueError("pred_cache: prediction.timestamp is None")
                    if not hasattr(v, 'isoformat'):
                        raise TypeError(
                            f"pred_cache: prediction.timestamp is {type(v).__name__}, not datetime-like"
                        )
                    values.append(v.isoformat())
                else:
                    if v is None:
                        raise ValueError(
                            f"pred_cache: field {field!r} is None — broken prediction, not writing"
                        )
                    try:
                        fv = float(v)
                    except (TypeError, ValueError) as e:
                        raise ValueError(
                            f"pred_cache: field {field!r}={v!r} not convertible to float ({e})"
                        )
                    if _math.isnan(fv) or _math.isinf(fv):
                        raise ValueError(
                            f"pred_cache: field {field!r}={fv} is NaN/Inf — broken prediction"
                        )
                    values.append(fv)
            row = tuple(values)
            with sqlite3.connect(self.pred_cache_db_path) as conn:
                self.pred_cache_db.insert_predictions([row], conn)
        except Exception as e:
            # NOTE: even with the strict policy above, we still wrap the
            # writer in a top-level try/except — but its behaviour is now
            # STOP THE BOT rather than continue. The bot becomes not-ready
            # so live trading halts until the prediction bug is fixed.
            self.print(
                f"FATAL: pred_cache write failed: {e!r}; setting bot.ready=False"
            )
            self._pred_cache_disabled = True
            self.ready = False
            try:
                self.telegram.send_message(
                    f"FATAL: pred_cache write failed for {settings['COIN']}: {e!r}. "
                    f"Bot stopped (ready=False).",
                    TG_Groups.Alerts,
                )
            except Exception:
                pass

    def _compliance_trace_log(self, candle_index, current_price, prediction):
        """Compliance trace JSONL. Toggle via env COMPLIANCE_TRACE=1.
        One line per order-web cycle. Designed to be parsed alongside the
        local simulator's mirror log (.claude/skills/compliance-test).
        NEVER crashes the live bot — any error is logged once and the
        feature self-disables.
        """
        self.print(f"compliance_trace_log started")
        if settings.get('COMPLIANCE_TRACE') != '1':
            self.print(f"compliance_trace_log disabled")
            return
        owc = self.order_web_counter
        def _ser_orders(orders):
            out = []
            for o in (orders or [])[:24]:
                out.append({
                    'i': int(getattr(o, 'index', -1)) if getattr(o, 'index', None) is not None else -1,
                    'price': float(getattr(o, 'price', 0) or 0),
                    'size': float(getattr(o, 'size', 0) or 0),
                    'subtype': str(getattr(o, 'order_subtype', '')),
                    'side': str(getattr(getattr(o, 'order_side', ''), 'value', getattr(o, 'order_side', ''))),
                    'client_id': str(getattr(o, 'client_id', '')),
                })
            return out
        def _ser_pred(p):
            if p is None:
                return None
            d = {}
            for k in dir(p):
                if k.startswith('_'):
                    continue
                try:
                    v = getattr(p, k)
                except Exception:
                    continue
                if callable(v):
                    continue
                if isinstance(v, (int, float, bool, str)) or v is None:
                    d[k] = v
                else:
                    try:
                        d[k] = float(v)
                    except Exception:
                        d[k] = repr(v)[:200]
            return d
        # ts_ms = bar OPEN time (matches PredictionCacheDB.ts semantic).
        # Previously this was int(time.time() * 1000) — wall-clock of the
        # trace event, which fires after the bar closed → wall-clock is
        # ~minute later than the bar it describes. Joining live trace
        # with pred_cache by ts_ms rounded to the minute then aligned
        # live[bar X] with pred_cache[bar X+1] — off-by-one shift,
        # source of 23 spurious diverging fields in the 2026-05-24
        # compare_predictions diagnostic.
        # event_wall_ms preserves the wall-clock instant for diagnostic
        # ordering / latency analysis without breaking the alignment.
        _bar_ts_ms = None
        if prediction is not None and getattr(prediction, 'timestamp', None) is not None:
            try:
                _bar_ts_ms = int(pd.Timestamp(prediction.timestamp).value // 1_000_000)
            except Exception:
                _bar_ts_ms = None
        _wall_ms = int(time.time() * 1000)
        rec = {
            'ts_ms': _bar_ts_ms if _bar_ts_ms is not None else _wall_ms,
            'event_wall_ms': _wall_ms,
            'candle_index': int(candle_index) if candle_index is not None else None,
            'source': 'live',
            'coin': str(self.settings.get('COIN', '')) if hasattr(self, 'settings') else '',
            # B3 fix: MMBot has no self.position / self.balance attrs.
            # State lives in self.client (OKXClient).
            'position': (float(self.client.get_position()) if hasattr(self, 'client') and self.client else None),
            'avg_entry_price': (float(self.client.position.get('entry_price', 0) or 0) if hasattr(self, 'client') and self.client else None),
            'balance': (float((self.client.get_balance() or 0) - (self.client.position.get('pnl', 0) or 0)) if hasattr(self, 'client') and self.client else None),
            'unrealized_pnl': (float(self.client.position.get('pnl', 0) or 0) if hasattr(self, 'client') and self.client else None),
            'trend_regime': bool(getattr(self, 'trend_regime', False)),
            'current_price': float(current_price) if current_price is not None else None,
            # D fix: log prediction.current_price and live-tick separately so
            # step 08 can detect post-prediction tick drift.
            'prediction_current_price': (float(prediction.current_price) if prediction is not None and getattr(prediction, 'current_price', None) is not None else None),
            'latest_tick_price': (float(getattr(self.client, 'last_price', None) or 0) or None) if hasattr(self, 'client') and self.client else None,
            'first_bid_price': float(getattr(owc, 'first_bid_price', 0) or 0),
            'first_ask_price': float(getattr(owc, 'first_ask_price', 0) or 0),
            'prediction': _ser_pred(prediction),
            'bid_orders': _ser_orders(getattr(self, 'bid_orders', [])),
            'ask_orders': _ser_orders(getattr(self, 'ask_orders', [])),
            'last_executed_client_id': str(getattr(owc, 'last_executed_client_id', '')),
        }
        # Diagnostic: dump last 5 rows of each TF dataframe (OHLCV + vah/poc).
        # Used by step 08 compare_traces to detect higher-TF series mismatch
        # between live and local sim (e.g. resampled-from-1m vs WS-aggregated
        # produces different global bars → different vah_global). Cheap:
        # ≤5 rows × 4 TFs ≈ 20 sub-objects per cycle. Read-only.
        try:
            pm = getattr(self, 'prediction_module', None)
            tails = {}
            if pm is not None and hasattr(pm, 'compute_data_df'):
                for _tf in ('short', 'medium', 'long', 'global'):
                    _df = pm.compute_data_df.get(_tf)
                    if _df is None or len(_df) == 0:
                        continue
                    _tail = _df.iloc[-5:]
                    tails[_tf] = [
                        {
                            'ts_ms': int(pd.Timestamp(_idx).value // 1_000_000),
                            'o': float(_row.get('open', 0) or 0),
                            'h': float(_row.get('high', 0) or 0),
                            'l': float(_row.get('low', 0) or 0),
                            'c': float(_row.get('close', 0) or 0),
                            'v': float(_row.get('volume_coin', 0) or 0),
                            'vah': (float(_row.get('vah', 0) or 0) if 'vah' in _df.columns else None),
                            'poc': (float(_row.get('poc', 0) or 0) if 'poc' in _df.columns else None),
                            'val': (float(_row.get('val', 0) or 0) if 'val' in _df.columns else None),
                        }
                        for _idx, _row in _tail.iterrows()
                    ]
            rec['df_tails'] = tails
        except Exception as _e:
            rec['df_tails_error'] = repr(_e)[:200]
        path = settings.get('COMPLIANCE_TRACE_PATH', 'logs/compliance_trace_live.jsonl')
        dirpath = os.path.dirname(path)
        if dirpath:
            os.makedirs(dirpath, exist_ok=True)
        with open(path, 'a', buffering=1) as f:
            f.write(json.dumps(rec, default=str) + '\n')

    @try_exc_async
    async def update_order_web(self, deal):
        # Anchor last executed order for shared web logic
        fully_executed = deal['status'] == OrderStatus.FULLY_EXECUTED
        cid_raw = str(deal.get('client_id') or '').strip()
        client_id = int(cid_raw) if cid_raw.isdigit() else 0
        if deal['order_type'] != 'limit':
            # Algo trigger fills (reported as 'market') carry our client_id
            # (algoClOrdId) and live in the web lists — they MUST go through
            # the cleanup/rebuild below, otherwise executed trigger orders
            # stay in bid/ask_orders as phantoms and OWC keeps returning the
            # stale frozen trend web (no close ladder ever gets built).
            # Plain market fills (SL / close_position) are not in the lists —
            # for those clear the anchor and exit as before.
            in_web = any(o.client_id == client_id
                         for o in self.bid_orders + self.ask_orders)
            if not in_web:
                self.last_executed_order = None
                return
        matched_in_web = False
        if deal['side'] == 'buy':
            for o in self.bid_orders:
                if o.client_id == client_id:
                    matched_in_web = True
                    # self.queue.put_nowait(('cancel_order', {'order_id': o.order_id,
                    #                                         'client_id': o.client_id}))
                    o.executed = True
                    o.execution_price = deal['factual_price']
                    o.execution_timestamp = pd.Timestamp.now()
                    if o.order_subtype.startswith('limit'):
                        self.last_executed_order = o
                    else:
                        self.last_executed_order = None
                    if fully_executed:
                        self.bid_orders.remove(o)
                    break
        else:
            for o in self.ask_orders:
                if o.client_id == client_id:
                    matched_in_web = True
                    # self.queue.put_nowait(('cancel_order', {'order_id': o.order_id,
                    #                                         'client_id': o.client_id}))
                    o.executed = True
                    o.execution_price = deal['factual_price']
                    o.execution_timestamp = pd.Timestamp.now()
                    if o.order_subtype.startswith('limit'):
                        self.last_executed_order = o
                    else:
                        self.last_executed_order = None
                    if fully_executed:
                        self.ask_orders.remove(o)
                    break
        if not fully_executed:
            self.print(f"Order not fully executed: {deal}")
            return
        else:
            self.print(f"Order fully executed: {deal}")
        # TP-fill grid reset (sim parity). A fully-filled take profit closes the
        # whole position (TP size == |position|, reduceOnly). The simulator's
        # _close_position clears the grid + trend_regime on every TP/SL/timeout
        # close; live did this for SL/timeout (close_position) but NOT for the
        # passive TP fill — the TP is tracked in self.take_profit_order, not in
        # the web lists, so the loops above never touch it and the trend ladder
        # was left resting -> re-passed every candle in trend regime. See the
        # effective-trend-close detection just below for the full reset condition.
        # Effective trend-close detection. The reset must fire on the take-profit
        # close, but check_takeprofit cancels/replaces the TP during a fast close
        # cascade, so the filled id may no longer match take_profit_order ->
        # get_order_subtype records reason 'limit order' and the client_id match
        # is missed (replay 2026-06-18 deal 60). The stale close-ladder then keeps
        # firing and FLIPS the position (deals 61/62 -> +0.22/+0.44), and the web
        # isn't rebuilt until the next minute. Robust fallback: a fully-filled
        # *limit* that is NOT one of the web/ladder orders (the resting reduceOnly
        # TP lives in take_profit_order, not in bid/ask_orders) and that leaves the
        # position ~flat (<= 2 lot steps) is an effective TP -> reset exactly like
        # the simulator's _close_position. Scoped to OUT-OF-WEB fills so the in-web
        # mid-sweep ladder flip (B1 edge, docs/REALISM_AUDIT_2026-06-10.md §B1) is
        # left intact.
        _step = float(self.client.instrument['step_size'])
        _pos_now = abs(self.client.get_position())
        tp_cid = self.take_profit_order.get('client_id')
        _tp_id_match = tp_cid is not None and client_id == int(tp_cid)
        _effective_tp = (deal['order_type'] == 'limit' and not matched_in_web
                         and _pos_now <= 2 * _step)
        if _tp_id_match or _effective_tp:
            if self.bid_orders or self.ask_orders:
                self._cancel_orders_mixed(self.bid_orders + self.ask_orders)
            self.bid_orders = []
            self.ask_orders = []
            self.order_web_counter.first_bid_price = 0
            self.order_web_counter.first_ask_price = 0
            self.last_executed_order = None
            self.trend_regime = False
            self.take_profit_order = {'client_id': None, 'price': None, 'size': None, 'side': None}
            self.print(f"Trend close -> grid reset + exit trend (sim parity; "
                       f"tp_id_match={_tp_id_match} effective_tp={_effective_tp}); "
                       f"no immediate rebuild — wait next minute (count_order_web)")
            # Sim parity (honest-sim 2026-06-19): do NOT rebuild the web immediately
            # on a TP close. New grid is placed next minute via count_order_web at
            # that minute's prediction.current_price — matches trade_simulator
            # _close_position (which no longer forces a rebuild). Ladder (non-TP)
            # fills below still rebuild immediately, as before.
            return
        # Rebuild/expand web from shared logic using latest state
        await self.create_and_manage_order_web(candle_index=len(self.prediction_module.compute_data_df['short']) - 1,
                                                current_price=deal['factual_price'],
                                                last_executed_order=self.last_executed_order)
        await self.check_takeprofit()
        self._compliance_trace_log(len(self.prediction_module.compute_data_df['short']) - 1, deal['factual_price'], self.prediction)

    @try_exc_async
    async def manage_orders(self):
        # R2 janitor: responses whose waiter died (timeout/exception) would
        # otherwise sit in the shared dict forever now that the global
        # `batch_orders_response = {}` resets are gone. dict is
        # insertion-ordered -> oldest first; in steady state it stays empty.
        while len(self.batch_orders_response) > 64:
            stale_rid, _ = next(iter(self.batch_orders_response.items()))
            self.batch_orders_response.pop(stale_rid, None)
            self.print(f"WARN: dropping orphaned batch response {stale_rid}")
        # sent_orders_exp_px retention: with the ping-fix every placed limit
        # now adds an entry, so the map would grow unbounded (old B6 leak).
        # Insertion-ordered -> drop oldest; routine retention, no WARN spam.
        while len(self.sent_orders_exp_px) > 5000:
            self.sent_orders_exp_px.pop(next(iter(self.sent_orders_exp_px)), None)
        orders_to_place: list[Order] = []
        orders_to_change: list[Order] = []
        algo_to_place: list[Order] = []  # ASYNC_ALGO_PLACEMENT: armed concurrently below
        if self.trend_regime:
            for o in self.bid_orders + self.ask_orders:
                if not o.is_algo_order:
                    if not o.placed:
                        orders_to_place.append(o)
                    elif o.placed and o.to_change:
                        orders_to_change.append(o)
                else:
                    if self.async_algo_placement and not o.placed:
                        algo_to_place.append(o)
                    else:
                        self._manage_algo_order(o)
        else:
            for o in self.bid_orders[:10] + self.ask_orders[:10]:
                if not o.is_algo_order:
                    if not o.placed:
                        orders_to_place.append(o)
                    elif o.placed and o.to_change:
                        orders_to_change.append(o)
                else:
                    if self.async_algo_placement and not o.placed:
                        algo_to_place.append(o)
                    else:
                        self._manage_algo_order(o)

        # ASYNC_ALGO_PLACEMENT: arm the collected NEW trigger-algo orders
        # concurrently (gather) — the whole ladder arms in ~70ms vs ~600ms
        # sequential. Amends (placed + to_change) stayed on the sync path above.
        if algo_to_place:
            await self._place_algo_grid_async(algo_to_place)

        response_place = []
        response_change = []
        # Place regular orders in batches
        while orders_to_place:
            request_id = self.client.id_generator(size=4)
            chunk = orders_to_place[:20]
            orders_to_place = orders_to_place[20:]
            # self.print(f"Sent request {request_id}")
            # time_start = time.time()
            self.queue.put_nowait(('batch_orders', [request_id, chunk]))
            # data = None
            while self.batch_orders_response.get(request_id, None) is None:
                try:
                    response = self.queue_response.get_nowait()
                    # self.print(f"Response: {response}")
                    self.batch_orders_response.update(response)
                except Exception:
                    time.sleep(0.0001)
            data = self.batch_orders_response.pop(request_id, None)
                # await asyncio.sleep(0.0001)
            self.print(f"Got response {request_id} {self.trend_regime=}")
            # self.print(f"Time: {time.time() - time_start}")
            response_place.extend(data)
            # self.print(f"Response place: {data}")
        # Place algo orders individually (OKX algo endpoint)
        restart = self.update_new_orders(response_place, context='place')
        if restart:
            return

        while orders_to_change:
            request_id = self.client.id_generator(size=4)
            chunk = orders_to_change[:20]
            orders_to_change = orders_to_change[20:]
            # self.print(f"Sent request {request_id}")
            self.queue.put_nowait(('batch_orders_modify', [request_id, chunk]))
            # time_start = time.time()
            while self.batch_orders_response.get(request_id, None) is None:
                try:
                    response = self.queue_response.get_nowait()
                    # self.print(f"Response: {response}")
                    self.batch_orders_response.update(response)
                except Exception:
                    time.sleep(0.0001)
            data = self.batch_orders_response.pop(request_id, None)
            self.print(f"Got response {request_id} {self.trend_regime=}")
            response_change.extend(data)
        # print()
            # self.print(f"Response change: {data}")
        restart = self.update_new_orders(response_change, context='change')
        if restart:
            return

        # 2) Then cancel any marked-for-deletion orders to avoid race with placement
        # chunk = []
        # for o in self.bid_orders:
        #     if o.placed and o.to_delete:
        #         chunk.append(o)
        #         self.bid_orders.remove(o)
        # for o in self.ask_orders:
        #     if o.placed and o.to_delete:
        #         chunk.append(o)
        #         self.ask_orders.remove(o)
        # if chunk:
        #     self.queue.put_nowait(('batch_orders_cancel', chunk))

        self.new_orders_check_up()
        self._flush_stale_algo_cancels()

        # self.print(f"Manage orders time: {time.time() - time_start}")


    @try_exc_regular
    def _flush_stale_algo_cancels(self):
        """Cancel old algo client_ids left over from failed placements, AFTER
        the new grid is placed (so coverage isn't dropped before the
        regenerated order goes up). Cancel of a never-placed id is a harmless
        no-op on OKX."""
        if not self._stale_algo_cancel_ids:
            return
        for cid in self._stale_algo_cancel_ids:
            self.client.cancel_trigger_algo_order(client_id=cid)
        self._stale_algo_cancel_ids = []

    @try_exc_regular
    def _manage_algo_order(self, o: Order):
        # Atomic claim: only one concurrent manage cycle may place/amend a
        # given client_id (see __init__._algo_inflight). Claimed id is freed
        # in finally; a failed place regenerates the id inside the inner body,
        # so the next cycle claims the NEW id cleanly.
        cid = int(o.client_id)
        with self._algo_inflight_lock:
            if cid in self._algo_inflight:
                return
            self._algo_inflight.add(cid)
        try:
            self._manage_algo_order_inner(o)
        finally:
            with self._algo_inflight_lock:
                self._algo_inflight.discard(cid)

    @try_exc_regular
    def _manage_algo_order_inner(self, o: Order):
        """Place/amend a single OKX algo order and sync local flags from the
        response (the regular batch flow can't carry algo orders).
        trigger_open  -> ordType 'trigger' (direction from trigger_ref_last_px side)
        trigger_close -> 'stop_loss' (conditional, reduceOnly: buy fires on rise,
                         sell fires on fall - same as the legacy sim rule)."""
        if not o.placed:
            algo_type = 'trigger' if o.order_subtype == 'trigger_open' else 'stop_loss'
            resp = self.client.place_trigger_algo_order(
                o.order_side, o.size, o.trigger_price, o.client_id, type=algo_type) or {}
            self._apply_algo_place_resp(o, resp)
        elif o.to_change:
            resp = self.client.amend_trigger_algo_order(
                o.trigger_price, o.size, client_id=o.client_id) or {}
            data = (resp.get('data') or [{}])[0]
            if resp.get('code') == '0' and data.get('sCode', '0') == '0':
                o.to_change = False
                self.sent_orders_exp_px[int(o.client_id)] = {'price': o.trigger_price,
                                                             'reason': o.order_subtype,
                                                             'timestamp': time.time()}
            else:
                # Amend can fail permanently (side is not amendable, order
                # already triggered/cancelled on the exchange, etc.). The old
                # code only logged -> o.to_change stayed True and the same
                # doomed amend retried every cycle forever. Recover like a
                # failed placement: drop the old id (deferred cancel after the
                # grid is up), take a fresh id, clean place on the next cycle.
                # Race note: if the amend failed because the order just
                # EXECUTED, the fill event removes it from the web lists
                # before the next manage cycle, so the re-place won't happen;
                # a leftover duplicate would be swept by the algo ghost-check.
                self.print(f"ALGO amend FAILED {o.order_subtype} cl_id={o.client_id}: {resp} "
                           f"-> re-place with fresh id")
                self._stale_algo_cancel_ids.append(o.client_id)
                o.client_id = self.order_web_counter.get_client_id()
                o.placed = False
                o.to_change = False

    @try_exc_regular
    def _apply_algo_place_resp(self, o: Order, resp: dict):
        """Sync local flags from a place-algo response. Shared by the sequential
        sync path (_manage_algo_order_inner) and the concurrent async path
        (_place_algo_grid_async) so both apply IDENTICAL success/fail/retry
        logic. Always called on the event loop (no concurrency on this state)."""
        resp = resp or {}
        data = (resp.get('data') or [{}])[0]
        if resp.get('code') == '0' and data.get('sCode', '0') == '0':
            o.placed = True
            o.order_id = data.get('algoId', '')
            # Label the future fill: _update_trigger_orders resolves
            # reason/expect_price/ping for the deal from this map.
            self.sent_orders_exp_px[int(o.client_id)] = {'price': o.trigger_price,
                                                         'reason': o.order_subtype,
                                                         'timestamp': time.time()}
        else:
            # Place failed (e.g. 51000/51016 'already exists'). Re-sending the
            # SAME client_id loops the same error forever and trips the "too many
            # errors -> clearing order web" storm.
            self.print(f"ALGO place FAILED {o.order_subtype} cl_id={o.client_id}: {resp}")
            o.place_attempts += 1
            # Cancel the old id after the new grid is placed: if it failed because
            # the order is actually resting (51016), this clears the duplicate the
            # regenerated order would leave.
            self._stale_algo_cancel_ids.append(o.client_id)
            if o.place_attempts >= 3:
                # Give up after 3 tries — drop it from the web so a non-id failure
                # can't storm forever (no num>3 guard on the algo path).
                self.print(f"ALGO place GAVE UP after {o.place_attempts} "
                           f"tries {o.order_subtype} cl_id={o.client_id}")
                if o in self.bid_orders:
                    self.bid_orders.remove(o)
                elif o in self.ask_orders:
                    self.ask_orders.remove(o)
            else:
                # Fresh id so the next attempt is a clean placement, not a same-id
                # collision. (We do NOT mark it placed: the old id could belong to
                # an already-executed/cancelled order.)
                o.client_id = self.order_web_counter.get_client_id()

    @try_exc_async
    async def _place_algo_grid_async(self, orders: list):
        """Arm a batch of NEW (not-yet-placed) trigger-algo orders CONCURRENTLY
        (asyncio.gather) instead of one sync REST per order — ~8x faster ladder
        arming (stress test 2026-06-22: 10 concurrent ~70ms vs ~600ms, no
        rate-limit). I/O is concurrent; response/state processing is sequential
        below (on the event loop), so there is NO concurrency on Python-side
        state. The in-flight guard (set+lock) is preserved: each client_id is
        claimed before the gather and freed in finally, so a parallel manage
        cycle can't double-place the same id.
        NB: do NOT per-id cancel a just-placed concurrent order — exchange
        propagation lag leaves some un-cancelable for ~100ms (stress test). The
        bot only cancels on a LATER rebuild cycle (seconds away), so this is safe;
        any leftover is swept by the algo ghost-check."""
        claimed = []
        for o in orders:
            if o.placed:
                continue
            cid = int(o.client_id)
            with self._algo_inflight_lock:
                if cid in self._algo_inflight:
                    continue
                self._algo_inflight.add(cid)
            claimed.append((o, cid))
        if not claimed:
            return
        try:
            coros = []
            for o, _cid in claimed:
                algo_type = 'trigger' if o.order_subtype == 'trigger_open' else 'stop_loss'
                coros.append(self.client.place_trigger_algo_order_async(
                    o.order_side, o.size, o.trigger_price, o.client_id, type=algo_type))
            results = await asyncio.gather(*coros, return_exceptions=True)
            for (o, _cid), resp in zip(claimed, results):
                if isinstance(resp, Exception):
                    self.print(f"ALGO async place EXC cl_id={o.client_id}: {resp!r}")
                    resp = {}
                self._apply_algo_place_resp(o, resp)
        finally:
            with self._algo_inflight_lock:
                for _o, cid in claimed:
                    self._algo_inflight.discard(cid)

    @try_exc_regular
    def _cancel_orders_mixed(self, orders: list):
        """Cancel a mixed order list: algo orders via the OKX algo endpoint
        (batch_orders_cancel can't touch them), the rest via the batch queue."""
        regular = []
        for o in orders:
            if o.is_algo_order:
                if o.placed and not o.executed:
                    self.client.cancel_trigger_algo_order(client_id=o.client_id)
            else:
                regular.append(o)
        if regular:
            self.queue.put_nowait(('batch_orders_cancel', regular))

    @try_exc_regular
    def update_new_orders(self, response, context: str = 'place'):
        num = 0
        for order in response:
            if num > 3:
                self._cancel_orders_mixed(self.bid_orders + self.ask_orders)
                self.bid_orders = []
                self.ask_orders = []
                self.print(f"Too many errors placing orders, clearing order web")
                return True
            for o in self.bid_orders:
                if str(o.client_id) == order.get('clOrdId', None):
                    if order['sCode'] == '0':
                        o.placed = True
                        if context == 'change':
                            o.to_change = False
                            # self.print(f"Order {o.order_side} {o.price} {o.size} changed")
                        o.order_id = order['ordId']
                        o.timestamp = pd.Timestamp(float(order['ts']) / 1000)
                        # ping-fix: web limits never had sent_orders_exp_px
                        # entries -> insert_deal got {'timestamp': 0} and ping
                        # became the raw fill epoch. Record place-ack time
                        # (seconds, matching time.time() writers) so ping =
                        # place->fill dwell; refreshed on amend (re-quote).
                        self.sent_orders_exp_px[int(o.client_id)] = {
                            'price': o.price, 'reason': o.order_subtype,
                            'timestamp': float(order['ts']) / 1000}
                        break
                    else:
                        num += 1
                        self.bid_orders.remove(o)
                        self.print(f"Error placing bid order {o.client_id}: {order}")
                        break
            for o in self.ask_orders:
                if str(o.client_id) == order.get('clOrdId', None):
                    if order['sCode'] == '0':
                        o.placed = True
                        if context == 'change':
                            o.to_change = False
                            # self.print(f"Order {o.order_side} {o.price} {o.size} changed")
                        o.order_id = order['ordId']
                        o.timestamp = pd.Timestamp(float(order['ts']) / 1000)
                        # ping-fix: see bid branch above.
                        self.sent_orders_exp_px[int(o.client_id)] = {
                            'price': o.price, 
                            'reason': o.order_subtype,
                            'timestamp': float(order['ts']) / 1000}
                        break
                    else:
                        num += 1
                        self.ask_orders.remove(o)
                        self.print(f"Error placing ask order {o.client_id}: {order}")
                        break
            # if num > 0:
            #     loop = asyncio.get_event_loop()
            #     loop.create_task(self.check_ghost_orders(self.queue, loop))
            # if order['side'] == 'buy' and order['status'] in [OrderStatus.NEW, OrderStatus.PROCESSING]:
            #     for o in self.bid_orders:
            #         if o.price == order['expect_price']:
            #             o.placed = True
            #             o.order_id = order['order_id']
            #             break
            # elif order['side'] == 'sell' and order['status'] in [OrderStatus.NEW, OrderStatus.PROCESSING]:
            #     for o in self.ask_orders:
            #         if o.price == order['expect_price']:
            #             o.placed = True
            #             o.order_id = order['order_id']
            #             break

    def new_orders_check_up(self):
        # num_not_placed = 0
        bid_orders_to_check = self.bid_orders[:10] if not self.trend_regime else self.bid_orders
        ask_orders_to_check = self.ask_orders[:10] if not self.trend_regime else self.ask_orders
        for o in bid_orders_to_check:
            if not o.placed and not o.is_algo_order:
                # num_not_placed += 1
                self.bid_orders.remove(o)
                self.print(f"Order {o.order_side} {o.price} {o.size} not placed")
        for o in ask_orders_to_check:
            if not o.placed and not o.is_algo_order:
                # num_not_placed += 1
                self.ask_orders.remove(o)
                self.print(f"Order {o.order_side} {o.price} {o.size} not placed")
        # if num_not_placed > 1:
        #     if len(self.bid_orders + self.ask_orders) > 0:
        #         self.queue.put_nowait(('batch_orders_cancel', self.bid_orders + self.ask_orders))
        #     self.bid_orders = []
        #     self.ask_orders = []
        #     self.batch_orders_response = {}

    def cleanup(self, exit_reason="Unknown"):
        """Cleanup function that runs on exit"""
        try:
            self.print(f"Starting cleanup - Exit reason: {exit_reason}")
            
            # Set running flag to False to stop the main loop
            self.running = False
            
            # Send shutdown notification
            shutdown_message = f"MMBot shutting down\n"
            shutdown_message += f"Datetime: {str(datetime.datetime.now()).split('.')[0]}\n"
            shutdown_message += f"Exit reason: {exit_reason}\n"
            shutdown_message += f"ENV: {self.telegram.env}"
            
            # Try to send via async first, fallback to sync
            try:
                asyncio.create_task(self.telegram.async_send_message(shutdown_message, TG_Groups.Alerts))
            except Exception:
                self.telegram.send_message(shutdown_message, TG_Groups.Alerts)
            
            # Close database connection
            if hasattr(self, 'db'):
                self.db.close()
                self.print("Database connection closed")
            
            # Cancel all orders if client is available
            if hasattr(self, 'client'):
                try:
                    if len(self.bid_orders + self.ask_orders) > 0:
                        self._cancel_orders_mixed(self.bid_orders + self.ask_orders)
                    self.bid_orders = []
                    self.ask_orders = []
                    self.print("All orders cancelled")
                except Exception as e:
                    self.print(f"Error cancelling orders: {e}")
                
                # Close client connections
                try:
                    self.client.close()
                    self.print("Client connections closed")
                except Exception as e:
                    self.print(f"Error closing client: {e}")
            
            self.print("Cleanup completed successfully")
            
        except Exception as e:
            self.print(f"Error during cleanup: {e}")
            traceback.print_exc()

    @try_exc_regular
    def run(self):
        self.queue = asyncio.Queue()
        self.queue_response = asyncio.Queue()
        # IMPORTANT: Fetch ALL historical data BEFORE starting client
        # This prevents race conditions with websocket candle updates
        self.print("=== Fetching historical data BEFORE starting client ===")
        self.historical_data_ready = False  # Flag to prevent candle appending
        
        self.historical_df = self.initialize_historical_data()
        self.client.run(self.queue, self.queue_response)
        # Update client candles before starting
        # self.client.candles = self.historical_candles
        
        # NOW start client (websocket connections)
        self.print("=== Starting client with historical data ready ===")
        self.historical_data_ready = True  # Allow candle appending now
        # time.sleep(5)
        self.calculate_indicators_on_init()
        
        # Step 4: Calculate indicators (with missed candle update if > 1s)
        self.run_modules()
        df = self.prediction_module.compute_data_df
        self.prediction = self.prediction_module.predict(len(df['short']) - 1)
        self._write_prediction_to_cache(len(df['short']) - 1, self.prediction)
        # time.sleep(3)
        orders = self.client._get_all_orders()
        num_orders = len(orders)
        tot_size = sum([-o['expect_amount_coin'] if o['side'] == 'sell' else o['expect_amount_coin'] for o in orders.values()])
        self.telegram.send_start_message(settings, self.client, num_orders, tot_size)
        db = Database(settings['COIN'])
        db.send_daily_report_to_telegram(self.client.fee_maker, self.client.fee_taker)
        db.close()
        # while True:
            # if self.client.new_candle:
            #     self.client.new_candle = False
            #     asyncio.run(self.count_order_web())
            # loop = asyncio.get_event_loop()
            # loop.create_task(self.check_ghost_orders(self.queue, loop))
        time.sleep(86400)
        

def signal_handler(signum, frame):
    """Handle system signals for graceful shutdown"""
    signal_name = signal.Signals(signum).name
    print(f"\nReceived signal {signal_name} ({signum})")
    if hasattr(signal_handler, 'bot'):
        signal_handler.bot.cleanup(f"Signal {signal_name}")
    sys.exit(0)

def atexit_handler():
    """Handle normal program exit"""
    if hasattr(atexit_handler, 'bot'):
        atexit_handler.bot.cleanup("Normal exit")

if __name__ == "__main__":
    bot = MMBot()
    
    # Register cleanup handlers
    signal_handler.bot = bot
    atexit_handler.bot = bot
    
    # Register signal handlers for graceful shutdown
    signal.signal(signal.SIGINT, signal_handler)   # Ctrl+C
    signal.signal(signal.SIGTERM, signal_handler)  # Termination signal
    signal.signal(signal.SIGQUIT, signal_handler)  # Quit signal
    
    # Register atexit handler for normal exit
    atexit.register(atexit_handler)
    
    try:
        bot.run()
        while bot.running:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nKeyboard interrupt received")
        bot.cleanup("Keyboard interrupt")
    except Exception as e:
        print(f"\nUnexpected error: {e}")
        bot.cleanup(f"Unexpected error: {e}")
        raise

    