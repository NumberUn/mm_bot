#!/usr/bin/env python3

import sys
import configparser
sys.path.append('.')

from prediction_module import PredictionModule
from fetch_historical_data import DataFetcher
from core.enums import Candle
import pandas as pd

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")

def test_integrated_prediction():
    """Test the prediction module with integrated extremes calculator"""
    
    print("=== TESTING INTEGRATED PREDICTION MODULE ===")
    
    # Load some test data
    print("Loading test data...")
    df = pd.read_csv("historical_3min_BTC_30d.csv")
    df['timestamp'] = pd.to_datetime(df['timestamp'])
    
    # Convert to candles (take first 200 rows for speed)
    candles = []
    for _, row in df.head(200).iterrows():
        candle = Candle(
            timestamp=int(row['timestamp'].timestamp() * 1000),
            open=row['open'],
            high=row['high'],
            low=row['low'],
            close=row['close'],
            volume=row['volume'],
            volume_coin=row['volume_coin'],
            volume_usd=row['volume_usd']
        )
        candles.append(candle)
    
    print(f"Created {len(candles)} test candles")
    
    # Initialize data fetcher
    data_fetcher = DataFetcher(config['OKX'], config['SETTINGS']['COIN'])
    
    # Initialize prediction module with auto extremes
    print("Initializing prediction module with extremes calculator...")
    prediction_module = PredictionModule(
        candles=candles,
        tests=True,
        fetch_historical_data_func=data_fetcher.fetch_historical_data
    )
    
    # Make a prediction
    print("\nMaking prediction...")
    result = prediction_module.predict_latest()
    
    print(f"\n=== PREDICTION RESULT ===")
    print(f"Regime: {result.regime}")
    print(f"Volatility Score: {result.volatility_score:.4f}")
    print(f"Trend Strength: {result.trend_strength:.4f}")
    print(f"Confidence: {result.confidence:.4f}")
    print(f"Recommended Action: {result.recommended_action}")
    print(f"Timestamp: {result.timestamp}")
    
    # Check if extremes were loaded
    if prediction_module.extremes_calculator and hasattr(prediction_module.extremes_calculator, 'extremes'):
        extremes = prediction_module.extremes_calculator.extremes
        print(f"\n=== EXTREMES STATUS ===")
        print(f"Loaded extremes for {len(extremes)} indicator groups:")
        for group in extremes.keys():
            print(f"  - {group}")
        
        # Test a few normalization examples
        print(f"\n=== NORMALIZATION EXAMPLES ===")
        test_roc = 0.01
        norm_roc = prediction_module.extremes_calculator.normalize_value(test_roc, 'roc', 'weighted', 'directional')
        print(f"ROC {test_roc:.3f} -> Normalized: {norm_roc:.3f}")
        
        test_momentum = 200.0
        norm_momentum = prediction_module.extremes_calculator.normalize_value(test_momentum, 'momentum', 'weighted', 'directional')
        print(f"Momentum {test_momentum:.1f} -> Normalized: {norm_momentum:.3f}")
        
    else:
        print(f"\nWARNING: Extremes calculator not initialized properly")
    
    print(f"\n=== TEST COMPLETED ===")

if __name__ == "__main__":
    test_integrated_prediction()