#!/usr/bin/env python3
"""
Test script to verify the backtesting system works correctly
"""

import sys
import os
import pandas as pd
import numpy as np
from datetime import datetime, timedelta

# Add parent directory to path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from market_condition_analyzer import MarketConditionAnalyzer, MarketCondition
from prediction_backtester import PredictionBacktester
from prediction_module import PredictionModule

def generate_test_data() -> pd.DataFrame:
    """Generate simple test data"""
    print("Generating test data...")
    
    # Generate 100 candles with basic OHLCV data
    timestamps = pd.date_range(start='2024-01-01', periods=100, freq='3T')
    
    # Simple trending data
    base_price = 100000
    prices = []
    for i in range(100):
        # Add some trend and noise
        price = base_price + i * 10 + np.random.normal(0, 50)
        prices.append(price)
    
    data = []
    for i, (timestamp, price) in enumerate(zip(timestamps, prices)):
        # Generate OHLCV
        high = price + abs(np.random.normal(0, 20))
        low = price - abs(np.random.normal(0, 20))
        open_price = price + np.random.normal(0, 10)
        close_price = price
        volume = np.random.uniform(1000, 5000)
        
        data.append({
            'timestamp': timestamp,
            'open': open_price,
            'high': high,
            'low': low,
            'close': close_price,
            'volume': volume
        })
    
    df = pd.DataFrame(data)
    df.set_index('timestamp', inplace=True)
    
    print(f"Generated {len(df)} test candles")
    return df

def test_market_condition_analyzer(df: pd.DataFrame):
    """Test market condition analyzer"""
    print("\nTesting Market Condition Analyzer...")
    
    try:
        from market_condition_analyzer import MarketConditionAnalyzer
        
        analyzer = MarketConditionAnalyzer(lookback_period=20)
        conditions = analyzer.analyze_market_conditions(df)
        
        print(f"✅ Analyzed {len(conditions)} market conditions")
        
        # Show some conditions
        for i, condition in enumerate(conditions[:3]):
            print(f"  Condition {i+1}: {condition.condition.value} "
                  f"(confidence: {condition.confidence:.2f}, "
                  f"duration: {condition.duration} candles)")
        
        return True
        
    except Exception as e:
        print(f"❌ Market condition analyzer failed: {e}")
        import traceback
        traceback.print_exc()
        return False

def test_prediction_backtester(df: pd.DataFrame):
    """Test prediction backtester"""
    print("\nTesting Prediction Backtester...")
    
    try:
        from prediction_backtester import PredictionBacktester
        
        backtester = PredictionBacktester(df, test_period_days=10)
        
        # Test with simple weights
        test_weights = {
            'indicator_weights': {
                'multi_timeframe': 0.30,
                'momentum': 0.25,
                'moving_averages': 0.20,
                'macd': 0.15,
                'rsi': 0.10
            }
        }
        
        result = backtester.run_single_backtest(test_weights)
        
        print(f"✅ Backtest completed successfully")
        print(f"  Total accuracy: {result.total_accuracy:.3f}")
        print(f"  Total predictions: {result.total_predictions}")
        print(f"  Correct predictions: {result.correct_predictions}")
        print(f"  Execution time: {result.execution_time:.2f}s")
        
        return True
        
    except Exception as e:
        print(f"❌ Prediction backtester failed: {e}")
        import traceback
        traceback.print_exc()
        return False

def test_synthetic_data_generation():
    """Test synthetic data generation"""
    print("\nTesting synthetic data generation...")
    
    try:
        from run_backtesting import generate_synthetic_data
        
        df = generate_synthetic_data(days=30)  # Just 30 days for testing
        
        print(f"✅ Generated {len(df)} synthetic candles")
        print(f"  Date range: {df.index[0]} to {df.index[-1]}")
        print(f"  Columns: {list(df.columns)}")
        print(f"  Price range: ${df['close'].min():.0f} - ${df['close'].max():.0f}")
        
        return True
        
    except Exception as e:
        print(f"❌ Synthetic data generation failed: {e}")
        import traceback
        traceback.print_exc()
        return False

def main():
    """Run all tests"""
    print("🧪 Testing Backtesting System")
    print("=" * 50)
    
    # Test 1: Imports
    if not test_imports():
        print("❌ Import tests failed. Exiting.")
        return
    
    # Test 2: Generate test data
    df = generate_test_data()
    
    # Test 3: Market condition analyzer
    if not test_market_condition_analyzer(df):
        print("❌ Market condition analyzer test failed.")
        return
    
    # Test 4: Prediction backtester
    if not test_prediction_backtester(df):
        print("❌ Prediction backtester test failed.")
        return
    
    # Test 5: Synthetic data generation
    if not test_synthetic_data_generation():
        print("❌ Synthetic data generation test failed.")
        return
    
    print("\n" + "=" * 50)
    print("✅ All tests passed! System is ready for real data.")
    print("\nNext steps:")
    print("1. Prepare your historical data (CSV format)")
    print("2. Run: python run_backtesting.py")
    print("3. Or use your own data: python run_backtesting.py your_data.csv")

if __name__ == "__main__":
    main() 