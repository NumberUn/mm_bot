# Prediction Module Backtesting System

This system allows you to optimize the weights of your prediction module using historical data and backtesting. It recognizes market conditions from historical data and evaluates how well your prediction module performs in different market environments.

## Overview

The backtesting system consists of three main components:

1. **Market Condition Analyzer** (`market_condition_analyzer.py`)
   - Recognizes market conditions from historical data
   - Identifies trends, volatility, breakouts, and consolidation periods
   - Provides ground truth for evaluating predictions

2. **Prediction Backtester** (`prediction_backtester.py`)
   - Tests prediction module with different weight configurations
   - Evaluates prediction accuracy against recognized market conditions
   - Optimizes weights using various algorithms

3. **Demo Script** (`run_backtesting.py`)
   - Demonstrates how to use the system
   - Provides examples of weight optimization
   - Generates synthetic data for testing

## Market Condition Recognition

The system recognizes the following market conditions:

- **STRONG_UPTREND**: Strong upward trend with high confidence
- **WEAK_UPTREND**: Weak upward trend
- **STRONG_DOWNTREND**: Strong downward trend with high confidence
- **WEAK_DOWNTREND**: Weak downward trend
- **HIGH_VOLATILITY**: High volatility with uncertain direction
- **LOW_VOLATILITY**: Low volatility period
- **BREAKOUT_UP**: Upward breakout from consolidation
- **BREAKOUT_DOWN**: Downward breakout from consolidation
- **CONSOLIDATION**: Sideways movement with low volatility
- **SIDEWAYS_BULLISH**: Sideways with slight bullish bias
- **SIDEWAYS_BEARISH**: Sideways with slight bearish bias

## How It Works

### 1. Market Condition Analysis

```python
from market_condition_analyzer import MarketConditionAnalyzer

# Create analyzer
analyzer = MarketConditionAnalyzer(lookback_period=50)

# Analyze market conditions
conditions = analyzer.analyze_market_conditions(historical_df)

# Get statistics
stats = analyzer.get_condition_statistics(conditions)
```

### 2. Single Backtest

```python
from prediction_backtester import PredictionBacktester

# Create backtester
backtester = PredictionBacktester(historical_data, test_period_days=30)

# Define weight configuration
weights = {
    'indicator_weights': {
        'multi_timeframe': 0.30,
        'momentum': 0.25,
        'moving_averages': 0.20,
        'macd': 0.15,
        'rsi': 0.10
    }
}

# Run backtest
result = backtester.run_single_backtest(weights)
print(f"Accuracy: {result.total_accuracy:.3f}")
```

### 3. Weight Optimization

```python
# Run optimization
result = backtester.optimize_weights(
    optimization_method='grid_search',
    max_iterations=1000
)

print(f"Best accuracy: {result.best_accuracy:.3f}")
print(f"Best weights: {result.best_weights}")
```

## Getting Started

### 1. Install Dependencies

```bash
pip install pandas numpy matplotlib seaborn
```

### 2. Run the Demo

```bash
python run_backtesting.py
```

This will:
- Generate synthetic historical data
- Analyze market conditions
- Run backtests with different weights
- Optimize weights using grid search
- Save results and generate plots

### 3. Use Your Own Data

```python
import pandas as pd
from run_backtesting import load_historical_data

# Load your historical data
df = load_historical_data('your_data.csv')

# Run backtesting
from run_backtesting import run_backtesting_demo
run_backtesting_demo(df)
```

## Data Format

Your historical data should be a CSV file with the following columns:

```csv
timestamp,open,high,low,close,volume
2025-01-01 00:00:00,100000,100100,99900,100050,5000
2025-01-01 00:03:00,100050,100150,99950,100100,6000
...
```

## Weight Optimization

### Available Weights

The system optimizes the following weight categories:

1. **Indicator Weights**
   - `multi_timeframe`: Weight for multi-timeframe analysis
   - `momentum`: Weight for momentum indicators
   - `moving_averages`: Weight for moving average analysis
   - `macd`: Weight for MACD signals
   - `rsi`: Weight for RSI signals

2. **Timeframe Weights**
   - `short_term`: Weight for short-term analysis
   - `medium_term`: Weight for medium-term analysis
   - `long_term`: Weight for long-term analysis

