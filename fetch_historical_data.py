import pandas as pd
import time
from datetime import datetime, timedelta
from clients.okx import OKXClient
import configparser
import os

def load_config():
    """Load configuration from config.ini"""
    config = configparser.ConfigParser()
    config.read('config.ini')
    return config

def fetch_historical_data(symbol='BTC', days=30):
    """
    Fetch historical data for multiple timeframes from OKX
    
    Args:
        symbol: Trading pair symbol (default: BTC)
        days: Number of days to fetch (default: 30)
    """
    print(f"Fetching {days} days of historical data for {symbol}...")
    
    # Load configuration
    config = load_config()
    
    # Initialize OKX client
    client = OKXClient(
        config=config['OKX'],
        symbol=symbol
    )
    
    # Define timeframes to fetch
    timeframes = [
        {'name': '3min', 'minutes': 3},
        {'name': '15min', 'minutes': 15}, 
        {'name': '1hour', 'minutes': 60}
    ]
    
    all_data = {}
    
    try:
        for timeframe in timeframes:
            print(f"\nFetching {timeframe['name']} data...")
            
            # Fetch candles for this timeframe
            candles = client.get_candles(timeframe=timeframe['minutes'], days=days)
            
            if not candles:
                print(f"No {timeframe['name']} candles received from API")
                continue
                
            print(f"Received {len(candles)} {timeframe['name']} candles")
            
            # Convert to DataFrame
            data = []
            last_candle = None
            for candle in candles:
                if candle == last_candle:
                    print(f"Skipping duplicate {timeframe['name']} candle: {candle}")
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
            filename = f'historical_{timeframe["name"]}_{symbol.replace("-", "_")}_{days}d.csv'
            df.to_csv(filename)
            
            print(f"Saved {len(df)} {timeframe['name']} candles to {filename}")
            print(f"Date range: {df.index[0]} to {df.index[-1]}")
            
            # Store in all_data
            all_data[timeframe['name']] = df
            
            # Show sample data
            print(f"\nSample {timeframe['name']} data:")
            print(df.head())
            print(f"\nLast 5 {timeframe['name']} rows:")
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
            client.close()
        except:
            pass

def main():
    """Main function to fetch historical data"""
    print("Historical Data Fetcher for OKX")
    print("=" * 40)
    
    # You can modify these parameters
    symbol = 'BTC'  # Change to your preferred symbol
    days = 30  # Number of days to fetch
    
    print(f"Symbol: {symbol}")
    print(f"Days: {days}")
    print()
    
    # Fetch data
    all_data = fetch_historical_data(symbol, days)
    
    if all_data:
        print(f"\n✅ Success! Data saved for all timeframes to:")
        for timeframe_name, df in all_data.items():
            print(f"  - {timeframe_name}: {len(df)} candles")
        print(f"You can now run: python test_historical_prediction.py")
    else:
        print("\n❌ Failed to fetch historical data")

if __name__ == '__main__':
    main() 