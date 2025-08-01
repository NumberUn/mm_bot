#!/usr/bin/env python3
"""
Prediction Module Backtester
Backtests prediction module with different weight configurations and optimizes weights
"""

import pandas as pd
import numpy as np
from typing import Dict, List, Tuple, Optional, Any
from dataclasses import dataclass
import itertools
import json
import time
from datetime import datetime, timedelta
import matplotlib.pyplot as plt
import seaborn as sns

from prediction_module import PredictionModule, MarketRegime
from weights_backtesting.market_condition_analyzer import MarketConditionAnalyzer, MarketCondition, MarketConditionResult
from core.enums import Candle

@dataclass
class BacktestResult:
    """Result of a single backtest run"""
    weight_config: Dict[str, Any]
    total_accuracy: float
    regime_accuracy: Dict[str, float]
    total_predictions: int
    correct_predictions: int
    avg_confidence: float
    execution_time: float

@dataclass
class WeightOptimizationResult:
    """Result of weight optimization"""
    best_weights: Dict[str, Any]
    best_accuracy: float
    all_results: List[BacktestResult]
    optimization_time: float
    iterations: int
    convergence_history: List[float]

class PredictionBacktester:
    """Backtests prediction module with different weight configurations"""
    
    def __init__(self, historical_data: pd.DataFrame, test_period_days: int = 30):
        self.historical_data = historical_data
        self.test_period_days = test_period_days
        self.condition_analyzer = MarketConditionAnalyzer()
        
        # Define weight ranges for optimization
        self.weight_ranges = {
            # Indicator weights
            'multi_timeframe': (0.1, 0.5),
            'momentum': (0.1, 0.4),
            'moving_averages': (0.1, 0.4),
            'macd': (0.05, 0.3),
            'rsi': (0.05, 0.25),
            
            # Timeframe weights
            'short_term': (0.3, 0.7),
            'medium_term': (0.2, 0.5),
            'long_term': (0.1, 0.4),
            
            # Moving average weights
            'short_ma': (0.2, 0.5),
            'medium_ma': (0.2, 0.5),
            'long_ma': (0.2, 0.6),
            
            # Volatility weights
            'atr_weight': (0.5, 0.9),
            'price_volatility_weight': (0.1, 0.5)
        }
    
    def run_single_backtest(self, weight_config: Dict[str, Any], 
                          start_date: Optional[str] = None) -> BacktestResult:
        """Run a single backtest with given weight configuration"""
        
        start_time = time.time()
        
        # Prepare test data
        test_df = self._prepare_test_data(start_date)
        
        # Create prediction module with custom weights (this adds technical indicators)
        prediction_module = self._create_prediction_module_with_weights(weight_config, test_df)
        
        # Use the prediction module's DataFrame with technical indicators for market condition analysis
        test_df_with_indicators = prediction_module.candles_df
        
        # Analyze market conditions using the DataFrame with indicators
        market_conditions = self.condition_analyzer.analyze_market_conditions(test_df_with_indicators)
        
        # Run predictions and evaluate
        results = self._evaluate_predictions(prediction_module, test_df, market_conditions)
        
        execution_time = time.time() - start_time
        
        return BacktestResult(
            weight_config=weight_config,
            total_accuracy=results['total_accuracy'],
            regime_accuracy=results['regime_accuracy'],
            total_predictions=results['total_predictions'],
            correct_predictions=results['correct_predictions'],
            avg_confidence=results['avg_confidence'],
            execution_time=execution_time
        )
    
    def optimize_weights(self, optimization_method: str = 'grid_search', 
                        max_iterations: int = 1000) -> WeightOptimizationResult:
        """Optimize prediction module weights"""
        
        start_time = time.time()
        
        if optimization_method == 'grid_search':
            return self._grid_search_optimization(max_iterations)
        elif optimization_method == 'genetic':
            return self._genetic_optimization(max_iterations)
        elif optimization_method == 'bayesian':
            return self._bayesian_optimization(max_iterations)
        else:
            raise ValueError(f"Unknown optimization method: {optimization_method}")
    
    def _prepare_test_data(self, start_date: Optional[str] = None) -> pd.DataFrame:
        """Prepare test data for backtesting"""
        
        if start_date:
            # Use data from specific start date
            start_datetime = pd.to_datetime(start_date)
            test_df = self.historical_data[self.historical_data.index >= start_datetime].copy()
        else:
            # Use last N days of data
            end_date = self.historical_data.index.max()
            start_date = end_date - timedelta(days=self.test_period_days)
            test_df = self.historical_data[self.historical_data.index >= start_date].copy()
        
        return test_df
    
    def _create_prediction_module_with_weights(self, weight_config: Dict[str, Any], 
                                             df: pd.DataFrame) -> PredictionModule:
        """Create prediction module with custom weights"""
        
        # Convert DataFrame to candles
        candles = self._df_to_candles(df)
        
        # Create prediction module
        prediction_module = PredictionModule(candles, tests=False)
        
        # Apply custom weights
        if 'indicator_weights' in weight_config:
            prediction_module.indicator_weights.update(weight_config['indicator_weights'])
        
        if 'timeframe_weights' in weight_config:
            prediction_module.timeframe_weights.update(weight_config['timeframe_weights'])
        
        if 'ma_weights' in weight_config:
            prediction_module.ma_weights.update(weight_config['ma_weights'])
        
        if 'volatility_score_weights' in weight_config:
            prediction_module.volatility_score_weights.update(weight_config['volatility_score_weights'])
        
        return prediction_module
    
    def _df_to_candles(self, df: pd.DataFrame) -> List[Candle]:
        """Convert DataFrame to list of Candle objects"""
        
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
        
        return candles
    
    def _evaluate_predictions(self, prediction_module: PredictionModule, 
                            test_df: pd.DataFrame, 
                            market_conditions: List[MarketConditionResult]) -> Dict:
        """Evaluate prediction accuracy against FUTURE market conditions"""
        
        predictions = []
        correct_predictions = 0
        total_predictions = 0
        regime_correct = {regime.value: 0 for regime in MarketRegime}
        regime_total = {regime.value: 0 for regime in MarketRegime}
        confidences = []
        
        # Use the longest indicator period plus a safety buffer
        longest_period = max(
            prediction_module.indicators_params['atr_long'],
            prediction_module.indicators_params['sma_long'],
            prediction_module.indicators_params['vol_long'],
            prediction_module.indicators_params['bb_long']
        )
        min_lookback = longest_period + 20  # Add 20 candles safety buffer
        start_index = min_lookback
        
        # Leave 20 candles at the end for future evaluation
        for i in range(start_index, len(test_df) - 20):
            try:
                # Get prediction for current candle i
                prediction = prediction_module._predict_single_candle(i)
                
                # Get future data (next 20 candles) for evaluation
                future_df = test_df.iloc[i+1:i+21]
                
                # Evaluate if prediction matches what actually happened in the future
                is_correct = self._evaluate_prediction_against_future(prediction, future_df)
                
                # DEBUG: Print first few predictions
                if total_predictions < 10:
                    print(f"DEBUG: Prediction {total_predictions}: Regime={prediction.regime.value}, Confidence={prediction.confidence:.3f}")
                    print(f"DEBUG: Index {i}: Predicted {prediction.regime.value} vs Future -> {'CORRECT' if is_correct else 'WRONG'}")
                
                if is_correct:
                    correct_predictions += 1
                    regime_correct[prediction.regime.value] += 1
                
                total_predictions += 1
                regime_total[prediction.regime.value] += 1
                confidences.append(prediction.confidence)
                
            except Exception as e:
                if total_predictions < 10:
                    print(f"Error evaluating prediction at index {i}: {e}")
                continue
        
        # Calculate accuracies
        total_accuracy = correct_predictions / total_predictions if total_predictions > 0 else 0
        avg_confidence = np.mean(confidences) if confidences else 0
        
        regime_accuracy = {}
        for regime in MarketRegime:
            if regime_total[regime.value] > 0:
                regime_accuracy[regime.value] = regime_correct[regime.value] / regime_total[regime.value]
            else:
                regime_accuracy[regime.value] = 0
        
        return {
            'total_accuracy': total_accuracy,
            'regime_accuracy': regime_accuracy,
            'total_predictions': total_predictions,
            'correct_predictions': correct_predictions,
            'avg_confidence': avg_confidence
        }
    
    def _evaluate_prediction_against_future(self, prediction: Any, future_df: pd.DataFrame) -> bool:
        """Evaluate if a prediction correctly predicted future market behavior"""
        
        if len(future_df) < 5:  # Need at least 5 future candles
            return False
        
        # Calculate actual future metrics
        future_prices = future_df['close'].values
        future_returns = future_df['close'].pct_change().dropna()
        
        # 1. Calculate actual future volatility
        future_volatility = future_returns.std() if len(future_returns) > 1 else 0
        
        # 2. Calculate actual future trend
        future_trend = (future_prices[-1] - future_prices[0]) / future_prices[0] if future_prices[0] > 0 else 0
        
        # 3. Determine actual future regime based on what happened
        actual_regime = self._classify_future_regime(future_volatility, future_trend, future_df)
        
        # 4. Compare predicted vs actual regime
        return prediction.regime == actual_regime
    
    def _classify_future_regime(self, volatility: float, trend: float, future_df: pd.DataFrame) -> MarketRegime:
        """Classify what regime actually occurred in the future data"""
        
        # Simple regime classification based on volatility and trend
        # Use similar thresholds as the market condition analyzer but for future data
        
        # High volatility threshold (from our data analysis)
        high_vol_threshold = 0.0018
        
        # Strong trend threshold
        strong_trend_threshold = 0.02  # 2% price change over 20 candles
        
        if volatility > high_vol_threshold:
            if abs(trend) > strong_trend_threshold:
                return MarketRegime.BREAKOUT
            else:
                return MarketRegime.VOLATILE
        elif abs(trend) > strong_trend_threshold:
            if trend > 0:
                return MarketRegime.TRENDING_UP
            else:
                return MarketRegime.TRENDING_DOWN
        else:
            return MarketRegime.FLAT
    
    def _find_market_condition_at_index(self, market_conditions: List[MarketConditionResult], 
                                       index: int) -> Optional[MarketConditionResult]:
        """Find market condition at a specific index"""
        
        for condition in market_conditions:
            if condition.start_index <= index <= condition.end_index:
                return condition
        
        return None
    
    def _grid_search_optimization(self, max_iterations: int) -> WeightOptimizationResult:
        """Grid search optimization"""
        
        print("Starting grid search optimization...")
        start_time = time.time()
        
        # Generate weight combinations
        weight_combinations = self._generate_weight_combinations(max_iterations)
        
        results = []
        best_accuracy = 0
        best_weights = None
        convergence_history = []
        
        for i, weight_config in enumerate(weight_combinations):
            print(f"Testing configuration {i+1}/{len(weight_combinations)}")
            
            try:
                result = self.run_single_backtest(weight_config)
                results.append(result)
                
                if result.total_accuracy > best_accuracy:
                    best_accuracy = result.total_accuracy
                    best_weights = weight_config
                
                convergence_history.append(best_accuracy)
                
                print(f"Accuracy: {result.total_accuracy:.3f}, Best: {best_accuracy:.3f}")
                
            except Exception as e:
                print(f"Error in configuration {i+1}: {e}")
                continue
        
        optimization_time = time.time() - start_time
        
        return WeightOptimizationResult(
            best_weights=best_weights or {},
            best_accuracy=best_accuracy,
            all_results=results,
            optimization_time=optimization_time,
            iterations=len(weight_combinations),
            convergence_history=convergence_history
        )
    
    def _generate_weight_combinations(self, max_iterations: int) -> List[Dict[str, Any]]:
        """Generate weight combinations for grid search"""
        
        # Create discrete values for each weight range
        weight_values = {}
        for param, (min_val, max_val) in self.weight_ranges.items():
            # Generate more values per parameter to ensure we get enough combinations
            num_values = min(3, max(2, max_iterations // len(self.weight_ranges)))
            weight_values[param] = np.linspace(min_val, max_val, num_values)
        
        # Generate combinations
        combinations = []
        param_names = list(weight_values.keys())
        param_values = list(weight_values.values())
        
        # Use itertools to generate combinations
        for values in itertools.product(*param_values):
            if len(combinations) >= max_iterations:
                break
            
            weight_config = {}
            for i, param in enumerate(param_names):
                weight_config[param] = values[i]
            
            # Normalize weights to sum to 1 for each group
            weight_config = self._normalize_weights(weight_config)
            combinations.append(weight_config)
        
        # If we still don't have enough combinations, add some random ones
        if len(combinations) < max_iterations:
            additional_needed = max_iterations - len(combinations)
            for _ in range(additional_needed):
                weight_config = {}
                for param, (min_val, max_val) in self.weight_ranges.items():
                    weight_config[param] = np.random.uniform(min_val, max_val)
                weight_config = self._normalize_weights(weight_config)
                combinations.append(weight_config)
        
        print(f"Generated {len(combinations)} weight combinations")
        return combinations
    
    def _normalize_weights(self, weight_config: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize weights to ensure they sum to 1 for each group"""
        
        # Normalize indicator weights
        indicator_weights = ['multi_timeframe', 'momentum', 'moving_averages', 'macd', 'rsi']
        indicator_sum = sum(weight_config.get(w, 0) for w in indicator_weights)
        if indicator_sum > 0:
            for w in indicator_weights:
                weight_config[w] = weight_config.get(w, 0) / indicator_sum
        
        # Normalize timeframe weights
        timeframe_weights = ['short_term', 'medium_term', 'long_term']
        timeframe_sum = sum(weight_config.get(w, 0) for w in timeframe_weights)
        if timeframe_sum > 0:
            for w in timeframe_weights:
                weight_config[w] = weight_config.get(w, 0) / timeframe_sum
        
        # Normalize MA weights
        ma_weights = ['short_ma', 'medium_ma', 'long_ma']
        ma_sum = sum(weight_config.get(w, 0) for w in ma_weights)
        if ma_sum > 0:
            for w in ma_weights:
                weight_config[w] = weight_config.get(w, 0) / ma_sum
        
        return weight_config
    
    def _genetic_optimization(self, max_iterations: int) -> WeightOptimizationResult:
        """Genetic algorithm optimization (placeholder)"""
        # TODO: Implement genetic algorithm
        raise NotImplementedError("Genetic optimization not yet implemented")
    
    def _bayesian_optimization(self, max_iterations: int) -> WeightOptimizationResult:
        """Bayesian optimization (placeholder)"""
        # TODO: Implement Bayesian optimization
        raise NotImplementedError("Bayesian optimization not yet implemented")
    
    def save_results(self, result: WeightOptimizationResult, filename: str):
        """Save optimization results to file"""
        
        # Convert to serializable format
        data = {
            'best_weights': result.best_weights,
            'best_accuracy': result.best_accuracy,
            'optimization_time': result.optimization_time,
            'iterations': result.iterations,
            'convergence_history': result.convergence_history,
            'timestamp': datetime.now().isoformat()
        }
        
        with open(filename, 'w') as f:
            json.dump(data, f, indent=2)
        
        print(f"Results saved to {filename}")
    
    def plot_optimization_results(self, result: WeightOptimizationResult, save_path: Optional[str] = None):
        """Plot optimization results"""
        
        fig, axes = plt.subplots(2, 2, figsize=(15, 10))
        
        # Convergence plot
        axes[0, 0].plot(result.convergence_history)
        axes[0, 0].set_title('Optimization Convergence')
        axes[0, 0].set_xlabel('Iteration')
        axes[0, 0].set_ylabel('Best Accuracy')
        axes[0, 0].grid(True)
        
        # Accuracy distribution
        accuracies = [r.total_accuracy for r in result.all_results]
        axes[0, 1].hist(accuracies, bins=20, alpha=0.7)
        axes[0, 1].set_title('Accuracy Distribution')
        axes[0, 1].set_xlabel('Accuracy')
        axes[0, 1].set_ylabel('Frequency')
        axes[0, 1].grid(True)
        
        # Best weights visualization
        if result.best_weights:
            weights = list(result.best_weights.keys())
            values = list(result.best_weights.values())
            axes[1, 0].barh(weights, values)
            axes[1, 0].set_title('Best Weight Configuration')
            axes[1, 0].set_xlabel('Weight Value')
        
        # Regime accuracy comparison
        if result.all_results:
            best_result = max(result.all_results, key=lambda x: x.total_accuracy)
            regimes = list(best_result.regime_accuracy.keys())
            accuracies = list(best_result.regime_accuracy.values())
            axes[1, 1].bar(regimes, accuracies)
            axes[1, 1].set_title('Regime Accuracy (Best Configuration)')
            axes[1, 1].set_ylabel('Accuracy')
            axes[1, 1].tick_params(axis='x', rotation=45)
        
        plt.tight_layout()
        
        if save_path:
            plt.savefig(save_path, dpi=300, bbox_inches='tight')
        
        plt.show() 