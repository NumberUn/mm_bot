import requests
import time
import pandas as pd
from datetime import datetime, timedelta, timezone
import os
import re

class BinanceClient:
    def __init__(self, api_key=None, api_secret=None):
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = 'https://api.binance.com'
        # USD-M futures (funding rate, etc.)
        self.fapi_url = 'https://fapi.binance.com'

    def get_candles(self, pair: str, interval: str, startTime: int = None, endTime: int = None, limit: int = 1000, max_retries: int = 5):
        """
        Fetch candles from Binance API with retry logic
        
        Args:
            pair: Trading pair (e.g., 'BTCUSDT')
            interval: Candle interval (e.g., '1s', '1m', '1h')
            startTime: Start time in milliseconds
            endTime: End time in milliseconds
            limit: Number of candles to fetch (max 1000 for 1s interval)
            max_retries: Maximum number of retry attempts for failed requests
        
        Returns:
            List of candles in Binance format, or None if all retries failed
        """
        url = f'{self.base_url}/api/v3/klines'
        params = {
            'symbol': pair,
            'interval': interval,
            'limit': limit,
        }
        
        if startTime:
            params['startTime'] = startTime
        if endTime:
            params['endTime'] = endTime
        
        # Retry logic with exponential backoff
        for attempt in range(max_retries):
            try:
                # Increase timeout for retries (especially for read timeouts)
                timeout = 10 + (attempt * 5)  # 10s, 15s, 20s, 25s, 30s
                response = requests.get(url, params=params, timeout=timeout)
                response.raise_for_status()
                return response.json()
            except requests.exceptions.Timeout as e:
                if attempt < max_retries - 1:
                    wait_time = min(2 ** attempt, 30)  # Exponential backoff, max 30s
                    print(f"⚠️  Timeout error (attempt {attempt + 1}/{max_retries}): {e}")
                    print(f"   Retrying in {wait_time}s...")
                    time.sleep(wait_time)
                else:
                    print(f"❌ Timeout error after {max_retries} attempts: {e}")
                    return None
            except requests.exceptions.RequestException as e:
                if attempt < max_retries - 1:
                    wait_time = min(2 ** attempt, 30)  # Exponential backoff, max 30s
                    print(f"⚠️  Request error (attempt {attempt + 1}/{max_retries}): {e}")
                    print(f"   Retrying in {wait_time}s...")
                    time.sleep(wait_time)
                else:
                    print(f"❌ Request error after {max_retries} attempts: {e}")
                    return None
        
        return None

    def convert_candle_to_csv_format(self, candle):
        """
        Convert Binance candle format to our CSV format
        
        Binance format: [openTime, open, high, low, close, volume, closeTime, 
                         quoteAssetVolume, numberOfTrades, takerBuyBaseAssetVolume, 
                         takerBuyQuoteAssetVolume, ignore]
        
        Our format: timestamp, open, high, low, close, volume, volume_coin, volume_usd
        """
        # Binance openTime is epoch milliseconds in UTC.
        # Use UTC consistently to avoid local-time offsets when resuming downloads.
        timestamp = datetime.fromtimestamp(candle[0] / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        open_price = float(candle[1])
        high = float(candle[2])
        low = float(candle[3])
        close = float(candle[4])
        volume_usd = float(candle[7])  # quoteAssetVolume (volume in USD/USDT)
        volume_coin = float(candle[5])  # volume in BTC
        volume = volume_usd  # For compatibility
        
        return {
            'timestamp': timestamp,
            'open': open_price,
            'high': high,
            'low': low,
            'close': close,
            'volume': volume,
            'volume_coin': volume_coin,
            'volume_usd': volume_usd
        }

    def get_funding_rate(
        self,
        pair: str,
        startTime: int = None,
        endTime: int = None,
        limit: int = 1000,
        max_retries: int = 5,
    ):
        """
        USD-M futures funding rate history (GET /fapi/v1/fundingRate).
        Max 1000 rows per request; paginate with startTime for full history.
        """
        url = f'{self.fapi_url}/fapi/v1/fundingRate'
        params: dict = {'symbol': pair, 'limit': min(limit, 1000)}
        if startTime is not None:
            params['startTime'] = int(startTime)
        if endTime is not None:
            params['endTime'] = int(endTime)

        for attempt in range(max_retries):
            try:
                timeout = 10 + (attempt * 5)
                response = requests.get(url, params=params, timeout=timeout)
                response.raise_for_status()
                return response.json()
            except requests.exceptions.Timeout as e:
                if attempt < max_retries - 1:
                    wait_time = min(2 ** attempt, 30)
                    print(f"⚠️  Funding rate timeout ({attempt + 1}/{max_retries}): {e}, retry in {wait_time}s")
                    time.sleep(wait_time)
                else:
                    print(f"❌ Funding rate timeout after {max_retries} attempts: {e}")
                    return None
            except requests.exceptions.RequestException as e:
                if attempt < max_retries - 1:
                    wait_time = min(2 ** attempt, 30)
                    print(f"⚠️  Funding rate request error ({attempt + 1}/{max_retries}): {e}, retry in {wait_time}s")
                    time.sleep(wait_time)
                else:
                    print(f"❌ Funding rate request failed after {max_retries} attempts: {e}")
                    return None
        return None

    def convert_funding_rate_to_csv_row(self, item: dict, pair: str) -> dict:
        """Binance JSON -> CSV row (UTC timestamp string + numeric rate)."""
        funding_time_ms = int(item['fundingTime'])
        ts = datetime.fromtimestamp(funding_time_ms / 1000, tz=timezone.utc).strftime(
            '%Y-%m-%d %H:%M:%S'
        )
        rate = float(item['fundingRate'])
        return {
            'timestamp': ts,
            'funding_time_ms': funding_time_ms,
            'funding_rate': rate,
            'symbol': item.get('symbol', pair),
        }

    def fetch_and_save_historical_candles(
        self, 
        pair: str,
        interval: str,
        start_date: str,
        end_date: str,
        output_file: str,
        batch_size: int = 1000
    ):
        """
        Fetch historical 1-second candles from Binance and save incrementally to CSV
        
        Args:
            pair: Trading pair (default: 'BTCUSDT')
            interval: Candle interval (default: '1s')
            start_date: Start date string 'YYYY-MM-DD HH:MM:SS' (default: 1 year ago)
            end_date: End date string 'YYYY-MM-DD HH:MM:SS'
            output_file: Output CSV filename
            batch_size: Number of candles to fetch per request (max 1000 for 1s interval)
        
        Returns:
            Total number of candles fetched
        """
        def _read_last_timestamp_from_csv(path: str) -> str | None:
            """Read the last (non-header) CSV row timestamp without loading the full file."""
            if not os.path.exists(path) or os.path.getsize(path) <= 0:
                return None
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                end = f.tell()
                if end <= 0:
                    return None
                # Read backwards in chunks until we find at least one newline.
                chunk_size = 8192
                buffer = b""
                pos = end
                while pos > 0 and b"\n" not in buffer:
                    read_size = min(chunk_size, pos)
                    pos -= read_size
                    f.seek(pos)
                    buffer = f.read(read_size) + buffer
                lines = buffer.splitlines()
                if not lines:
                    return None
                last_line = lines[-1].decode("utf-8", errors="ignore").strip()
                # Skip possible trailing empty line
                if not last_line and len(lines) >= 2:
                    last_line = lines[-2].decode("utf-8", errors="ignore").strip()
                if not last_line:
                    return None
                # CSV format: timestamp,open,high,low,close,volume,volume_coin,volume_usd
                # If the file previously ended without a newline, the last "line" can contain
                # multiple concatenated rows. In that case, pick the LAST timestamp present.
                timestamp_matches = re.findall(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", last_line)
                if timestamp_matches:
                    return timestamp_matches[-1]
                return last_line.split(",")[0].strip()

        # Calculate start time (1 year ago if not specified)
        if start_date is None:
            start_dt = datetime.now(timezone.utc) - timedelta(days=365)
        else:
            start_dt = datetime.strptime(start_date, '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
        
        # Parse end date
        end_dt = datetime.strptime(end_date, '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
        
        # Adjust end date if it's in the future
        now = datetime.now(timezone.utc)
        if end_dt > now:
            print(f"⚠️  End date {end_date} is in the future, using current time instead")
            end_dt = now
        
        start_time_ms = int(start_dt.timestamp() * 1000)
        end_time_ms = int(end_dt.timestamp() * 1000)
        
        print(f"📊 Fetching {interval} candles for {pair}")
        print(f"📅 From: {start_dt.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"📅 To:   {end_dt.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"💾 Saving to: {output_file}")
        print(f"⏳ Estimated candles: {(end_time_ms - start_time_ms) // 1000:,}")
        print()
        
        # Check if file exists, load existing data
        file_exists = os.path.exists(output_file)
        if file_exists:
            print(f"📂 File exists, will append new data...")
            # Count rows cheaply (excluding header)
            try:
                with open(output_file, "rb") as f:
                    existing_rows = max(0, sum(1 for _ in f) - 1)
            except Exception:
                existing_rows = None
            if existing_rows is not None:
                print(f"   Existing rows: {existing_rows:,}")
            else:
                print(f"   Existing rows: (unknown)")

            # Get last timestamp to resume from there (UTC)
            last_ts_str = _read_last_timestamp_from_csv(output_file)
            if last_ts_str:
                last_timestamp_utc = pd.to_datetime(last_ts_str, utc=True)
                # Binance startTime is inclusive. To avoid any chance of missing a candle
                # (especially when the CSV may have a partially-written last line), resume
                # from the last seen timestamp and rely on de-dup downstream if needed.
                start_time_ms = int(last_timestamp_utc.value // 1_000_000)
                print(f"   Resuming from: {last_timestamp_utc.to_pydatetime()}")
            else:
                print("   Could not read last timestamp; resuming from configured start_date")
            print()
        
        current_time_ms = start_time_ms
        total_candles = 0
        all_rows = []
        batch_count = 0
        consecutive_failures = 0
        max_consecutive_failures = 10  # Stop only after many consecutive failures
        
        # Fetch data in batches
        while current_time_ms < end_time_ms:
            batch_count += 1
            
            # Fetch batch with retry logic
            candles = self.get_candles(
                pair=pair,
                interval=interval,
                startTime=current_time_ms,
                endTime=end_time_ms,
                limit=batch_size
            )
            
            # Handle failed requests (None means all retries exhausted)
            if candles is None:
                consecutive_failures += 1
                print(f"⚠️  Failed to fetch batch {batch_count} (consecutive failures: {consecutive_failures})")
                
                # Save any accumulated data before retrying
                if all_rows:
                    self._save_batch_to_csv(all_rows, output_file, file_exists)
                    print(f"💾 Saved {len(all_rows):,} candles to disk (checkpoint before retry)")
                    all_rows = []
                    file_exists = True
                
                # If too many consecutive failures, stop to avoid infinite loop
                if consecutive_failures >= max_consecutive_failures:
                    print(f"❌ Too many consecutive failures ({consecutive_failures}), stopping...")
                    break
                
                # Wait longer before retrying the same batch
                wait_time = min(consecutive_failures * 5, 60)  # Up to 60 seconds
                print(f"   Waiting {wait_time}s before retrying same batch...")
                time.sleep(wait_time)
                continue  # Retry the same batch without advancing current_time_ms
            
            # Reset failure counter on success
            consecutive_failures = 0
            
            # Check if we got empty result (end of data)
            if len(candles) == 0:
                print(f"⚠️  No more candles returned, stopping...")
                break
            
            # Convert to our format
            for candle in candles:
                row = self.convert_candle_to_csv_format(candle)
                all_rows.append(row)
            
            total_candles += len(candles)
            
            # Update progress
            last_candle_time = candles[-1][0]
            current_time_ms = last_candle_time + 1000  # Move to next second
            
            progress_dt = datetime.fromtimestamp(last_candle_time / 1000, tz=timezone.utc)
            progress_pct = ((last_candle_time - start_time_ms) / (end_time_ms - start_time_ms)) * 100
            
            print(f"Batch {batch_count}: Fetched {len(candles)} candles | "
                  f"Total: {total_candles:,} | "
                  f"Progress: {progress_pct:.1f}% | "
                  f"Current: {progress_dt.strftime('%Y-%m-%d %H:%M:%S')}")
            
            # Save incrementally every 10 batches (10k candles) to avoid memory issues
            # Also save after every batch if we've accumulated a lot of data
            if batch_count % 10 == 0 or len(all_rows) >= 10000:
                self._save_batch_to_csv(all_rows, output_file, file_exists)
                print(f"💾 Saved {len(all_rows):,} candles to disk")
                all_rows = []  # Clear memory
                file_exists = True  # After first save, file exists
            
            # Respect rate limits (avoid 429 errors)
            time.sleep(0.1)  # 100ms delay between requests
            
            # Safety check: if we got less than requested, we're at the end
            if len(candles) < batch_size:
                print(f"✅ Reached end of available data (got {len(candles)} < {batch_size})")
                break
        
        # Save remaining rows
        if all_rows:
            self._save_batch_to_csv(all_rows, output_file, file_exists)
            print(f"💾 Saved final {len(all_rows):,} candles to disk")
        
        print()
        print("="*80)
        print(f"✅ Download complete!")
        print(f"📊 Total candles fetched: {total_candles:,}")
        print(f"💾 Saved to: {output_file}")
        print("="*80)
        
        return total_candles

    def fetch_and_save_historical_funding_rate(
        self,
        pair: str,
        start_date: str,
        end_date: str,
        output_file: str,
        batch_size: int = 1000,
    ) -> int:
        """
        Fetch USD-M futures funding rate history and save incrementally to CSV.

        CSV columns: timestamp, funding_time_ms, funding_rate, symbol
        (same UTC timestamp style as candles). Supports resume if file exists.

        Args:
            pair: e.g. 'BTCUSDT'
            start_date / end_date: 'YYYY-MM-DD HH:MM:SS' UTC
            output_file: path to .csv
            batch_size: max 1000 per Binance API

        Returns:
            Total funding records written in this run (not including skipped duplicates on resume).
        """
        def _read_last_funding_time_ms(path: str) -> int | None:
            if not os.path.exists(path) or os.path.getsize(path) <= 0:
                return None
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                end = f.tell()
                if end <= 0:
                    return None
                chunk_size = 8192
                buffer = b""
                pos = end
                while pos > 0 and b"\n" not in buffer:
                    read_size = min(chunk_size, pos)
                    pos -= read_size
                    f.seek(pos)
                    buffer = f.read(read_size) + buffer
                lines = buffer.splitlines()
                if not lines:
                    return None
                last_line = lines[-1].decode("utf-8", errors="ignore").strip()
                if not last_line and len(lines) >= 2:
                    last_line = lines[-2].decode("utf-8", errors="ignore").strip()
                if not last_line:
                    return None
                parts = last_line.split(",")
                if len(parts) >= 2:
                    try:
                        return int(parts[1].strip())
                    except ValueError:
                        pass
                return None

        if start_date is None:
            start_dt = datetime.now(timezone.utc) - timedelta(days=365)
        else:
            start_dt = datetime.strptime(start_date, '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
        end_dt = datetime.strptime(end_date, '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        if end_dt > now:
            print(f"⚠️  End date {end_date} is in the future, using current time instead")
            end_dt = now

        range_start_ms = int(start_dt.timestamp() * 1000)
        end_time_ms = int(end_dt.timestamp() * 1000)
        start_time_ms = range_start_ms
        batch_size = min(max(1, int(batch_size)), 1000)

        print(f"📊 Fetching funding rate history for {pair}")
        print(f"📅 From: {start_dt.strftime('%Y-%m-%d %H:%M:%S')} UTC")
        print(f"📅 To:   {end_dt.strftime('%Y-%m-%d %H:%M:%S')} UTC")
        print(f"💾 Saving to: {output_file}")
        print()

        file_exists = os.path.exists(output_file)
        if file_exists:
            print("📂 File exists, will append new data...")
            last_ms = _read_last_funding_time_ms(output_file)
            if last_ms is not None:
                start_time_ms = last_ms + 1
                print(f"   Resuming from funding_time_ms > {last_ms}")
            else:
                print("   Could not read last funding_time_ms; using configured start_date")
            print()

        current_time_ms = start_time_ms
        total_rows = 0
        all_rows: list[dict] = []
        batch_count = 0
        consecutive_failures = 0
        max_consecutive_failures = 10

        while current_time_ms <= end_time_ms:
            batch_count += 1
            data = self.get_funding_rate(
                pair=pair,
                startTime=current_time_ms,
                endTime=end_time_ms,
                limit=batch_size,
            )
            if data is None:
                consecutive_failures += 1
                print(f"⚠️  Failed batch {batch_count} (consecutive: {consecutive_failures})")
                if all_rows:
                    self._save_batch_to_csv(all_rows, output_file, file_exists)
                    print(f"💾 Checkpoint: saved {len(all_rows):,} rows")
                    all_rows = []
                    file_exists = True
                if consecutive_failures >= max_consecutive_failures:
                    print(f"❌ Too many consecutive failures, stopping")
                    break
                time.sleep(min(consecutive_failures * 5, 60))
                continue

            consecutive_failures = 0
            if not data:
                print(f"⚠️  Empty response, stopping at {current_time_ms}")
                break

            for item in data:
                all_rows.append(self.convert_funding_rate_to_csv_row(item, pair))
            total_rows += len(data)

            last_funding_ms = int(data[-1]['fundingTime'])
            progress_pct = (
                (last_funding_ms - range_start_ms) / max(end_time_ms - range_start_ms, 1)
            ) * 100
            last_dt = datetime.fromtimestamp(last_funding_ms / 1000, tz=timezone.utc)
            print(
                f"Batch {batch_count}: {len(data)} records | "
                f"Total this run: {total_rows:,} | "
                f"~{progress_pct:.1f}% | Last: {last_dt.strftime('%Y-%m-%d %H:%M:%S')} UTC"
            )

            if batch_count % 5 == 0 or len(all_rows) >= 5000:
                self._save_batch_to_csv(all_rows, output_file, file_exists)
                print(f"💾 Saved {len(all_rows):,} rows to disk")
                all_rows = []
                file_exists = True

            time.sleep(0.15)

            if len(data) < batch_size:
                break
            current_time_ms = last_funding_ms + 1
            if current_time_ms > end_time_ms:
                break

        if all_rows:
            self._save_batch_to_csv(all_rows, output_file, file_exists)
            print(f"💾 Saved final {len(all_rows):,} rows")

        print()
        print("=" * 80)
        print("✅ Funding rate download complete")
        print(f"📊 Total records (this run): {total_rows:,}")
        print(f"💾 {output_file}")
        print("=" * 80)
        return total_rows

    def _save_batch_to_csv(self, rows, output_file, append=False):
        """Helper function to save a batch of rows to CSV"""
        df = pd.DataFrame(rows)
        
        if append and os.path.exists(output_file):
            # Ensure the file ends with a newline before appending; otherwise the first
            # appended row will be glued to the last existing row (corrupting the CSV).
            try:
                with open(output_file, "rb+") as f:
                    f.seek(0, os.SEEK_END)
                    size = f.tell()
                    if size > 0:
                        f.seek(-1, os.SEEK_END)
                        last_byte = f.read(1)
                        if last_byte != b"\n":
                            f.write(b"\n")
            except Exception:
                pass
            # Append without header
            df.to_csv(output_file, mode='a', header=False, index=False)
        else:
            # Write with header
            df.to_csv(output_file, mode='w', header=True, index=False)


if __name__ == "__main__":
    # Create client
    client = BinanceClient()
    
    # Fetch and save 1-second candles
    # From 1 year ago to specified end date
    # total = client.fetch_and_save_historical_candles(
    #     pair='DYDXUSDT',
    #     interval='3m',
    #     start_date='2021-06-19 07:53:41',  # Will use 1 year ago
    #     end_date='2026-02-19 21:52:33',  # Your specified end date
    #     output_file='3m_DYDX_4y.csv',
    #     batch_size=1000  # Max for 1s interval on Binance
    # )
    
    # print(f"\n🎉 Successfully downloaded {total:,} candles!")

    # Funding rate (USD-M futures), append-friendly CSV:
    client.fetch_and_save_historical_funding_rate(
        pair='BTCUSDT',
        start_date='2023-12-25 00:00:00',
        end_date='2026-01-10 00:00:00',
        output_file='funding_BTCUSDT.csv',
        batch_size=1000,
    )