3. **Moving Average Weights**
   - `short_ma`: Weight for short moving averages
   - `medium_ma`: Weight for medium moving averages
   - `long_ma`: Weight for long moving averages

4. **Volatility Weights**
   - `atr_weight`: Weight for ATR-based volatility
   - `price_volatility_weight`: Weight for price-based volatility

### Optimization Methods

1. **Grid Search** (Implemented)
   - Tests all combinations of weight values
   - Most thorough but computationally expensive
   - Good for small parameter spaces

2. **Genetic Algorithm** (Planned)
   - Uses evolutionary algorithms
   - More efficient for large parameter spaces
   - Can find global optima

3. **Bayesian Optimization** (Planned)
   - Uses probabilistic models
   - Very efficient for expensive evaluations
   - Good for continuous parameters

## Evaluation Metrics

The system evaluates predictions using:

1. **Total Accuracy**: Overall prediction accuracy
2. **Regime Accuracy**: Accuracy for each market regime
3. **Condition Accuracy**: Accuracy for each market condition
4. **Confidence**: Average prediction confidence
5. **Coverage**: Number of market conditions covered

## Example Results

```
Optimization completed!
Best accuracy: 0.723
Total iterations: 1000
Optimization time: 45.23s

Best weight configuration:
  multi_timeframe: 0.350
  momentum: 0.280
  moving_averages: 0.180
  macd: 0.120
  rsi: 0.070
  short_term: 0.450
  medium_term: 0.320
  long_term: 0.230
```

## Advanced Usage

### Custom Weight Ranges

```python
# Modify weight ranges before optimization
backtester.weight_ranges.update({
    'multi_timeframe': (0.2, 0.6),  # Wider range
    'momentum': (0.15, 0.45),       # Different range
})
```

### Multiple Test Periods

```python
# Test on different time periods
periods = ['2024-01-01', '2024-04-01', '2024-07-01']

for start_date in periods:
    result = backtester.run_single_backtest(weights, start_date)
    print(f"Period {start_date}: {result.total_accuracy:.3f}")
```

### Custom Evaluation

```python
# Define custom evaluation criteria
def custom_evaluator(prediction, condition):
    # Your custom logic here
    return prediction.regime == expected_regime

# Use in backtesting
backtester._evaluate_single_prediction = custom_evaluator
```

## Best Practices

1. **Use Sufficient Data**: At least 6 months of historical data for reliable results
2. **Test Multiple Periods**: Avoid overfitting by testing on different time periods
3. **Start Small**: Begin with grid search and limited iterations
4. **Monitor Convergence**: Check if optimization is improving results
5. **Validate Results**: Test optimized weights on out-of-sample data

## Troubleshooting

### Common Issues

1. **Low Accuracy**: 
   - Check data quality
   - Adjust market condition thresholds
   - Try different weight ranges

2. **Slow Performance**:
   - Reduce max_iterations
   - Use smaller test periods
   - Optimize data preprocessing

3. **Memory Issues**:
   - Reduce lookback period
   - Use smaller datasets
   - Process data in chunks

### Debug Mode

```python
# Enable debug logging
import logging
logging.basicConfig(level=logging.DEBUG)

# Run with verbose output
result = backtester.run_single_backtest(weights, verbose=True)
```

## Integration with Live Trading

Once you have optimized weights:

1. **Update Prediction Module**:
```python
# Apply optimized weights
prediction_module.indicator_weights = optimized_weights['indicator_weights']
prediction_module.timeframe_weights = optimized_weights['timeframe_weights']
```

2. **Monitor Performance**:
   - Track prediction accuracy in live trading
   - Re-optimize periodically (monthly/quarterly)
   - Adjust for changing market conditions

3. **Risk Management**:
   - Start with small position sizes
   - Monitor drawdowns
   - Have fallback strategies

## Future Enhancements

- [ ] Genetic algorithm optimization
- [ ] Bayesian optimization
- [ ] Real-time optimization
- [ ] Multi-asset optimization
- [ ] Risk-adjusted metrics
- [ ] Ensemble methods
- [ ] Machine learning integration

## Support

For questions or issues:
1. Check the demo script for examples
2. Review the code comments
3. Test with synthetic data first
4. Validate your input data format

Happy backtesting! 🚀 