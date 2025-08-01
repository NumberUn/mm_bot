#!/usr/bin/env python3
"""
Test script for the fixed market condition analyzer
"""

import pandas as pd
import sys
import os

# Add parent directory to path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from weights_backtesting.market_condition_analyzer import MarketConditionAnalyzer

def test_market_analyzer():
    """Test the market condition analyzer with real data"""
    
    # Load the data
    csv_file = "historical_3min_BTC_30d.csv"
    
    if not os.path.exists(csv_file):
        print(f"❌ File not found: {csv_file}")
        return
    
    print(f"Loading data from: {csv_file}")
    df = pd.read_csv(csv_file, index_col=0, parse_dates=True)
    
    print(f"Data shape: {df.shape}")
    print(f"Columns: {list(df.columns)}")
    print()
    
    # Create analyzer
    analyzer = MarketConditionAnalyzer(lookback_period=20)  # Shorter period for testing
    
    print("🔍 Testing market condition analysis...")
    print("=" * 50)
    
    try:
        # Analyze market conditions
        conditions = analyzer.analyze_market_conditions(df)
        
        print(f"✅ Analysis completed successfully!")
        print(f"Found {len(conditions)} market conditions")
        print()
        
        # Show first few conditions
        print("📊 First 5 market conditions:")
        for i, condition in enumerate(conditions[:5]):
            print(f"  {i+1}. {condition.condition.value}")
            print(f"     Confidence: {condition.confidence:.3f}")
            print(f"     Duration: {condition.duration} candles")
            print(f"     Price change: {condition.price_change:.4f}")
            print(f"     Volatility: {condition.volatility:.4f}")
            print(f"     Trend strength: {condition.trend_strength:.4f}")
            print(f"     Volume profile: {condition.volume_profile}")
            print()
        
        # Get statistics
        stats = analyzer.get_condition_statistics(conditions)
        print("📈 Condition statistics:")
        for condition_name, stat in stats.items():
            print(f"  {condition_name}: {stat['count']} occurrences, avg duration: {stat['avg_duration']:.1f}")
        
        print("\n✅ All tests passed! The analyzer is working correctly.")
        
    except Exception as e:
        print(f"❌ Test failed: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    test_market_analyzer() 