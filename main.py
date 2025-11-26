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
        self._init_historical_data_early()
        
        # Pass preloaded candles to client to avoid fetching from API
        self.client = OKXClient(config['OKX'], settings, self, candles=self.historical_candles)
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
    
    def _init_historical_data_early(self):
        """
        Early initialization of historical data, called before OKXClient creation.
        This runs without needing the client to exist yet.
        """
        
        print(f"{datetime.datetime.now()} main: === Early Historical Data Init ===")
        
        # Calculate required candles - 2 weeks worth
        sec_mult = int(settings.get('SECONDARY_MULTIPLIER', '1'))
        two_weeks_seconds = 14 * 24 * 60 * 60
        min_required_candles = two_weeks_seconds
        
        # Get lookback_size for reference
        lookback_size, _ = get_minimal_indicators_windows(int(settings['TIMEFRAME']), sec_mult)
        
        # Check if CSV exists and has enough data
        csv_path = self._historical_csv_path()
        
        self.historical_candles = []
        
        if os.path.exists(csv_path):
            try:
                df = pd.read_csv(csv_path, index_col=0, on_bad_lines='skip')
                df.index = pd.to_datetime(df.index, errors='coerce')
                df = df[df.index.notna()]
                df = df.sort_index()
                
                if len(df) > 0:
                    last_ts = df.index[-1]
                    now = pd.Timestamp.now()
                    gap_seconds = (now - last_ts).total_seconds()
                    
                    print(f"{datetime.datetime.now()} main: CSV has {len(df)} candles (need {min_required_candles}), last: {last_ts}")
                    print(f"{datetime.datetime.now()} main: Gap from last candle: {gap_seconds:.0f} seconds")
                    
                    # Only load if we have enough candles
                    if len(df) >= min_required_candles:
                        # Load candles from CSV
                        for ts, row in df.iterrows():
                            # Convert pandas Timestamp to milliseconds integer for Candle
                            ts_ms = int(ts.timestamp() * 1000)
                            self.historical_candles.append(Candle([
                                ts_ms,
                                float(row['open']),
                                float(row['high']),
                                float(row['low']),
                                float(row['close']),
                                float(row.get('volume', 0)),
                                float(row.get('volume_coin', 0)),
                                float(row.get('volume_usd', 0))
                            ]))
                        print(f"{datetime.datetime.now()} main: Loaded {len(self.historical_candles)} candles from CSV")
                    else:
                        print(f"{datetime.datetime.now()} main: CSV has insufficient candles ({len(df)} < {min_required_candles})")
            except Exception as e:
                print(f"{datetime.datetime.now()} main: Error loading CSV: {e}")
        
        if not self.historical_candles:
            print(f"{datetime.datetime.now()} main: No/insufficient historical candles - will fetch from API")
    
    def _historical_csv_path(self) -> str:
        """Get path to historical candles CSV file."""
        coin = settings['COIN']
        timeframe = settings['TIMEFRAME']
        sec_mult = settings.get('SECONDARY_MULTIPLIER', '1')
        return f"historical_candles_{coin}_{timeframe}s_secx{sec_mult}.csv"
    
    def check_historical_csv(self) -> tuple[pd.Timestamp | None, pd.Timestamp | None, int]:
        """
        Step 1: Check if historical CSV exists and get first/last candle timestamps.
        Returns: (first_ts, last_ts, num_candles) or (None, None, 0) if file doesn't exist.
        """
        csv_path = self._historical_csv_path()
        if not os.path.exists(csv_path):
            self.print(f"Historical CSV not found: {csv_path}")
            return None, None, 0
        
        try:
            df = pd.read_csv(csv_path, index_col=0, on_bad_lines='skip')
            df.index = pd.to_datetime(df.index, errors='coerce')
            df = df[df.index.notna()]
            if df.empty:
                self.print(f"Historical CSV is empty: {csv_path}")
                return None, None, 0
            
            df = df.sort_index()
            first_ts = df.index[0]
            last_ts = df.index[-1]
            num_candles = len(df)
            self.print(f"Historical CSV: {num_candles} candles from {first_ts} to {last_ts}")
            return first_ts, last_ts, num_candles
        except Exception as e:
            self.print(f"Error reading historical CSV: {e}")
            return None, None, 0
    
    def _convert_candle_timestamp(self, ts_raw) -> pd.Timestamp:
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
    
    def _save_candles_to_csv(self, candles: list, csv_path: str, max_candles: int) -> pd.DataFrame:
        """Save candles to CSV, merging with existing data. Uses file locking."""
        lock_path = csv_path + '.lock'
        
        with open(lock_path, 'w') as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                # Load existing
                existing_df = None
                if os.path.exists(csv_path):
                    try:
                        existing_df = pd.read_csv(csv_path, index_col=0, on_bad_lines='skip')
                        # Convert index to datetime, coercing errors to NaT
                        existing_df.index = pd.to_datetime(existing_df.index, errors='coerce')
                        # Remove rows with invalid timestamps
                        existing_df = existing_df[existing_df.index.notna()]
                        existing_df = existing_df.sort_index()
                    except Exception:
                        existing_df = None
                
                # Convert new candles to DataFrame
                new_data = []
                for c in candles:
                    ts = self._convert_candle_timestamp(c.timestamp)
                    new_data.append({
                        'timestamp': ts,
                        'open': c.open,
                        'high': c.high,
                        'low': c.low,
                        'close': c.close,
                        'volume': c.volume,
                        'volume_coin': c.volume_coin,
                        'volume_usd': c.volume_usd
                    })
                
                if not new_data:
                    return existing_df if existing_df is not None else pd.DataFrame()
                
                new_df = pd.DataFrame(new_data)
                new_df = new_df.set_index('timestamp')
                new_df = new_df.sort_index()
                
                # Merge with existing
                if existing_df is not None and len(existing_df) > 0:
                    combined_df = pd.concat([existing_df, new_df])
                    combined_df = combined_df[~combined_df.index.duplicated(keep='last')]
                    combined_df = combined_df.sort_index()
                else:
                    combined_df = new_df
                
                # Trim to max size
                if len(combined_df) > max_candles:
                    combined_df = combined_df.iloc[-max_candles:]
                
                # Save
                combined_df.to_csv(csv_path)
                return combined_df
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def update_historical_csv_from_api(self) -> pd.DataFrame:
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
        
        # Min required is 2 weeks worth of candles
        sec_mult = int(settings.get('SECONDARY_MULTIPLIER', '1'))
        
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
        existing_count = 0
        
        if os.path.exists(csv_path):
            try:
                # Read only first row (very fast - just 1 row)
                first_row = pd.read_csv(csv_path, nrows=1, index_col=0, on_bad_lines='skip')
                if len(first_row) > 0:
                    first_ts = pd.to_datetime(first_row.index[0], errors='coerce')
                
                # Read only last row using tail command (very fast)
                try:
                    import subprocess
                    result = subprocess.run(['tail', '-n', '1', csv_path], 
                                          capture_output=True, text=True, timeout=2)
                    if result.returncode == 0 and result.stdout.strip():
                        last_line = result.stdout.strip()
                        parts = last_line.split(',')
                        if len(parts) >= 2:
                            last_ts = pd.to_datetime(parts[0], errors='coerce')
                except:
                    # Fallback: read last line manually
                    try:
                        with open(csv_path, 'rb') as f:
                            f.seek(0, 2)  # End of file
                            file_size = f.tell()
                            # Read last 1KB to find last line
                            read_size = min(1024, file_size)
                            f.seek(max(0, file_size - read_size))
                            chunk = f.read().decode('utf-8', errors='ignore')
                            lines = chunk.split('\n')
                            for line in reversed(lines):
                                if line.strip() and ',' in line and not line.startswith('timestamp'):
                                    parts = line.split(',')
                                    if len(parts) >= 2:
                                        last_ts = pd.to_datetime(parts[0], errors='coerce')
                                        break
                    except:
                        pass
                
                # Count lines efficiently using wc (very fast)
                try:
                    import subprocess
                    result = subprocess.run(['wc', '-l', csv_path], 
                                          capture_output=True, text=True, timeout=2)
                    if result.returncode == 0:
                        existing_count = int(result.stdout.split()[0]) - 1  # -1 for header
                except:
                    existing_count = 0  # Don't count if wc fails, not critical
                        
            except Exception as e:
                self.print(f"Error reading CSV metadata: {e}")
                first_ts = None
                last_ts = None
        
        # Skip trimming on init - it's expensive. Trimming happens during append_candle_to_csv
        # which maintains the 2-week window automatically. Only check if first_ts is way too old.
        if first_ts is not None and pd.notna(first_ts):
            days_old = (now - first_ts).total_seconds() / (24 * 60 * 60)
            if days_old > 20:  # Only trim if way too old (safety check)
                self.print(f"CSV first candle is {days_old:.1f} days old, but skipping trim on init for performance")
                # Will be trimmed naturally during normal operation
        
        if first_ts is not None and last_ts is not None and pd.notna(first_ts) and pd.notna(last_ts):
            # Calculate what we need to fetch
            # Gap at start (from 14 days ago to first candle)
            start_gap_seconds = (first_ts - two_weeks_ago).total_seconds()
            # Gap at end (from last candle to now)
            end_gap_seconds = (now - last_ts).total_seconds()
            
            self.print(f"CSV has ~{existing_count} candles. Gaps: {start_gap_seconds/3600:.1f}h at start, {end_gap_seconds/3600:.1f}h at end")
            
            # Fetch only the gaps, not the whole 14 days
            if start_gap_seconds > 60:
                # Fetch gap at start: from 14 days ago to first candle
                start_fetch_end = int(first_ts.timestamp() * 1000)
                days_to_fetch = start_gap_seconds / (24 * 60 * 60) + 0.1
                self.print(f"Fetching START gap: {days_to_fetch:.2f} days")
                self._fetch_candles_incremental(
                    timeframe, days_to_fetch, csv_path, max_candles,
                    start_ms=target_start_ms, end_ms=start_fetch_end
                )
            
            if end_gap_seconds > 60:
                # Fetch gap at end: from last candle to now
                end_fetch_start = int(last_ts.timestamp() * 1000)
                days_to_fetch = end_gap_seconds / (24 * 60 * 60) + 0.1
                self.print(f"Fetching END gap: {days_to_fetch:.2f} days")
                self._fetch_candles_incremental(
                    timeframe, days_to_fetch, csv_path, max_candles,
                    start_ms=end_fetch_start, end_ms=now_ms
                )
            
            # Don't reload entire file - just return None and let caller handle it
            # The file is already updated with gaps filled
            combined_df = None  # Signal that file was updated, no need to reload
        elif first_ts is None or last_ts is None or pd.isna(first_ts) or pd.isna(last_ts):
            # No valid data or all data was too old, fetch fresh
            if first_ts is None:
                self.print(f"No existing data - fetching 14 days fresh")
            else:
                self.print(f"Existing data invalid - fetching 14 days fresh")
            combined_df = self._fetch_candles_incremental(timeframe, 14, csv_path, max_candles,
                                                          start_ms=target_start_ms, end_ms=now_ms)
        else:
            # No existing data - fetch full 14 days
            self.print(f"Creating new CSV: fetching 14 days")
            combined_df = self._fetch_candles_incremental(timeframe, 14, csv_path, max_candles,
                                                          start_ms=target_start_ms, end_ms=now_ms)
        
        # Check result
        if combined_df is None:
            # File was updated but we didn't reload (for performance)
            # Just return empty - caller will load from CSV when needed
            self.print(f"CSV file updated with gaps filled (skipping full reload for performance)")
            return pd.DataFrame()  # Empty - signal that file is ready but not loaded
        
        if combined_df.empty:
            self.print("No candles fetched from API")
            return pd.DataFrame()
        
        # After fetching, check for any internal gaps and fill them
        self.print("Checking for gaps in fetched data...")
        gaps = self._check_gaps_in_dataframe(combined_df)
        if gaps:
            self.print(f"Found {len(gaps)} gaps during initialization, filling...")
            # Fill gaps using the same logic as live updates
            success, _ = self.fill_csv_gaps(gaps)
            if success:
                # Don't reload - too expensive. File is updated, that's enough.
                self.print(f"Gaps filled in CSV (skipping reload for performance)")
        
        self.print(f"Total: {len(combined_df)} candles in {csv_path}")
        return combined_df
    
    def _fetch_candles_incremental(self, timeframe: int, days: float, csv_path: str, max_candles: int,
                                     start_ms: int = None, end_ms: int = None) -> pd.DataFrame:
        """
        Fetch candles from API - collect in memory, save periodically to prevent data loss.
        OPTIMIZED: Only saves every 100 batches instead of every batch.
        
        Args:
            start_ms: Optional start timestamp in ms. If not provided, calculated from days.
            end_ms: Optional end timestamp in ms. If not provided, uses current time.
        """
        self.print(f"Fetching candles: {timeframe=} {days=:.2f}")
        
        # Determine candle type and step size
        if timeframe >= 60:
            candle_type = str(int(timeframe / 60)) + 'H'
            timeframe_sec = timeframe * 60
        elif timeframe == 0:
            candle_type = '1s'
            timeframe_sec = 1
        else:
            candle_type = str(timeframe) + 'm'
            timeframe_sec = timeframe * 60
        
        # Calculate time range
        now = int(time.time() * 1000)
        if start_ms is not None and end_ms is not None:
            after = start_ms
            target_end = end_ms
        else:
            days_to_ms = int(days * 24 * 60 * 60 * 1000)
            after = int(now - days_to_ms)
            target_end = now + 600000
        
        pause = 2 / 20
        step_in_ms = int(timeframe_sec * 1000 * 300)
        
        # Collect all candles in memory first
        all_candles = []
        batch_count = 0
        
        total_batches = int((target_end - after) / step_in_ms) + 1
        self.print(f"  Fetching from {pd.to_datetime(after, unit='ms')} to {pd.to_datetime(target_end, unit='ms')} (~{total_batches} batches)")
        
        while after <= target_end:
            try:
                # Fetch one batch
                batch_candles = self.client._candles_request([], candle_type, after)
                
                if batch_candles:
                    all_candles.extend(batch_candles)
                    batch_count += 1
                    
                    if batch_count % 50 == 0:
                        progress = (after - start_ms) / (target_end - start_ms) * 100 if start_ms else 0
                        self.print(f"  Batch {batch_count}/{total_batches} ({progress:.1f}%): {len(all_candles)} candles collected")
                    
                    # Save checkpoint every 100 batches to prevent data loss
                    if batch_count % 100 == 0:
                        self._save_candles_to_csv(all_candles, csv_path, max_candles)
                        self.print(f"  Checkpoint saved at batch {batch_count}")
                
                after += step_in_ms
                time.sleep(pause)
                
            except Exception as e:
                self.print(f"  Error in batch {batch_count}: {e}")
                after += step_in_ms
                time.sleep(pause)
        
        self.print(f"Fetched {batch_count} batches, {len(all_candles)} candles total")
        
        # Final save - merge all collected candles with existing CSV
        if all_candles:
            combined_df = self._save_candles_to_csv(all_candles, csv_path, max_candles)
            return combined_df
        
        # Return existing data if no new candles
        if os.path.exists(csv_path):
            final_df = pd.read_csv(csv_path, index_col=0, on_bad_lines='skip')
            final_df.index = pd.to_datetime(final_df.index, errors='coerce')
            final_df = final_df[final_df.index.notna()]
            return final_df.sort_index()
        return pd.DataFrame()
    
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
                self.client._candles_request(batch_candles, candle_type, after)
                
                if not batch_candles:
                    break
                
                # Filter candles within our gap range and add to gap_candles
                for c in batch_candles:
                    c_ts_ms = int(c.timestamp) if float(c.timestamp) > 1e12 else int(float(c.timestamp) * 1000)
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
        if not getattr(self, 'historical_data_ready', False):
            return
        
        csv_path = self._historical_csv_path()
        lock_path = csv_path + '.lock'
        timeframe_seconds = int(settings['TIMEFRAME']) if int(settings['TIMEFRAME']) > 0 else 1
        two_weeks_seconds = 14 * 24 * 60 * 60
        max_candles = two_weeks_seconds // timeframe_seconds
        
        
        try:
            # Use file locking to prevent race conditions
            with open(lock_path, 'w') as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    # Create new row - handle timestamp that might be in milliseconds (int, float, or string)
                    ts_raw = candle.timestamp
                    try:
                        ts_num = float(ts_raw)
                        if ts_num > 1e12:
                            # Timestamp is in milliseconds
                            ts = pd.to_datetime(ts_num, unit='ms')
                        elif ts_num > 1e9:
                            # Timestamp is in seconds
                            ts = pd.to_datetime(ts_num, unit='s')
                        else:
                            ts = pd.to_datetime(ts_raw)
                    except (ValueError, TypeError):
                        # It's a datetime string or object
                        ts = pd.to_datetime(ts_raw)
                    
                    # OPTIMIZATION: Only read last row to check for gap (not entire file!)
                    last_ts = None
                    if os.path.exists(csv_path):
                        # Read only last 1 row to check gap
                        try:
                            with open(csv_path, 'r') as f:
                                total_lines = sum(1 for _ in f)
                            
                            if total_lines > 1:  # Has data (header + at least 1 row)
                                # Read only last row
                                last_df = pd.read_csv(csv_path, index_col=0, on_bad_lines='skip',
                                                     skiprows=range(1, total_lines))  # Skip all but last row
                                last_df.index = pd.to_datetime(last_df.index, errors='coerce')
                                last_df = last_df[last_df.index.notna()]
                                if len(last_df) > 0:
                                    last_ts = last_df.index[-1]
                        except Exception as e:
                            self.print(f"Error reading last row: {e}")
                            # Fallback: read full file (slow but safe)
                            df = pd.read_csv(csv_path, index_col=0, on_bad_lines='skip')
                            df.index = pd.to_datetime(df.index, errors='coerce')
                            df = df[df.index.notna()]
                            if len(df) > 0:
                                last_ts = df.index[-1]
                    
                    # Check for gap > 1 second before appending
                    if last_ts is not None:
                        gap_seconds = (ts - last_ts).total_seconds()
                        
                        if gap_seconds > 1.0:
                            # Gap detected - immediately fill it
                            self.print(f"Gap detected: {gap_seconds:.1f}s between {last_ts} and {ts}. Filling gap...")
                            
                            # Fetch missing candles for the gap
                            gap_candles = self._fetch_gap_candles(last_ts, ts)
                            
                            if gap_candles:
                                # Append gap candles incrementally to maintain indicator state
                                for gap_candle in gap_candles:
                                    # Update client candles and prediction module incrementally
                                    if hasattr(self, 'client') and self.client:
                                        self.client.candles.append(gap_candle)
                                    
                                    if hasattr(self, 'prediction_module') and self.prediction_module:
                                        self.prediction_module.predict(gap_candle)
                                    
                                    # Append to CSV file directly (fast append mode)
                                    gap_ts_raw = gap_candle.timestamp
                                    try:
                                        gap_ts_num = float(gap_ts_raw)
                                        if gap_ts_num > 1e12:
                                            gap_ts = pd.to_datetime(gap_ts_num, unit='ms')
                                        elif gap_ts_num > 1e9:
                                            gap_ts = pd.to_datetime(gap_ts_num, unit='s')
                                        else:
                                            gap_ts = pd.to_datetime(gap_ts_raw)
                                    except (ValueError, TypeError):
                                        gap_ts = pd.to_datetime(gap_ts_raw)
                                    
                                    gap_row = pd.DataFrame({
                                        'open': [float(gap_candle.open)],
                                        'high': [float(gap_candle.high)],
                                        'low': [float(gap_candle.low)],
                                        'close': [float(gap_candle.close)],
                                        'volume': [float(gap_candle.volume)],
                                        'volume_coin': [float(gap_candle.volume_coin)],
                                        'volume_usd': [float(gap_candle.volume_usd)]
                                    }, index=[gap_ts])
                                    
                                    # Fast append to CSV (no full file read)
                                    gap_row.to_csv(csv_path, mode='a', header=False)
                                
                                self.print(f"Filled {len(gap_candles)} candles in gap")
                                last_ts = ts  # Update last_ts after gap filling
                            else:
                                self.print(f"Warning: Could not fetch gap candles, skipping append")
                                return
                    
                    # Append current candle directly to CSV (fast append mode)
                    new_row = pd.DataFrame({
                        'open': [float(candle.open)],
                        'high': [float(candle.high)],
                        'low': [float(candle.low)],
                        'close': [float(candle.close)],
                        'volume': [float(candle.volume)],
                        'volume_coin': [float(candle.volume_coin)],
                        'volume_usd': [float(candle.volume_usd)]
                    }, index=[ts])
                    
                    # Fast append - no full file read needed
                    new_row.to_csv(csv_path, mode='a', header=False)
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            
        except Exception as e:
            self.print(f"Error appending candle to CSV: {e}")
    
    def _check_gaps_in_dataframe(self, df: pd.DataFrame) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
        """
        Check a dataframe for gaps (works on dataframe directly, not CSV file).
        Returns list of (gap_start, gap_end) tuples.
        """
        if len(df) < 2:
            return []
        
        df = df.sort_index()
        timeframe_seconds = int(settings['TIMEFRAME']) if int(settings['TIMEFRAME']) > 0 else 1
        expected_gap = pd.Timedelta(seconds=timeframe_seconds)
        
        gaps = []
        for i in range(len(df) - 1):
            actual_gap = df.index[i + 1] - df.index[i]
            if actual_gap > expected_gap:
                gaps.append((df.index[i], df.index[i + 1]))
        
        return gaps
    
    def check_csv_gaps(self, check_last_n: int = 1000) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
        """
        Step 5: Check historical CSV for gaps.
        Only checks the last N rows for performance (gaps at init are checked separately).
        Returns list of (gap_start, gap_end) tuples.
        """
        csv_path = self._historical_csv_path()
        lock_path = csv_path + '.lock'
        
        if not os.path.exists(csv_path):
            return []
        
        try:
            with open(lock_path, 'w') as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    # Read only last N rows for performance
                    # First get total lines to calculate skiprows
                    with open(csv_path, 'r') as f:
                        total_lines = sum(1 for _ in f)
                    
                    skip_rows = max(0, total_lines - check_last_n - 1)  # -1 for header
                    if skip_rows > 0:
                        df = pd.read_csv(csv_path, index_col=0, on_bad_lines='skip', 
                                        skiprows=range(1, skip_rows + 1))  # Skip rows after header
                    else:
                        df = pd.read_csv(csv_path, index_col=0, on_bad_lines='skip')
                    
                    df.index = pd.to_datetime(df.index, errors='coerce')
                    df = df[df.index.notna()]
                    
                    # Remove duplicates in this chunk only
                    duplicates_count = df.index.duplicated().sum()
                    if duplicates_count > 0:
                        self.print(f"Found {duplicates_count} duplicate timestamps in last {check_last_n} rows")
                        # Don't rewrite whole file, just note it
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            
            if len(df) < 2:
                return []
            
            df = df.sort_index()
            timeframe_seconds = int(settings['TIMEFRAME']) if int(settings['TIMEFRAME']) > 0 else 1
            expected_gap = pd.Timedelta(seconds=timeframe_seconds)
            
            gaps = []
            for i in range(len(df) - 1):
                actual_gap = df.index[i + 1] - df.index[i]
                if actual_gap > expected_gap:
                    gaps.append((df.index[i], df.index[i + 1]))
            
            if gaps:
                self.print(f"Found {len(gaps)} gaps in last {check_last_n} rows")
                for start, end in gaps[:3]:  # Show first 3
                    self.print(f"  Gap: {start} -> {end}")
            
            return gaps
            
        except Exception as e:
            self.print(f"Error checking CSV gaps: {e}")
            return []
    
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
    
    def load_candles_from_csv(self) -> list[Candle]:
        """Load candles from historical CSV file."""
        csv_path = self._historical_csv_path()
        if not os.path.exists(csv_path):
            return []
        
        try:
            # Use on_bad_lines='skip' to handle corrupted rows
            df = pd.read_csv(csv_path, index_col=0, on_bad_lines='skip')
            df.index = pd.to_datetime(df.index, errors='coerce')
            df = df[df.index.notna()]
            df = df.sort_index()
            
            candles = []
            for ts, row in df.iterrows():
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
        except Exception as e:
            self.print(f"Error loading candles from CSV: {e}")
            return []
    
    def initialize_historical_data(self):
        """
        Main initialization function for historical data.
        Called before run_modules().
        Steps 1-2: Check CSV, update from API.
        """
        self.print("=== Initializing Historical Data ===")
        
        # Step 1: Check existing CSV
        first_ts, last_ts, num_candles = self.check_historical_csv()
        
        # Step 2: Update from API
        historical_df = self.update_historical_csv_from_api()
        
        if historical_df is None or historical_df.empty:
            self.print("ERROR: Failed to load/create historical data!")
            return False
        
        # Load candles for client
        self.historical_candles = self.load_candles_from_csv()
        self.print(f"Loaded {len(self.historical_candles)} candles from CSV")
        
        return True
    
    def calculate_indicators_with_update(self):
        """
        Step 4: Calculate indicators. If it takes > 1 second, 
        update with missed candles up to current moment.
        """
        start_time = time.time()
        
        # Calculate indicators
        extremes_calc = MarketExtremesCalculator(self.client)
        self.prediction_module = PredictionModule(
            candles=self.client.candles,
            extremes_calculator=extremes_calc
        )
        
        calc_time = time.time() - start_time
        self.print(f"Indicator calculation took {calc_time:.2f} seconds")
        
        if calc_time > 1.0:
            # Update with missed candles - fetch from the last candle timestamp to now
            self.print("Calculation took > 1s, updating with missed candles...")
            now = pd.Timestamp.now(tz='UTC').tz_localize(None)
            last_candle_ts = self.prediction_module.candles_df.index[-1]
            
            # Fetch missing candles FROM THE GAP START (last_candle_ts) to now
            gap_seconds = (now - last_candle_ts).total_seconds()
            if gap_seconds > 1:
                # Calculate days to fetch - from last_candle_ts to now
                days_to_fetch = gap_seconds / (24 * 60 * 60) + 0.01
                self.print(f"Gap: {gap_seconds:.0f}s ({days_to_fetch:.3f} days) from {last_candle_ts}")
                try:
                    # get_candles fetches the most recent N days, so we fetch enough to cover the gap
                    new_candles = self.client.get_candles(int(settings['TIMEFRAME']), min(days_to_fetch, 1))
                    if new_candles:
                        # Filter and add only candles AFTER last_candle_ts
                        added_count = 0
                        for c in new_candles:
                            # Handle timestamp that might be in milliseconds (int, float, or string)
                            ts_raw = c.timestamp
                            try:
                                ts_num = float(ts_raw)
                                if ts_num > 1e12:
                                    c_ts = pd.to_datetime(ts_num, unit='ms')
                                elif ts_num > 1e9:
                                    c_ts = pd.to_datetime(ts_num, unit='s')
                                else:
                                    c_ts = pd.to_datetime(ts_raw)
                            except (ValueError, TypeError):
                                c_ts = pd.to_datetime(ts_raw)
                            
                            if c_ts > last_candle_ts:
                                self.prediction_module.native_module.extend_dataframe_with_candle(c)
                                self.client.candles.append(c)
                                # Also append to CSV
                                self.append_candle_to_csv(c)
                                added_count += 1
                        self.print(f"Added {added_count} missed candles (fetched {len(new_candles)} total)")
                except Exception as e:
                    self.print(f"Error updating missed candles: {e}")
                    traceback.print_exc()
        
        return self.prediction_module

    def run_modules(self):
        self.print(f"Running modules. {len(self.client.candles)=}")
        
        # Step 4: Calculate indicators (with missed candle update if > 1s)
        self.calculate_indicators_with_update()
        
        last_id = int(self.last_executed_order.client_id) if self.last_executed_order else 0
        self.order_web_counter = OrderWebCounter(
            prediction_module=self.prediction_module, 
            settings=settings, 
            maker_fee=self.client.fee_maker,
            taker_fee=self.client.fee_taker,
            min_size=self.client.get_min_size(),
            last_id=int(last_id),
            client=self.client)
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
            self._check_time_gaps_df(self.prediction_module.candles_df, label="candles_df")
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

    def _check_time_gaps_df(self, df: pd.DataFrame, label: str = "df"):
        if df is None or df.empty:
            self.print(f"[GAPS] {label}: empty")
            return
        idx = df.index
        if not isinstance(idx, pd.DatetimeIndex):
            try:
                idx = pd.to_datetime(idx)
            except Exception:
                self.print(f"[GAPS] {label}: index not datetime-like, skip")
                return
        # Ensure sorted ascending
        idx = idx.sort_values()
        timeframe = int(settings.get('TIMEFRAME', 0))
        expected = pd.Timedelta(seconds=1 if timeframe == 0 else timeframe * 60)
        diffs = idx.to_series().diff().dropna()
        gaps = diffs[diffs > expected]
        if gaps.empty:
            self.print(f"[GAPS] {label}: no gaps; rows={len(idx)} range={idx[0]}→{idx[-1]}")
            return
        # Report summary and first few gaps
        self.print(f"[GAPS] {label}: gaps={len(gaps)} max_gap={gaps.max()} first_gap_end={gaps.index[0]}")
        head = gaps.head(5)
        for end_ts, delta in head.items():
            start_ts = end_ts - delta
            missed = max(0, int(delta / expected) - 1)
            self.print(f"[GAPS] {label}: {start_ts} → {end_ts} delta={delta} missed_intervals={missed}")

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
        if getattr(self, 'prediction_module', None) is None:
            return
        if getattr(self, 'simulator', None) is None:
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
        self.prediction = self.prediction_module.predict(candle)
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
        df = self.prediction_module.candles_df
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
        df = self.prediction_module.candles_df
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
        
        historical_df = self.update_historical_csv_from_api()
        
        # If empty DataFrame returned, it means file was updated but we skipped reload for performance
        # Check CSV file directly to verify we have enough data
        csv_path = self._historical_csv_path()
        if historical_df is None or (isinstance(historical_df, pd.DataFrame) and historical_df.empty):
            if os.path.exists(csv_path):
                try:
                    # Quick check: count lines in CSV (fast, doesn't load data)
                    import subprocess
                    result = subprocess.run(['wc', '-l', csv_path], 
                                          capture_output=True, text=True, timeout=2)
                    if result.returncode == 0:
                        line_count = int(result.stdout.split()[0]) - 1  # -1 for header
                        if line_count < 14400:
                            self.print(f"ERROR: Not enough historical data ({line_count} candles). Need ~14 days (14400 candles).")
                            self.print("Please wait for data to be fetched or check API connection.")
                            return
                        # File has enough data, proceed (will load in next step)
                    else:
                        self.print("ERROR: Could not verify CSV file. Please check file.")
                        return
                except Exception as e:
                    self.print(f"ERROR: Could not check CSV file: {e}")
                    return
            else:
                self.print("ERROR: CSV file does not exist. Please wait for data to be fetched.")
                return
        elif historical_df is not None and len(historical_df) < 14400:
            # DataFrame was returned but doesn't have enough data
            self.print(f"ERROR: Not enough historical data ({len(historical_df)} candles). Need ~14 days (14400 candles).")
            self.print("Please wait for data to be fetched or check API connection.")
            return
        
        # Load candles for client
        self.historical_candles = self.load_candles_from_csv()
        self.print(f"Loaded {len(self.historical_candles)} candles from CSV")
        
        # Update client candles before starting
        self.client.candles = self.historical_candles
        
        # NOW start client (websocket connections)
        self.print("=== Starting client with historical data ready ===")
        self.historical_data_ready = True  # Allow candle appending now
        self.client.run(self.queue, self.queue_response)
        
        # Step 4: Calculate indicators (with missed candle update if > 1s)
        self.run_modules()
        time.sleep(3)
        orders = self.client._get_all_orders()
        num_orders = len(orders)
        tot_size = sum([-o['expect_amount_coin'] if o['side'] == 'sell' else o['expect_amount_coin'] for o in orders.values()])
        self.telegram.send_start_message(settings, self.client, num_orders, tot_size)
        while True:
            # if self.client.new_candle:
            #     self.client.new_candle = False
            #     asyncio.run(self.count_order_web())
            time.sleep(1)
        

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

    