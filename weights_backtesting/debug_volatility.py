#!/usr/bin/env python3
"""
Debug script to analyze volatility distribution in the data
"""

import pandas as pd
import numpy as np
from weights_backtesting.market_condition_analyzer import MarketConditionAnalyzer

def analyze_volatility_distribution():
    """Analyze the actual volatility distribution in the data"""
    
    # Load data
    print("Loading data...")
    df = pd.read_csv('historical_3min_BTC_30d.csv', index_col=0, parse_dates=True)
    print(f"Data shape: {df.shape}")
    
    # Add technical indicators
    print("Adding technical indicators...")
    from prediction_module import PredictionModule
    from core.enums import Candle
    
    # Convert DataFrame to candles (same as backtesting system)
    candles = []
    for _, row in df.iterrows():
        # Candle class expects: [timestamp, open, high, low, close, volume, volume_coin, volume_usd]
        candle_data = [
            row.name,  # timestamp
            row['open'],
            row['high'],
            row['low'],
            row['close'],
            row.get('volume', 0),
            row.get('volume_coin', 0),
            row.get('volume_usd', 0)
        ]
        candle = Candle(candle_data)
        candles.append(candle)
    
    predictor = PredictionModule(candles, tests=False)
    df_with_indicators = predictor.candles_df.copy()
    print(f"DataFrame with indicators shape: {df_with_indicators.shape}")
    
    # Analyze volatility distribution
    print("\nAnalyzing volatility distribution...")
    
    # Calculate volatility using the same method as the analyzer
    analyzer = MarketConditionAnalyzer()
    
    volatilities = []
    price_changes = []
    trend_strengths = []
    volume_profiles = []
    
    lookback_period = 50
    for i in range(lookback_period, min(len(df_with_indicators), lookback_period + 1000)):  # Sample first 1000 periods
        analysis_df = df_with_indicators.iloc[i-lookback_period:i]
        
        try:
            volatility = analyzer._calculate_volatility(analysis_df)
            price_change = analyzer._calculate_price_change(analysis_df)
            trend_strength = analyzer._calculate_trend_strength(analysis_df)
            volume_profile = analyzer._analyze_volume_profile(analysis_df)
            
            volatilities.append(volatility)
            price_changes.append(price_change)
            trend_strengths.append(trend_strength)
            volume_profiles.append(volume_profile)
            
        except Exception as e:
            print(f"Error at index {i}: {e}")
            continue
    
    # Analyze distributions
    print(f"\nVolatility Analysis (n={len(volatilities)}):")
    print(f"  Mean: {np.mean(volatilities):.6f}")
    print(f"  Std: {np.std(volatilities):.6f}")
    print(f"  Min: {np.min(volatilities):.6f}")
    print(f"  Max: {np.max(volatilities):.6f}")
    print(f"  Median: {np.median(volatilities):.6f}")
    print(f"  95th percentile: {np.percentile(volatilities, 95):.6f}")
    print(f"  99th percentile: {np.percentile(volatilities, 99):.6f}")
    
    print(f"\nCurrent thresholds:")
    print(f"  high_volatility: {analyzer.thresholds['high_volatility']}")
    print(f"  low_volatility: {analyzer.thresholds['low_volatility']}")
    
    # Count how many would be classified as high volatility
    high_vol_count = sum(1 for v in volatilities if v > analyzer.thresholds['high_volatility'])
    low_vol_count = sum(1 for v in volatilities if v < analyzer.thresholds['low_volatility'])
    
    print(f"\nClassification counts:")
    print(f"  High volatility (> {analyzer.thresholds['high_volatility']}): {high_vol_count}/{len(volatilities)} ({high_vol_count/len(volatilities)*100:.1f}%)")
    print(f"  Low volatility (< {analyzer.thresholds['low_volatility']}): {low_vol_count}/{len(volatilities)} ({low_vol_count/len(volatilities)*100:.1f}%)")
    
    # Analyze price changes
    print(f"\nPrice Change Analysis:")
    print(f"  Mean: {np.mean(price_changes):.6f}")
    print(f"  Std: {np.std(price_changes):.6f}")
    print(f"  Min: {np.min(price_changes):.6f}")
    print(f"  Max: {np.max(price_changes):.6f}")
    
    # Count potential breakouts
    breakout_up_count = sum(1 for pc in price_changes if pc > 0.02)
    breakout_down_count = sum(1 for pc in price_changes if pc < -0.02)
    
    print(f"\nPotential breakouts:")
    print(f"  Breakout up (> 2%): {breakout_up_count}/{len(price_changes)} ({breakout_up_count/len(price_changes)*100:.1f}%)")
    print(f"  Breakout down (< -2%): {breakout_down_count}/{len(price_changes)} ({breakout_down_count/len(price_changes)*100:.1f}%)")
    
    # Analyze volume profiles
    volume_profile_counts = {}
    for profile in volume_profiles:
        volume_profile_counts[profile] = volume_profile_counts.get(profile, 0) + 1
    
    print(f"\nVolume profiles:")
    for profile, count in volume_profile_counts.items():
        print(f"  {profile}: {count}/{len(volume_profiles)} ({count/len(volume_profiles)*100:.1f}%)")
    
    # Suggest new thresholds
    print(f"\nSuggested new thresholds:")
    suggested_high_vol = np.percentile(volatilities, 80)  # Top 20% as high volatility
    suggested_low_vol = np.percentile(volatilities, 20)   # Bottom 20% as low volatility
    
    print(f"  high_volatility: {suggested_high_vol:.6f} (would classify {sum(1 for v in volatilities if v > suggested_high_vol)}/{len(volatilities)} periods)")
    print(f"  low_volatility: {suggested_low_vol:.6f} (would classify {sum(1 for v in volatilities if v < suggested_low_vol)}/{len(volatilities)} periods)")

if __name__ == "__main__":
    analyze_volatility_distribution() 