import pandas as pd
# from clients.okx import OKXClient

# import configparser
# import sys

# config = configparser.ConfigParser()
# config.read(sys.argv[1], "utf-8")
# settings = config['SETTINGS']


class DataFetcher:
    timeframes = {
    3: '3m',
    5: '5m',
    15: '15m', 
    30: '30m',
    60: '1H',
    120: '2H',
    240: '4H',
    480: '8H',
    720: '12H',
    1440: '1D'}

    def __init__(self, client, symbol='BTC', days=30):
        self.symbol = symbol
        self.days = days
        self.client = client
        self.all_data = {}
        
    def fetch_historical_data(self, symbol=None, timeframe=3, days=None):
        if symbol is None:
            symbol = self.symbol
        if days is None:
            days = self.days
        """
        Fetch historical data for multiple timeframes from OKX
        
        Args:
            symbol: Trading pair symbol (default: BTC)
            days: Number of days to fetch (default: 30)
        """
        print(f"Fetching {days} days of historical data for {symbol}...")
        
        # Initialize OKX client
        
        
        timeframe_name = self.timeframes[timeframe]
        all_data = {}
        
        try:
            print(f"\nFetching {timeframe_name} data...")
            
            # Fetch candles for this timeframe
            candles = self.client.get_candles(timeframe=timeframe, days=days)
            
            if not candles:
                print(f"No {timeframe_name} candles received from API")
                return None
                
            print(f"Received {len(candles)} {timeframe_name} candles")
            
            # Convert to DataFrame
            data = []
            last_candle = None
            for candle in candles:
                if candle == last_candle:
                    print(f"Skipping duplicate {timeframe_name} candle: {candle}")
                    continue
                last_candle = candle
                data.append({
                    'timestamp': pd.to_datetime(int(candle.timestamp), unit='ms'),
                    'open': float(candle.open),
                    'high': float(candle.high),
                    'low': float(candle.low),
                    'close': float(candle.close),
                    'volume': float(candle.volume) if hasattr(candle, 'volume') else 0,
                    'volume_coin': float(candle.volume_coin) if hasattr(candle, 'volume_coin') else 0,
                    'volume_usd': float(candle.volume_usd) if hasattr(candle, 'volume_usd') else 0
                })
            
            df = pd.DataFrame(data)
            df.set_index('timestamp', inplace=True)
            
            # Sort by timestamp (oldest first)
            df.sort_index(inplace=True)
            
            # Save to CSV
            filename = f'historical_{timeframe_name}_{symbol.replace("-", "_")}_{days}d.csv'
            df.to_csv(filename)
            
            print(f"Saved {len(df)} {timeframe_name} candles to {filename}")
            print(f"Date range: {df.index[0]} to {df.index[-1]}")
            
            # Store in all_data
            all_data[timeframe_name] = df
            
            # Show sample data
            print(f"\nSample {timeframe_name} data:")
            print(df.head())
            print(f"\nLast 5 {timeframe_name} rows:")
            print(df.tail())
            
            return all_data
            
        except Exception as e:
            print(f"Error fetching historical data: {e}")
            import traceback
            traceback.print_exc()
            return None
        finally:
            # Close client connections
            try:
                self.client.close()
            except:
                pass

    def main(self):
        """Main function to fetch historical data"""
        print("Historical Data Fetcher for OKX")
        print("=" * 40)
        
        # You can modify these parameters
        print(f"Symbol: {self.symbol}")
        print(f"Days: {self.days}")
        print()
        
        # Fetch data
        all_data = self.fetch_historical_data()
        
        if all_data:
            print(f"\n✅ Success! Data saved for all timeframes to:")
            for timeframe_name, df in all_data.items():
                print(f"  - {timeframe_name}: {len(df)} candles")
            print(f"You can now run: python test_historical_prediction.py")
        else:
            print("\n❌ Failed to fetch historical data")

if __name__ == '__main__':
    # client = OKXClient(config['OKX'], settings['COIN'])
    data_fetcher = DataFetcher()
    data_fetcher.main() 