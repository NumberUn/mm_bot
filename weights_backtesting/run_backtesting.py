#!/usr/bin/env python3
"""
Backtesting Demo Script
Demonstrates how to use the backtesting system to optimize prediction module weights
"""

import pandas as pd
import numpy as np
import sys
import os
from datetime import datetime, timedelta

# Add current directory to path

from weights_backtesting.prediction_backtester import PredictionBacktester
from weights_backtesting.market_condition_analyzer import MarketConditionAnalyzer
from prediction_module import PredictionModule
from core.enums import Candle

def load_historical_data(file_path: str = None) -> pd.DataFrame:
    """Load historical data for backtesting"""
    file_path = "historical_3min_BTC_30d.csv"
    if file_path and os.path.exists(file_path):
        # Load from CSV file
        df = pd.read_csv(file_path, index_col=0, parse_dates=True)
        print(f"Loaded {len(df)} candles from {file_path}")
    else:
        # Generate synthetic data for demonstration
        print("Generating synthetic historical data for demonstration...")
        df = generate_synthetic_data()
    
    return df

def generate_synthetic_data(days: int = 365) -> pd.DataFrame:
    """Generate synthetic historical data for testing"""
    
    # Generate 3-minute candles for 1 year
    start_date = datetime.now() - timedelta(days=days)
    timestamps = pd.date_range(start=start_date, periods=days*480, freq='3T')  # 480 candles per day
    
    # Generate realistic price data with different market conditions
    np.random.seed(42)  # For reproducible results
    
    base_price = 100000  # BTC price
    prices = [base_price]
    
    # Create different market periods
    periods = [
        {'type': 'trending_up', 'length': 50, 'volatility': 0.02, 'trend': 0.001},
        {'type': 'volatile', 'length': 30, 'volatility': 0.05, 'trend': 0.0001},
        {'type': 'sideways', 'length': 40, 'volatility': 0.01, 'trend': 0.00001},
        {'type': 'trending_down', 'length': 45, 'volatility': 0.03, 'trend': -0.001},
        {'type': 'breakout', 'length': 20, 'volatility': 0.04, 'trend': 0.002},
        {'type': 'consolidation', 'length': 35, 'volatility': 0.008, 'trend': 0.00001},
    ]
    
    current_period = 0
    period_length = 0
    
    for i in range(1, len(timestamps)):
        if period_length >= periods[current_period]['length']:
            current_period = (current_period + 1) % len(periods)
            period_length = 0
        
        period = periods[current_period]
        
        # Generate price change
        volatility = period['volatility']
        trend = period['trend']
        
        # Add trend and random noise
        price_change = trend + np.random.normal(0, volatility)
        new_price = prices[-1] * (1 + price_change)
        prices.append(new_price)
        
        period_length += 1
    
    # Create DataFrame
    data = []
    for i, (timestamp, price) in enumerate(zip(timestamps, prices)):
        # Generate OHLCV data
        volatility = 0.01
        high = price * (1 + abs(np.random.normal(0, volatility)))
        low = price * (1 - abs(np.random.normal(0, volatility)))
        open_price = price * (1 + np.random.normal(0, volatility * 0.5))
        close_price = price
        volume = np.random.uniform(1000, 10000)
        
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
    
    print(f"Generated {len(df)} synthetic candles")
    return df

def analyze_market_conditions_demo(df: pd.DataFrame):
    """Demonstrate market condition analysis"""
    
    print("\n" + "="*60)
    print("MARKET CONDITION ANALYSIS DEMO")
    print("="*60)
    
    # DEBUG: Check data format
    print(f"DEBUG: DataFrame shape: {df.shape}")
    print(f"DEBUG: DataFrame columns: {list(df.columns)}")
    print(f"DEBUG: Index type: {type(df.index)}")
    print(f"DEBUG: First few timestamps: {df.index[:5]}")
    print(f"DEBUG: Last few timestamps: {df.index[-5:]}")
    print(f"DEBUG: Sample data:")
    print(df.head())
    
    # DEBUG: Check for technical indicators
    print(f"\nDEBUG: Technical indicators check:")
    indicator_columns = ['atr', 'sma_short', 'sma_long', 'ema_short', 'ema_long', 'macd', 'rsi_short', 'bb_upper_short', 'bb_lower_short']
    for col in indicator_columns:
        if col in df.columns:
            print(f"  {col}: Present (sample: {df[col].iloc[:3].tolist()})")
        else:
            print(f"  {col}: MISSING")
    
    # DEBUG: Check for NaN values
    print(f"\nDEBUG: NaN check:")
    for col in df.columns:
        nan_count = df[col].isna().sum()
        if nan_count > 0:
            print(f"  {col}: {nan_count} NaN values")
        else:
            print(f"  {col}: No NaN values")
    
    # Add technical indicators using prediction module
    print(f"\nDEBUG: Adding technical indicators...")
    from prediction_module import PredictionModule
    
    # Convert DataFrame to Candle objects for the prediction module
    candles = []
    for _, row in df.iterrows():
        candle_data = [
            row.name,  # timestamp
            row['open'],
            row['high'],
            row['low'],
            row['close'],
            row['volume'],
            row['volume_coin'],
            row['volume_usd']
        ]
        from core.enums import Candle
        candles.append(Candle(candle_data))
    
    # Create prediction module and add indicators
    prediction_module = PredictionModule(candles, tests=True)
    df_with_indicators = prediction_module.candles_df
    
    print(f"DEBUG: DataFrame with indicators shape: {df_with_indicators.shape}")
    print(f"DEBUG: New columns added: {[col for col in df_with_indicators.columns if col not in df.columns]}")
    
    # Check if key indicators were added
    key_indicators = ['atr', 'sma_short', 'sma_long', 'ema_short', 'ema_long', 'macd', 'rsi_short']
    for indicator in key_indicators:
        if indicator in df_with_indicators.columns:
            print(f"  {indicator}: Added successfully")
        else:
            print(f"  {indicator}: Still missing")
    
    # Use the DataFrame with indicators for analysis
    df = df_with_indicators
    
    analyzer = MarketConditionAnalyzer()
    conditions = analyzer.analyze_market_conditions(df)
    
    print(f"Found {len(conditions)} market conditions:")
    
    # Group by condition type
    condition_counts = {}
    for condition in conditions:
        condition_type = condition.condition.value
        if condition_type not in condition_counts:
            condition_counts[condition_type] = []
        condition_counts[condition_type].append(condition)
    
    for condition_type, condition_list in condition_counts.items():
        avg_duration = np.mean([c.duration for c in condition_list])
        avg_price_change = np.mean([c.price_change for c in condition_list])
        print(f"  {condition_type}: {len(condition_list)} periods, "
              f"avg duration: {avg_duration:.1f} candles, "
              f"avg price change: {avg_price_change:.2%}")
    
    # Get statistics
    stats = analyzer.get_condition_statistics(conditions)
    print(f"\nDetailed statistics available for {len(stats)} condition types")

