#!/usr/bin/env python3
"""
Debug script to analyze regime classification issues
"""

import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
from prediction_module import PredictionModule, MarketRegime
from test_historical_prediction import DummyClient
from core.enums import Candle

def _df_to_candles(df):
    """Convert DataFrame to list of Candle objects"""
    candles = []
    for _, row in df.iterrows():
        candle = Candle([
            row.name,
            row['open'],
            row['high'],
            row['low'],
            row['close'],
            row['volume'],
            row['volume_coin'],
            row['volume_usd']
        ])
        candles.append(candle)
    return candles

def debug_regime_classification():
    """Debug regime classification issues"""
    
    # Load data
    print("Loading historical data...")
    df = pd.read_csv('historical_3min_BTC_30d.csv', index_col=0, parse_dates=True)
    print(f"Loaded {len(df)} candles")
    
    # Convert to candles and initialize prediction module
    candles = _df_to_candles(df)
    prediction_module = PredictionModule(candles, tests=True)
    
    # Get the full DataFrame with indicators
    full_df = prediction_module.get_start_candles_dataframe(candles)
    
    # Analyze specific problematic periods
    problematic_periods = [
        (14050, "Large red candle classified as FLAT"),
        (14450, "Sharp drop classified as BREAKOUT"),
        (14500, "Small candles classified as VOLATILE"),
        (14100, "Strong uptrend period"),
        (14200, "Strong downtrend period")
    ]
    
    print("\n" + "="*80)
    print("REGIME CLASSIFICATION DEBUG ANALYSIS")
    print("="*80)
    
    for candle_idx, description in problematic_periods:
        if candle_idx >= len(full_df):
            continue
            
        print(f"\n--- {description} (Candle {candle_idx}) ---")
        
        # Get raw values
        volatility_score = prediction_module.calculate_volatility_score(full_df, candle_idx)
        trend_strength = prediction_module.calculate_single_timeframe_trend_strength(full_df, candle_idx)
        confidence_factors = prediction_module._calculate_comprehensive_confidence_factors(full_df, candle_idx)
        
        # Get regime prediction
        prediction = prediction_module._predict_single_candle(candle_idx)
        
        # Print raw values
        print(f"Raw Values:")
        print(f"  Volatility Score: {volatility_score:.4f}")
        print(f"  Trend Strength: {trend_strength:.4f}")
        print(f"  Indicator Agreement: {confidence_factors['indicator_agreement']:.4f}")
        print(f"  Volatility Stability: {confidence_factors['volatility_stability']:.4f}")
        print(f"  Directional Bias: {confidence_factors['directional_bias']:.4f}")
        print(f"  Volume Quality: {confidence_factors['volume_quality']:.4f}")
        print(f"  BB Quality: {confidence_factors['bb_quality']:.4f}")
        
        # Print price action
        current_price = full_df['close'].iloc[candle_idx]
        prev_price = full_df['close'].iloc[candle_idx-1] if candle_idx > 0 else current_price
        price_change = (current_price - prev_price) / prev_price * 100
        
        print(f"Price Action:")
        print(f"  Current Price: ${current_price:.2f}")
        print(f"  Price Change: {price_change:.2f}%")
        print(f"  High: ${full_df['high'].iloc[candle_idx]:.2f}")
        print(f"  Low: ${full_df['low'].iloc[candle_idx]:.2f}")
        print(f"  Volume: {full_df['volume'].iloc[candle_idx]:.0f}")
        
        # Print regime scores
        regime_scores = prediction_module._calculate_regime_scores(
            volatility_score, trend_strength,
            confidence_factors['indicator_agreement'],
            confidence_factors['volatility_stability'],
            confidence_factors['directional_bias'],
            confidence_factors['volume_quality'],
            confidence_factors['bb_quality']
        )
        
        print(f"Regime Scores:")
        for regime, score in sorted(regime_scores.items(), key=lambda x: x[1], reverse=True):
            regime_name = regime.name
            print(f"  {regime_name}: {score:.4f}")
        
        print(f"Predicted Regime: {prediction.regime.name}")
        print(f"Confidence: {prediction.confidence:.4f}")
        
        # Check if prediction makes sense
        if abs(price_change) > 2.0 and prediction.regime == MarketRegime.FLAT:
            print("  ⚠️  ISSUE: Large price change but classified as FLAT")
        elif abs(price_change) < 0.5 and prediction.regime == MarketRegime.VOLATILE:
            print("  ⚠️  ISSUE: Small price change but classified as VOLATILE")
        elif abs(price_change) > 3.0 and prediction.regime == MarketRegime.BREAKOUT:
            print("  ✓  BREAKOUT classification seems reasonable")
        elif abs(price_change) < 0.2 and prediction.regime == MarketRegime.FLAT:
            print("  ✓  FLAT classification seems reasonable")
    
    # Analyze regime distribution in a specific range
    print(f"\n" + "="*80)
    print("REGIME DISTRIBUTION ANALYSIS (Candles 14000-15000)")
    print("="*80)
    
    start_idx = 14000
    end_idx = min(15000, len(full_df))
    
    regime_counts = {regime: 0 for regime in MarketRegime}
    total_predictions = 0
    
    for i in range(start_idx, end_idx):
        prediction = prediction_module._predict_single_candle(i)
        if prediction and prediction.regime:
            regime_counts[prediction.regime] += 1
            total_predictions += 1
    
    print(f"Total predictions: {total_predictions}")
    for regime, count in regime_counts.items():
        percentage = (count / total_predictions * 100) if total_predictions > 0 else 0
        print(f"{regime.name}: {count} ({percentage:.1f}%)")

if __name__ == "__main__":
    debug_regime_classification() 