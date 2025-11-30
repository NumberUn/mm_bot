from dataclasses import dataclass
import pandas as pd
import numpy as np
from clients.okx import OKXClient
from prediction_module import PredictionModule
from c_prediction.native import NativePredictionModule
from core.enums import OrderType, Candle, Order, OrderStatus, PredictionResult
from order_web_counter import OrderWebCounter
import traceback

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
from math import isfinite
from prediction_cache import PredictionCacheDB, PredictionCacheManager
from trade_simulator import MarketMakingSimulator
import fcntl
from trade_simulator import get_minimal_indicators_windows
import subprocess




config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']

class MMBot:
    def __init__(self):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.telegram = Telegram()
        self.bid_orders = []
        self.ask_orders = []
        self.candles_count = int(settings['REPLACE_WEB_CANDLES'])
        
        # Step 1-2: Initialize historical data BEFORE creating client
        # This loads/updates the 2-week CSV and prepares candles
        # self._init_historical_data_early()
        self.client = OKXClient(config['OKX'], settings, self)
        
        # Pass preloaded candles to client to avoid fetching from API
        # self.client = OKXClient(config['OKX'], settings, self, candles=self.historical_candles)
        # Initialize prediction module with extremes calculator

        # self.native_prediction_module = NativePredictionModule(
        #     candles=self.client.candles,
        #     extremes_calculator=extremes_calc
        # )
        self.close_on_weak_trend = True if settings['CLOSE_ON_WEAK_TREND'] == "1" else False
        self.min_size = self.client.get_min_size()
        # One-off: compare last-day cached predictions vs freshly computed
        # try:
        #     self._compare_cached_predictions_last_day()
        # except Exception as e:
        #     self.print(f"Initial cache compare skipped: {e}")
        self.running = True
        self.take_profit = float(settings['TAKE_PROFIT'])
        self.pnl_cream = float(settings['PNL_CREAM'])
        self.slippage_treshold = float(settings['SLIPPAGE_TRESHOLD'])
        self.pnl_step = float(settings['PNL_STEP'])
        self.stop_loss = float(settings['STOP_LOSS'])
        self.spread_threshold = float(settings['SPREAD_TRESHOLD'])
        self.web_close_mode = True if settings['WEB_CLOSE_MODE'] == "1" else False
        self.base_fee = 0.0005
        self.replace_web_candles = int(settings['REPLACE_WEB_CANDLES'])
        self.min_size_treshold = self.min_size * float(settings['MIN_SIZE_TRESHOLD'])
            # Order web counter (shared logic with simulator
        self.risk_widen = 1.0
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
        self.stop_loss_price = None
        self.sent_orders_exp_px = {}
        self.trend_regime = False
        self.prediction = None
        self.prediction_native = None
        self.ready = False
        # Dataframe gap check (detect missing candles by time)
        # self.check_order_web()

        # Initialize prediction cache and precompute up to latest df
        # try:
        #     cache_path = self._cache_db_path()
        #     self.cache_manager = PredictionCacheManager(self.prediction_module, self.client, settings, cache_path)
        #     # Ensure cache is up to date using live candles
        #     self.cache_manager.ensure_up_to_date()
        # except Exception as e:
        #     self.print(f"Prediction cache init failed: {e}")

    # =========================================================================
    # HISTORICAL CANDLES CSV MANAGEMENT (2-week rolling window)
    # =========================================================================
  
    def _historical_csv_path(self) -> str:
        """Get path to historical candles CSV file."""
        coin = settings['COIN']
        timeframe = settings['TIMEFRAME']
        sec_mult = settings.get('SECONDARY_MULTIPLIER', '1')
        return f"historical_candles_{coin}_{timeframe}s_secx{sec_mult}.csv"
    
    def load_and_check_historical_csv(self) -> pd.DataFrame:
        """
        Step 1: Check if historical CSV exists and get first/last candle timestamps.
        Returns: (first_ts, last_ts, num_candles) or (None, None, 0) if file doesn't exist.
        """
        csv_path = self._historical_csv_path()
        if not os.path.exists(csv_path):
            self.print(f"Historical CSV not found: {csv_path}")
            return pd.DataFrame()
        df = pd.read_csv(csv_path, index_col=0, on_bad_lines='skip')
        # historical_candles = []
        # for _, row in df.iterrows():
        #     historical_candles.append(Candle([
        #                         int(row.name),
        #                         float(row['open']),
        #                         float(row['high']),
        #                         float(row['low']),
        #                         float(row['close']),
        #                         float(row.get('volume', 0)),
        #                         float(row.get('volume_coin', 0)),
        #                         float(row.get('volume_usd', 0))
        #                     ]))
        df.index = pd.to_datetime(df.index, errors='coerce')
        df = df[df.index.notna()]
        if df.empty:
            self.print(f"Historical CSV is empty: {csv_path}")
            return pd.DataFrame()
        df = df.sort_index()
        
        # Remove duplicate timestamps (keep the last occurrence)
        duplicates_before = len(df)
        df = df[~df.index.duplicated(keep='last')]
        duplicates_removed = duplicates_before - len(df)
        if duplicates_removed > 0:
            self.print(f"Removed {duplicates_removed} duplicate timestamps from CSV")
        
        first_ts = df.index[0]
        last_ts = df.index[-1]
        num_candles = len(df)
        df = self._check_time_gaps_df(df, "CSV", df)
        self.print(f"Historical CSV: {num_candles} candles from {first_ts} to {last_ts}")
        self.print("Last 3 rows DataFrame (oldest first):")
        self.print(df.tail(3).to_string())
        self.print("=" * 80)
        max_rows = 24 * 60 * 60 * 14  # 14 days of 1-second candles
        if len(df) > max_rows:
            # Keep only the most recent rows (last 14 days)
            df = df.iloc[-max_rows:]
            # Rewrite the file with only the recent data
            df.to_csv(csv_path, index=True)
            self.print(f"Reset CSV file: kept only last {len(df)} rows (14 days)")
        return df
    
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
                'volume': float(c.volume),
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
        with open(csv_path, 'w') as file:
            file.write(combined_df.to_csv(index=True))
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
        
    def update_historical_csv_from_api(self, dataframe: pd.DataFrame) -> pd.DataFrame:
        """
        Step 2: Update historical CSV with candles from API.
        Fetches missing candles and ensures we have 2 weeks of data.
        SAVES INCREMENTALLY after each batch to prevent data loss on kill.
        Returns the updated dataframe.
        """
        
        csv_path = self._historical_csv_path()
        two_weeks_seconds = 14 * 24 * 60 * 60  # 14 days in seconds
        timeframe_seconds = int(settings['TIMEFRAME']) if int(settings['TIMEFRAME']) > 0 else 1
        max_candles = two_weeks_seconds // timeframe_seconds
        
        
        # Determine how much to fetch
        now = pd.Timestamp.now(tz='UTC').tz_localize(None)
        timeframe = int(settings['TIMEFRAME'])
        
        # Always work with 14-day window from NOW
        two_weeks_ago = now - pd.Timedelta(days=14)
        target_start_ms = int(two_weeks_ago.timestamp() * 1000)
        now_ms = int(now.timestamp() * 1000)
        
        # OPTIMIZATION: Only read first and last rows to get timestamps, not entire file
        first_ts = None
        last_ts = None
        
                # Read only first row (very fast - just 1 row)
        first_row = pd.read_csv(csv_path, nrows=1, index_col=0, on_bad_lines='skip')
        if len(first_row) > 0:
            first_ts = pd.to_datetime(first_row.index[0], errors='coerce')
        # Read only last row using tail command (very fast)
        last_ts = self._get_last_candle_timestamp(csv_path)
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
            
            # Don't reload entire file - just return None and let caller handle it
            # The file is already updated with gaps filled
        elif first_ts is None or last_ts is None or pd.isna(first_ts) or pd.isna(last_ts):
            # No valid data or all data was too old, fetch fresh
            if first_ts is None:
                self.print(f"No existing data - fetching 14 days fresh")
            else:
                self.print(f"Existing data invalid - fetching 14 days fresh")
            combined_df = self._fetch_candles_incremental(timeframe, 14, csv_path, max_candles,
                                                          start_ms=target_start_ms, end_ms=now_ms,
                                                          dataframe=dataframe)
        else:
            # No existing data - fetch full 14 days
            self.print(f"Creating new CSV: fetching 14 days")
            combined_df = self._fetch_candles_incremental(timeframe, 14, csv_path, max_candles,
                                                          start_ms=target_start_ms, end_ms=now_ms,
                                                          dataframe=dataframe)
        
        # gaps = self._check_gaps_in_dataframe(combined_df)
        # if gaps:
        #     self.print(f"Found {len(gaps)} gaps during initialization, filling...")
        #     # Fill gaps using the same logic as live updates
        #     success, _ = self.fill_csv_gaps(gaps)
        #     if success:
        #         # Don't reload - too expensive. File is updated, that's enough.
        #         self.print(f"Gaps filled in CSV (skipping reload for performance)")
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
        step_in_ms = 300000
        # Collect all candles in memory first
        all_candles = []
        batch_count = 0
        
        total_batches = int((target_end - after) / step_in_ms) + 1
        self.print(f"  Fetching from {pd.to_datetime(after, unit='ms')} to {pd.to_datetime(target_end, unit='ms')} (~{total_batches} batches)")
        after += step_in_ms
        for i in range(total_batches):
            # Fetch one batch
            batch_candles = []
            while not batch_candles:
                try:
                    batch_candles = self.client._candles_request([], '1s', after)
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
                'volume': [float(c.volume) for c in all_candles],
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
            with open(csv_path, 'w') as file:
                file.write(combined_df.to_csv(index=True))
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
            timeframe = int(settings['TIMEFRAME'])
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
            timeframe_seconds = timeframe if timeframe > 0 else 1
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
            if gap_seconds > 1.0:
                if self.ready:
                    self.prediction_module.native_module.candles_df = self.update_historical_csv_from_api(self.prediction_module.native_module.candles_df)
                else:
                    self.historical_df = self.update_historical_csv_from_api(self.historical_df)
                self.print(f"Gap detected: {gap_seconds:.1f}s between {last_ts} and {candle_ts}. Skip updating CSV")
                return
        # Use file locking to prevent race conditions
        with open(csv_path, 'a') as file:
            new_row = pd.DataFrame({
                'open': [float(candle.open)],
                'high': [float(candle.high)],
                'low': [float(candle.low)],
                'close': [float(candle.close)],
                'volume': [float(candle.volume)],
                'volume_coin': [float(candle.volume_coin)],
                'volume_usd': [float(candle.volume_usd)]
            }, index=[candle_ts])
            
            # Fast append - no full file read needed
            new_row.to_csv(csv_path, mode='a', header=False)
    
    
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
                        timeframe_seconds = int(settings['TIMEFRAME']) if int(settings['TIMEFRAME']) > 0 else 1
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
                                            'volume': c.volume,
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
                                            'volume': c.volume,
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
                float(row.get('volume', 0)),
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
        self.historical_df = self.load_and_check_historical_csv()
        
        # Step 2: Update from API
        self.historical_df = self.update_historical_csv_from_api(self.historical_df)
        
        if self.historical_df is None or self.historical_df.empty:
            self.print("ERROR: Failed to load/create historical data!")
            return pd.DataFrame()
        
        # Load candles for client
        # self.historical_candles = self.load_candles_from_csv(historical_df)
        # self.print(f"Loaded {len(self.historical_candles)} candles from CSV")
        return self.historical_df
    
    def update_missing_indicators_incrementally(self, last_candle_ts: pd.Timestamp):
        
        # # Sort candles by timestamp to process in chronological order
        sorted_candles = sorted(
            self.client.candles,
            key=lambda c: int(c.timestamp) if float(c.timestamp) > 1e12 else int(float(c.timestamp) * 1000)
        )
        
        processed_count = 0
        for candle in sorted_candles:
            candle_ts = self._convert_candle_timestamp(candle)
            diff = (int(candle.timestamp) - int(last_candle_ts.timestamp()) * 1000) // 1000
            
            # Skip candles that are older than or equal to last_candle_ts
            if diff <= 0:
                self.client.candles.remove(candle)
                continue
            
            # Now process the current candle (should be exactly 1 second after last_candle_ts)
            if diff == 1:
                self.prediction_module.predict(candle)
                self.client.candles.remove(candle)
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
        extremes_calc = MarketExtremesCalculator(self.client)
        self.prediction_module = PredictionModule(
            candles=self.historical_df,
            extremes_calculator=extremes_calc
        )
        
        # Update with missed candles - fetch from the last candle timestamp to now
        last_candle_ts = self.historical_df.index[-1]
        # added_count = 0
        # # Use loc to slice by timestamp (not iloc which requires integer positions)
        # # Since last_candle_ts is already the last timestamp, this will process from that point onwards
        # for idx, row in self.historical_df.loc[last_candle_ts:].iterrows():
        #     if added_count != 0:
        #         candle = Candle([
        #             int(idx.timestamp() * 1000),
        #             float(row['open']),
        #             float(row['high']),
        #             float(row['low']),
        #             float(row['close']),
        #             float(row['volume']),
        #             float(row['volume_coin']),
        #             float(row['volume_usd'])
        #         ])
        #         self.prediction_module.predict(candle)
        #     added_count += 1
        self.update_missing_indicators_incrementally(last_candle_ts)
        self.ready = True
        # self.print(f"Added {len(self.client.candles)} candles to prediction module")
        
        # now = pd.Timestamp.now(tz='UTC').tz_localize(None)
        # Fetch missing candles FROM THE GAP START (last_candle_ts) to now
        # gap_seconds = (now - last_candle_ts).total_seconds()
        # if gap_seconds != 1:
        #     # Calculate days to fetch - from last_candle_ts to now
        #         # get_candles fetches the most recent N days, so we fetch enough to cover the gap
        #     new_candles = []
        #     while not new_candles:
        #         try:
        #             after = int((time.time() - gap_seconds) * 1000)
        #             self.print(f"Fetching candles from {after} to fill gap {gap_seconds} seconds")
        #             new_candles = self.client._candles_request([], '1s', after)
        #         except Exception as e:
        #             time.sleep(0.05)
        #             continue
        #     # Filter and add only candles AFTER last_candle_ts
        #     added_count = 0
        #     for c in new_candles:
        #         # Handle timestamp that might be in milliseconds (int, float, or string
        #         c_ts = self._convert_candle_timestamp(c)
        #         if c_ts > last_candle_ts:
        #             self.prediction_module.native_module.extend_dataframe_with_candle(c)
        #             # self.client.candles.append(c)
        #             # Also append to CSV
        #             self.append_candle_to_csv(c)
        #             added_count += 1

    def run_modules(self):
        self.print(f"Running modules. {len(self.client.candles)=}")
        
        # Step 4: Calculate indicators (with missed candle update if > 1s)
        
        last_id = int(self.last_executed_order.client_id) if self.last_executed_order else 0
        self.order_web_counter = OrderWebCounter(
            prediction_module=self.prediction_module, 
            settings=settings, 
            maker_fee=self.client.fee_maker,
            taker_fee=self.client.fee_taker,
            min_size=self.client.get_min_size(),
            last_id=int(last_id),
            client=self.client)
        self.print(f"Order web counter initialized")
        self.simulator = MarketMakingSimulator(
            start_balance=self.client.get_balance(),
            exchange_fee_maker=self.client.fee_maker,
            exchange_fee_taker=self.client.fee_taker,
            candles=self.client.candles,
            start_position=self.client.get_position(),
            start_pos_price=self.client.position.get('entry_price', 0),
            lite_mode=False,
            live_mode=True,
            last_executed_order=self.last_executed_order,
            order_web_counter=self.order_web_counter,
            client=self.client
        )
        try:
            self._check_time_gaps_df(self.prediction_module.native_module.candles_df, label="candles_df")
        except Exception as e:
            self.print(f"Gaps check failed: {e}")

    def check_order_web(self):
        lookback = 3 * 120 * 40
        for i in self.client.candles[-lookback:]:
            self.count_order_web(i)

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2025-')[1][:-2], self.file_name, line_number, *args, **kwargs)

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
        timeframe = int(settings.get('TIMEFRAME', 0))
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
                max_candles = 14 * 24 * 60 * 60
                dataframe = self._fetch_candles_incremental(
                    1, 0.01, csv_path, max_candles,
                    start_ms=start_ts, end_ms=end_ts,
                    dataframe=dataframe
                )
        return dataframe
            
    @try_exc_regular
    def get_prediction(self, candle: Candle = None):
        return self.prediction_module.predict(candle)

    # =========================
    # Cached predictions compare (last 1 day)
    # =========================
    def _cache_db_path(self) -> str:
        tf = int(settings['TIMEFRAME'])
        sec_mult = int(settings['SEC_CANDLE_MULTIPLIER'])
        tf_label = '1s' if tf == 0 else (f"{tf}m" if tf < 60 else f"{tf//60}H")
        name = f"pred_cache_{settings['COIN']}_{tf_label}"
        if tf == 0:
            name += f"_secx{sec_mult}"
        return f"{name}.db"

    def _precompute_predictions_cache(self):
        pass

    def _compare_cached_predictions_last_day(self, log_limit: int = 10):
        df = getattr(self.prediction_module, 'candles_df', None)
        if df is None or df.empty:
            return
        cache_path = self._cache_db_path()
        if not os.path.exists(cache_path):
            self.print(f"Prediction cache not found: {cache_path}")
            return
        cutoff = df.index[-1] - pd.Timedelta(days=1)
        # Find first index within last day
        try:
            start_idx = df.index.searchsorted(cutoff)
        except Exception:
            start_idx = max(0, len(df) - 86400)  # fallback ~ last day for 1s tf
        # Ensure enough history for indicators
        start_idx = max(start_idx, self.prediction_module.lookback_size)
        total = 0
        matched = 0
        missing = 0
        mismatches = 0
        logs = []
        with sqlite3.connect(cache_path) as conn:
            for i in range(start_idx, len(df)):
                try:
                    pred = self.prediction_module._predict_single_candle(i)
                except Exception:
                    continue
                ts = df.index[i]
                ts_ms = int(pd.Timestamp(ts).value // 1_000_000)
                row = None
                try:
                    cur = conn.execute(
                        "SELECT volatility_score, trend_strength, resistance, support, bb_upper, bb_lower, atr_upper, atr_lower FROM predictions WHERE ts=?",
                        (ts_ms,)
                    )
                    row = cur.fetchone()
                except Exception:
                    row = None
                total += 1
                if not row:
                    missing += 1
                    if len(logs) < log_limit:
                        logs.append(f"{ts} missing in cache")
                    continue
                vol, trend, res, sup, bb_u, bb_l, atr_u, atr_l = row
                diffs = []
                def _d(name, a, b, tol):
                    try:
                        af = float(a) if a is not None else None
                        bf = float(b) if b is not None else None
                    except Exception:
                        af, bf = a, b
                    if af is None or bf is None:
                        return
                    if abs(af - bf) > tol:
                        self.print(f"{name}:{af:.4f}!={bf:.4f}")
                _d('vol', pred.volatility_score, vol, 0.0001)
                _d('trend', pred.trend_strength, trend, 0.001)
                _d('res', getattr(pred, 'resistance', None), res, 0.1)
                _d('sup', getattr(pred, 'support', None), sup, 0.1)
                _d('bbu', getattr(pred, 'bb_upper', None), bb_u, 0.1)
                _d('bbl', getattr(pred, 'bb_lower', None), bb_l, 0.1)
                _d('atru', getattr(pred, 'atr_upper', None), atr_u, 0.1)
                _d('atrl', getattr(pred, 'atr_lower', None), atr_l, 0.1)
                if diffs:
                    mismatches += 1
                    if len(logs) < log_limit:
                        logs.append(f"{ts}: " + ", ".join(diffs))
                else:
                    self.print(f"{ts} matched")
                    matched += 1
        self.print(f"Cache compare (last 1d): total={total} matched={matched} mismatches={mismatches} missing={missing}")
        for line in logs:
            self.print(f"  {line}")

    @try_exc_async
    async def count_order_web(self, candle: Candle):
        if not self.ready or getattr(self, 'simulator', None) is None:
            return
        # Indicator-driven web (simulator strategy)
        # Try to fetch prediction from cache by timestamp
        # if self.candles_count >= self.replace_web_candles:
        #     self.candles_count = 0
        # else:
        #     self.candles_count += 1
        #     return
        # time_start = time.time()
        # self.prediction = self.cache_manager.get_prediction_for_candle(candle)
        df = self.prediction_module.native_module.candles_df
        last_candle_ts = df.index[-1]
        gap = (int(candle.timestamp) - int(last_candle_ts.timestamp() * 1000)) // 1000
        if gap != 1:
            self.print(f"Candle time gap: {gap} seconds")
            if gap > 1:
                self.update_missing_indicators_incrementally(last_candle_ts)
                return
        self.prediction = self.prediction_module.predict(candle)
        df = self.prediction_module.native_module.candles_df

        # self.print(f"Old prediction time: {time.time() - time_start}")
        # # try:
        # self.print(f"{self.unpack_prediction(self.prediction)}\n")
        # time_start = time.time()
        # self.prediction_native = self.native_prediction_module.predict(candle)
        # self.print(f"Native prediction time: {time.time() - time_start}")
        # self.print(self.unpack_prediction(self.prediction_native))
        # print()
        # except Exception as e:
        #     self.print(f"Native prediction failed: {e}")
        #     self.prediction_native = None

        # return
        # prediction = self.prediction_module.predict(candle)
        # self.print(f"Prediction time: {time.time() - time_start}")
        # return

        if df is None or df.empty:
            self.print(f"No dataframe")
            return [], []
        candle_index = len(df) - 1
        # time_start = time.time()
        self.order_web_counter.update_market_indicators(df=df, candle_index=candle_index)
        # self.print(f"Update market indicators time: {time.time() - time_start}")
        # return
        # prediction = self.client.last_prediction
        # CLOSE POSITION ON WEAK TRENDS
        # if self.close_on_weak_trend:
        #     if prediction.trend_strength < self.order_web_counter.trend_treshold:
        #         await self.close_position(reason='Weak trend')
        #     elif prediction.trend_strength < -self.order_web_counter.trend_treshold:
        #         await self.close_position(reason='Weak trend')
        # Use current orderbook mid
        # ob = self.client.get_orderbook() # TODO: get orderbook from prediction module
        # if not new_candle:
        #     return
        position = float(self.client.get_position())
        # pos_difference = 1 (pos = 100 pos_simulator = 99) (pos = -100 pos_simulator = -101)
        # pos_difference = -1 (pos = 100 pos_simulator = 101) (pos = -100 pos_simulator = -99)
        # if pos > 0:
        #     await self.check_for_takeprofit(ob['bids'][0][0], self.client.position['entry_price'], pos)
        # elif pos < 0:
        #     await self.check_for_takeprofit(ob['asks'][0][0], self.client.position['entry_price'], pos)
        balance_usd = self.client.get_balance()
        # current_price = self.client.get_current_price()
        # time_start = time.time()
        bid_orders, ask_orders, self.trend_regime = self.order_web_counter.create_order_web(
            current_price=float(candle.close),
            current_time=pd.Timestamp.now(),
            last_executed_order=self.simulator.last_executed_order,
            position=position,
            balance=balance_usd,
            prediction=self.prediction,
            bid_orders=self.bid_orders,
            ask_orders=self.ask_orders
        )

            # ask_orders[0].size = min(self.client.fit_size(ask_orders[0].size + pos_difference), self.min_size)
        # self.print(f"Create order web time: {time.time() - time_start}")
        # self.print('\n\nNEW ORDER WEB')
        # for o in ask_orders[::-1]:
        #     self.print(f"{o.order_side}|{o.price}|{o.size}|#{o.index}|chng:{o.to_change}|plc:{o.placed}|cl.id:{o.client_id}|ord.id:{o.order_id}")
        # self.print(f"----- CURRENT PRICE: {candle.close} -----")
        # for o in bid_orders:
        #     self.print(f"{o.order_side}|{o.price}|{o.size}|#{o.index}|chng:{o.to_change}|plc:{o.placed}|cl.id:{o.client_id}|ord.id:{o.order_id}")
        # self.print(f"New order web for candle:")
        # self.print(f"candle.timestamp={pd.to_datetime(int(candle.timestamp), unit='ms')}")
        # self.print(f"{candle.open=}")
        # self.print(f"{candle.high=}")
        # self.print(f"{candle.low=}")
        # self.print(f"{candle.close=}")
        # self.print(f"{candle.volume=}")
        # self.print(f"{candle.volume_coin=}")
        # self.print(f"{candle.volume_usd=}\n")
        # self.print(f"{self.unpack_prediction(prediction)}")
        # for o in bid_orders:
        #     self.print(f"{o.order_side} px:{o.price} sz:{o.size} type:{o.order_subtype} #{o.index} to_change:{o.to_change} placed:{o.placed} client_id:{o.client_id} order_id:{o.order_id}")
        # for o in ask_orders:
        #     self.print(f"{o.order_side} px:{o.price} sz:{o.size} type:{o.order_subtype} #{o.index} to_change:{o.to_change} placed:{o.placed} client_id:{o.client_id} order_id:{o.order_id}")
        # print('\n\n')
        # if to_delete:
        #     self.client.cancel_all_orders()
        #     self.bid_orders = []
        #     self.ask_orders = []
        #     return
        if bid_orders == self.bid_orders and ask_orders == self.ask_orders:
            # self.print(f"No changes in order web")
            # self.simulator.simulate_candle(candle, prediction, df, candle_index, live_mode=True)
            return
        if bid_orders or ask_orders:
            if self.trend_regime:
                if abs(position) < self.min_size_treshold:
                    if len(self.bid_orders + self.ask_orders) > 0:
                        self.queue.put_nowait(('batch_orders_cancel', self.bid_orders + self.ask_orders))
                    self.bid_orders = []
                    self.ask_orders = []
                    self.batch_orders_response = {}
            # self.print(f"New candle web {candle.timestamp}")
            # self.client.cancel_all_orders()
            else:
                pos_simulator = self.simulator.position.total_size
                pos_difference = position - pos_simulator
                if pos_difference > 0: # TODO: check if this is needed
                    ask_orders[0].size = self.client.fit_size(ask_orders[0].size + pos_difference)
                    # bid_orders[0].size = min(self.client.fit_size(bid_orders[0].size - pos_difference), self.min_size)
                elif pos_difference < 0:
                    bid_orders[0].size = self.client.fit_size(bid_orders[0].size - pos_difference)
            self.bid_orders = bid_orders
            self.ask_orders = ask_orders
            await self.manage_orders()
        elif not bid_orders and not ask_orders:
            if self.min_size_treshold > abs(self.client.get_position()):
                if len(self.bid_orders + self.ask_orders) > 0:
                    self.queue.put_nowait(('batch_orders_cancel', self.bid_orders + self.ask_orders))
                self.bid_orders = []
                self.ask_orders = []
                self.batch_orders_response = {}
        # time_start = time.time()
        # self.simulator.simulate_candle(candle, prediction, df, candle_index, live_mode=True)
        # self.print(f"Simulator time: {time.time() - time_start}")
        # self.queue.put_nowait(('batch_orders_cancel', self.bid_orders + self.ask_orders))
        # quit()
            # self.client.cancel_all_orders()

    @try_exc_async
    async def close_position(self, orderbook, reason: str = 'Unknown'):
        self.order_web_counter.first_bid_price = 0
        self.order_web_counter.first_ask_price = 0
        self.last_executed_order = None
        client_id = self.order_web_counter.get_client_id()
        if self.client.get_position() > 0:
            exp_price = orderbook['bids'][0][0]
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
        elif self.client.get_position() < 0:
            exp_price = orderbook['asks'][0][0]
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
            self.queue.put_nowait(('batch_orders_cancel', self.bid_orders + self.ask_orders))
        self.bid_orders = []
        self.ask_orders = []
        self.batch_orders_response = {}
        self.client.position['top_pnl'] = 0
        self.client.position['entry_price'] = 0
        self.stop_loss_price = None
        
    @try_exc_async
    async def check_stop_loss(self, orderbook, position):
        entry_price = position['entry_price']
        size = position['amount']
        # top_pnl = position['top_pnl']
        if size > 0:
            price = orderbook['bids'][0][0]
            # pnl = (price - entry_price) * size
            # if self.stop_loss_price and price <= self.stop_loss_price:
            #     await self.close_position(reason='PNL limit reached')
            #     return True
            # limit_pnl = abs(size) * price * self.base_fee * self.pnl_step
            # # Update top pnl if we made a new high
            # if pnl > limit_pnl and pnl > top_pnl:
            #     self.client.position['top_pnl'] = pnl
            #     self.print(f"Top PNL upd: pnl:{round(pnl, 2)} px:{round(price, 2)}")
            #     # Target PnL for the whole position
            #     target_pnl = self.pnl_cream * pnl
            #     stop_loss_price = entry_price - target_pnl / max(size, 1e-12)
            #     self.stop_loss_price = stop_loss_price
            #     return False
            stop_loss_price = (1 - self.stop_loss) * entry_price
            if price <= stop_loss_price:
                await self.close_position(orderbook, reason='Stop loss reached')
                return True
        elif size < 0:
            price = orderbook['asks'][0][0]
            # limit_pnl = abs(size) * price * self.base_fee * self.pnl_step
            # pnl = (entry_price - price) * abs(size)
            # if self.stop_loss_price and price >= self.stop_loss_price:
            #     await self.close_position(reason='PNL limit reached')
            #     return True
            # # Update top pnl if we made a new high
            # if pnl > limit_pnl and pnl > top_pnl:
            #     self.client.position['top_pnl'] = pnl
            #     # Target PnL for the whole position
            #     target_pnl = self.pnl_cream * pnl
            #     stop_loss_price = entry_price + target_pnl / max(abs(size), 1e-12)
            #     self.stop_loss_price = stop_loss_price
            #     return False
            stop_loss_price = (1 + self.stop_loss) * entry_price
            if price >= stop_loss_price:
                await self.close_position(orderbook, reason='Stop loss reached')
                return True
        return False

    @try_exc_async
    async def check_take_profit(self, orderbook, position):
        size = position['amount']
        # self.print(f"check_take_profit {size=} {position=}")
        # self.print(f"{self.take_profit_order=}")
        price = (orderbook['bids'][0][0] + orderbook['asks'][0][0]) / 2
        if size < 0:
            take_profit_price = position['entry_price'] * (1 - self.take_profit)
            take_profit_price = self.client.fit_price(take_profit_price)
            # self.print(f"{take_profit_price=}")
            if price * 1.004 > take_profit_price > price * 0.996:
                if take_profit_price != self.take_profit_order['price'] or abs(size) != self.take_profit_order['size']:
                    client_id = self.order_web_counter.get_client_id()
                    self.queue.put_nowait(('create_order', 
                                                {'price': take_profit_price, 
                                                'size': abs(size), 
                                                'side': OrderType.BID,
                                                'client_id': client_id,
                                                'reduceOnly': True}))
                    # resp = await self.client.create_order(price, size, 'sell', 'limit')
                    self.print(f"Replaced take profit order {client_id}")
                    if self.take_profit_order['client_id']:
                        self.queue.put_nowait(('cancel_order', {'client_id': self.take_profit_order['client_id'],
                                                        'order_id': self.take_profit_order['order_id']}))
                    self.take_profit_order = {'client_id': client_id, 
                                            'price': take_profit_price, 
                                            'size': abs(size), 
                                            'side': 'buy'}
                    return client_id
        elif size > 0:
            take_profit_price = position['entry_price'] * (1 + self.take_profit)
            take_profit_price = self.client.fit_price(take_profit_price)
            # self.print(f"{take_profit_price=}")
            if price * 1.004 > take_profit_price > price * 0.996:
                if take_profit_price != self.take_profit_order['price'] or abs(size) != self.take_profit_order['size']:
                    client_id = self.order_web_counter.get_client_id()
                    self.queue.put_nowait(('create_order', 
                                                {'price': take_profit_price, 
                                                'size': abs(size), 
                                                'side': OrderType.ASK, 
                                                'client_id': client_id,
                                                'reduceOnly': True}))
                    # resp = await self.client.create_order(price, size, 'buy', 'limit')
                    self.print(f"Replaced take profit order {client_id}")
                    if self.take_profit_order['client_id']:
                        self.queue.put_nowait(('cancel_order', {'client_id': self.take_profit_order['client_id'],
                                                            'order_id': self.take_profit_order['order_id']}))
                    self.take_profit_order = {'client_id': client_id, 
                                            'price': take_profit_price, 
                                            'size': abs(size), 
                                            'side': 'sell'}
                    return client_id
        return None

    @try_exc_async
    async def check_for_takeprofit(self, price, entry_price, size):
        if size > 0:
            take_profit_price = entry_price * (1 + self.take_profit)
            if price >= take_profit_price:
                await self.close_position(reason='Take profit')
                message = f"Take profit reached for {size} {entry_price} {price}"
                self.telegram.send_message(message, TG_Groups.MainGroup)
                self.print(message)
        elif size < 0:
            take_profit_price = entry_price * (1 - self.take_profit)
            if price <= take_profit_price:
                await self.close_position(reason='Take profit')
                message = f"Take profit reached for {size} {entry_price} {price}"
                self.telegram.send_message(message, TG_Groups.MainGroup)
                self.print(message)

    @try_exc_async
    async def check_for_triggers(self, orderbook, position):
        # self.print(f"check_for_triggers {orderbook=} {position=}")
        # POSITION FORMAT FROM EXCHANGE CLIENT
        # {'side': 'NONE',
        # 'amount_usd': 0,
        # 'amount': 0,
        # 'entry_price': 0,
        # 'pnl': 0,
        # 'timestamp': 0,
        # 'last_entry_price': 0,
        # 'last_timestamp': 0,
        # 'top_pnl': 0}
        pos = position.get('amount', 0)
        if not self.bid_orders and not self.ask_orders and pos == 0:
            return
        await self.check_stop_loss(orderbook, position)
        if not self.trend_regime:
            return
        price = orderbook['asks'][0][0]
        for o in self.bid_orders:
            if o.trigger_price != None:
            #     if not self.web_close_mode:
            #         if self.last_sent_order and self.last_sent_order.order_side == o.order_side:
            #             if self.order_web_counter.trade_params:
            #                 bid_spread = self.order_web_counter.trade_params['bid_spread'] * self.spread_threshold
            #                 if self.last_sent_order.price * (1 + bid_spread) >= o.price:
            #                     if pos > 0:
            #                         continue
                if o.trigger_price <= price and not o.placed:
                    # self.last_sent_order = o
                    # if price * (1 - self.slippage_treshold) < o.trigger_price:
                    o.placed = True
                    self.queue.put_nowait(('create_order', 
                                        {'price': 0, 
                                        'size': o.size, 
                                        'side': OrderType.BID, 
                                        'client_id': o.client_id,
                                        'reduceOnly': False}))
                    # ord_id = await self.client.create_order(o.trigger_price, o.size, 'buy', 'market')
                    self.print(f"Trigger price {o.trigger_price} reached for order {o.client_id}")
                    self.sent_orders_exp_px[o.client_id] = {'price': o.trigger_price,
                                        'reason': 'Trigger price reached',
                                        'timestamp': time.time()}
                    # else:
                    #     message = f"Trigger price missed for {o.order_side} {o.trigger_price} {price=}"
                    #     self.telegram.send_message(message, TG_Groups.Alerts)
                    #     self.print(message)
                    self.bid_orders.remove(o)
                    if o.order_subtype.startswith('trigger'):
                        self.client.position['top_pnl'] = 0
        price = orderbook['bids'][0][0]
        for o in self.ask_orders:
            if o.trigger_price != None:
            #     if not self.web_close_mode:
            #         if self.last_sent_order and self.last_sent_order.order_side == o.order_side:
            #             if self.order_web_counter.trade_params:
            #                 ask_spread = self.order_web_counter.trade_params['ask_spread'] * self.spread_threshold
            #                 if self.last_sent_order.price * (1 - ask_spread) <= o.price:
            #                     if pos < 0:
            #                         continue
                if o.trigger_price >= price and not o.placed:
                    # if price * (1 + self.slippage_treshold) > o.trigger_price and not o.placed:
                    # self.last_sent_order = o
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
                    # else:
                    #     message = f"Trigger price missed for {o.order_side} {o.trigger_price} {price=}"
                    #     self.telegram.send_message(message, TG_Groups.Alerts)
                    #     self.print(message)
                    self.ask_orders.remove(o)
                    if o.order_subtype.startswith('trigger'):
                        self.client.position['top_pnl'] = 0
        # if self.web_close_mode:
        #     return
        # await self.check_take_profit(orderbook, position)
    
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

    @try_exc_regular
    def get_last_order(self):
        db = Database()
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

    @try_exc_async
    async def update_order_web(self, deal):
        # if self.web_close_mode:
        #     return
        # Anchor last executed order for shared web logic
        fully_executed = deal['status'] == OrderStatus.FULLY_EXECUTED
        if deal['order_type'] != 'limit':
            return
        if deal['client_id'] == '':
            client_id = 0
        else:
            client_id = int(deal['client_id'])
        if deal['side'] == 'buy':
            for o in self.bid_orders:
                if o.client_id == client_id:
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
        # Rebuild/expand web from shared logic using latest state
        df = self.prediction_module.native_module.candles_df
        if df is not None and not df.empty:
            self.order_web_counter.update_market_indicators(df=df, candle_index=len(df) - 1)
        position_btc = float(self.client.get_position())

        self.bid_orders, self.ask_orders = self.order_web_counter.expand_web_side(
                        OrderType.BID if deal['side'] == 'buy' else OrderType.ASK, 
                        deal['factual_amount_coin'],
                        deal['factual_price'], 
                        deal['timestamp'], 
                        position_btc,
                        self.bid_orders,
                        self.ask_orders)
        # self.print('\nEXPANDED ORDER WEB')
        # for o in self.ask_orders[::-1]:
        #     self.print(f"{o.order_side}|{o.price}|{o.size}|#{o.index}|chng:{o.to_change}|plc:{o.placed}|cl.id:{o.client_id}|ord.id:{o.order_id}")
        # self.print(f"----- CURRENT PRICE: {deal['factual_price']} -----")
        # for o in self.bid_orders:
        #     self.print(f"{o.order_side}|{o.price}|{o.size}|#{o.index}|chng:{o.to_change}|plc:{o.placed}|cl.id:{o.client_id}|ord.id:{o.order_id}")
        # self.print(f"Updated order web:")
        for o in self.bid_orders + self.ask_orders:
            if not o.placed and not o.is_algo_order:
                self.queue.put_nowait(('create_order', {'price': o.price, 'size': o.size, 'side': o.order_side, 'client_id': o.client_id, 'reduceOnly': False}))
                o.placed = True
                self.print(f"Expanded web for: {o.order_side} px:{round(o.price, 2)} sz:{round(o.size, 5)}")
            # self.print(f"{o.order_side} px:{round(o.price, 2)} sz:{round(o.size, 5)} tg.px:{round(o.trigger_price, 2)}")
        # print('\n\n')

    @try_exc_async
    async def manage_orders(self):
        orders_to_place: list[Order] = []
        orders_to_change: list[Order] = []
        for o in self.bid_orders[:10] + self.ask_orders[:10]:
            if not o.is_algo_order:
                if not o.placed:
                    orders_to_place.append(o)
                elif o.placed and o.to_change:
                    orders_to_change.append(o)

        for o in self.bid_orders[10:] + self.ask_orders[10:]:
            if not o.is_algo_order:
                if not o.placed:
                    orders_to_place.append(o)
                elif o.placed and o.to_change:
                    orders_to_change.append(o)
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
                except:
                    time.sleep(0.0001)
            data = self.batch_orders_response.pop(request_id, None)
                # await asyncio.sleep(0.0001)
            # self.print(f"Time: {time.time() - time_start}")
            response_place.extend(data)
            # self.print(f"Response place: {data}")
        # Place algo orders individually (OKX algo endpoint)
        self.update_new_orders(response_place, context='place')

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
                except:
                    time.sleep(0.0001)
            data = self.batch_orders_response.pop(request_id, None)
            # self.print(f"Got response {request_id}")
            response_change.extend(data)
        # print()
            # self.print(f"Response change: {data}")
        self.update_new_orders(response_change, context='change')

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

        # self.print(f"Manage orders time: {time.time() - time_start}")


    @try_exc_regular
    def update_new_orders(self, response, context: str = 'place'):
        for order in response:
            for o in self.bid_orders:
                if str(o.client_id) == order.get('clOrdId', None):
                    if order['sCode'] == '0':
                        o.placed = True
                        if context == 'change':
                            o.to_change = False
                            # self.print(f"Order {o.order_side} {o.price} {o.size} changed")
                        o.order_id = order['ordId']
                        o.timestamp = pd.Timestamp(float(order['ts']) / 1000)
                        break
                    else:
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
                        break
                    else:
                        self.ask_orders.remove(o)
                        self.print(f"Error placing ask order {o.client_id}: {order}")
                        break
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
        for o in self.bid_orders:
            if not o.placed and not o.is_algo_order:
                # num_not_placed += 1
                self.bid_orders.remove(o)
                self.print(f"Order {o.order_side} {o.price} {o.size} not placed")
        for o in self.ask_orders:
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
            except:
                self.telegram.send_message(shutdown_message, TG_Groups.Alerts)
            
            # Close database connection
            if hasattr(self, 'db'):
                self.db.close()
                self.print("Database connection closed")
            
            # Cancel all orders if client is available
            if hasattr(self, 'client'):
                try:
                    if len(self.bid_orders + self.ask_orders) > 0:
                        self.queue.put_nowait(('batch_orders_cancel', self.bid_orders + self.ask_orders))
                    self.bid_orders = []
                    self.ask_orders = []
                    self.batch_orders_response = {}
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
        # time.sleep(3)
        orders = self.client._get_all_orders()
        num_orders = len(orders)
        tot_size = sum([-o['expect_amount_coin'] if o['side'] == 'sell' else o['expect_amount_coin'] for o in orders.values()])
        self.telegram.send_start_message(settings, self.client, num_orders, tot_size)
        while True:
            # if self.client.new_candle:
            #     self.client.new_candle = False
            #     asyncio.run(self.count_order_web())
            time.sleep(0.01)
        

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

    