def run_backtesting_demo(df: pd.DataFrame):
    """Demonstrate backtesting with different weight configurations"""
    
    print("\n" + "="*60)
    print("BACKTESTING DEMO")
    print("="*60)
    
    # Create backtester
    backtester = PredictionBacktester(df, test_period_days=30)
    
    # Test with default weights
    print("Testing with default weights...")
    default_weights = {
        'indicator_weights': {
            'multi_timeframe': 0.30,
            'momentum': 0.25,
            'moving_averages': 0.20,
            'macd': 0.15,
            'rsi': 0.10
        }
    }
    
    try:
        default_result = backtester.run_single_backtest(default_weights)
        print(f"Default weights accuracy: {default_result.total_accuracy:.3f}")
        print(f"Total predictions: {default_result.total_predictions}")
        print(f"Correct predictions: {default_result.correct_predictions}")
        print(f"Average confidence: {default_result.avg_confidence:.3f}")
        print(f"Execution time: {default_result.execution_time:.2f}s")
        
        print("\nRegime accuracy:")
        for regime, accuracy in default_result.regime_accuracy.items():
            print(f"  {regime}: {accuracy:.3f}")
        
        print("\nMarket conditions covered:")
        for condition in default_result.market_conditions_covered:
            print(f"  {condition}")
            
    except Exception as e:
        print(f"Error in default backtest: {e}")
    
    # Test with custom weights
    print("\nTesting with custom weights...")
    custom_weights = {
        'indicator_weights': {
            'multi_timeframe': 0.40,
            'momentum': 0.30,
            'moving_averages': 0.15,
            'macd': 0.10,
            'rsi': 0.05
        }
    }
    
    try:
        custom_result = backtester.run_single_backtest(custom_weights)
        print(f"Custom weights accuracy: {custom_result.total_accuracy:.3f}")
        print(f"Total predictions: {custom_result.total_predictions}")
        print(f"Correct predictions: {custom_result.correct_predictions}")
        print(f"Average confidence: {custom_result.avg_confidence:.3f}")
        print(f"Execution time: {custom_result.execution_time:.2f}s")
        
    except Exception as e:
        print(f"Error in custom backtest: {e}")

def run_optimization_demo(df: pd.DataFrame, max_iterations: int = 50):
    """Demonstrate weight optimization"""
    
    print("\n" + "="*60)
    print("WEIGHT OPTIMIZATION DEMO")
    print("="*60)
    
    print(f"Running optimization with max {max_iterations} iterations...")
    print("This may take a while...")
    
    backtester = PredictionBacktester(df, test_period_days=30)
    
    try:
        # Run optimization
        result = backtester.optimize_weights(
            optimization_method='grid_search',
            max_iterations=max_iterations
        )
        
        print(f"\nOptimization completed!")
        print(f"Best accuracy: {result.best_accuracy:.3f}")
        print(f"Total iterations: {result.iterations}")
        print(f"Optimization time: {result.optimization_time:.2f}s")
        
        print(f"\nBest weight configuration:")
        for param, value in result.best_weights.items():
            print(f"  {param}: {value:.3f}")
        
        # Save results
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        results_file = f"optimization_results_{timestamp}.json"
        backtester.save_results(result, results_file)
        
        # Plot results
        plot_file = f"optimization_plots_{timestamp}.png"
        backtester.plot_optimization_results(result, plot_file)
        
        print(f"\nResults saved to {results_file}")
        print(f"Plots saved to {plot_file}")
        
    except Exception as e:
        print(f"Error in optimization: {e}")
        import traceback
        traceback.print_exc()

def main():
    """Main function to run the backtesting demo"""
    
    print("Prediction Module Backtesting Demo")
    print("="*50)
    
    # Load or generate historical data
    df = load_historical_data()
    
    # Analyze market conditions
    analyze_market_conditions_demo(df)
    
    # Run backtesting demo
    run_backtesting_demo(df)
    
    # Run optimization demo (with limited iterations for demo)
    run_optimization_demo(df, max_iterations=20)
    
    print("\n" + "="*60)
    print("DEMO COMPLETED")
    print("="*60)
    print("\nNext steps:")
    print("1. Use real historical data by providing a CSV file path")
    print("2. Increase max_iterations for more thorough optimization")
    print("3. Try different optimization methods (genetic, bayesian)")
    print("4. Analyze results and fine-tune weight ranges")
    print("5. Implement the optimized weights in your live trading system")

if __name__ == "__main__":
    main() 