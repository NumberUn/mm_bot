import pandas as pd
import os
import glob
from prediction_module import PredictionModule, MarketRegime
import matplotlib.pyplot as plt
import numpy as np

class DummyClient:
    """Dummy client for testing with historical data"""
    def __init__(self, df):
        self.df = df
        
    def get_candles(self, timeframe_minutes=None, days=None):
        # Convert DataFrame back to candle objects
        candles = []
        for ts, row in self.df.iterrows():
            candle = type('Candle', (), {
                'timestamp': int(ts.timestamp() * 1000),
                'open': row['open'],
                'high': row['high'],
                'low': row['low'],
                'close': row['close'],
                'volume': row['volume'],
                'volume_coin': row.get('volume_coin', 0),
                'volume_usd': row.get('volume_usd', 0)
            })()
            candles.append(candle)
        return candles

def find_historical_data_file():
    """Find the most recent historical data file"""
    # Look for files matching the pattern
    pattern = 'historical_3m_*.csv'
    files = glob.glob(pattern)
    
    if not files:
        print("No historical data files found!")
        print("Please run: python fetch_historical_data.py")
        return None
    
    # Get the most recent file
    latest_file = max(files, key=os.path.getctime)
    print(f"Using historical data file: {latest_file}")
    return latest_file

def load_historical_data(filename):
    """Load historical data from CSV file"""
    try:
        df = pd.read_csv(filename, parse_dates=['timestamp'], index_col='timestamp')
        print(f"Loaded {len(df)} rows of historical data from {filename}")
        print(f"Date range: {df.index[0]} to {df.index[-1]}")
        print(f"Columns: {list(df.columns)}")
        return df
    except Exception as e:
        print(f"Error loading {filename}: {e}")
        return None

def load_multi_timeframe_data(symbol='BTC', days=30):
    """Load multi-timeframe data from CSV files"""
    timeframes = ['3min', '15min', '1hour']
    multi_tf_data = {}
    
    for tf in timeframes:
        filename = f'historical_{tf}_{symbol.replace("-", "_")}_{days}d.csv'
        try:
            if os.path.exists(filename):
                df = pd.read_csv(filename, index_col='timestamp', parse_dates=True)
                multi_tf_data[tf] = df
                print(f"Loaded {tf}: {len(df)} candles from {filename}")
            else:
                print(f"Warning: {filename} not found")
        except Exception as e:
            print(f"Error loading {tf} data: {e}")
    
    return multi_tf_data

def run_predictions(df, lookback_periods=120):
    """Run predictions over historical data"""
    print(f"\nRunning predictions with lookback_periods={lookback_periods}...")
    
    # Create dummy client and prediction module
    client = DummyClient(df)
    predictor = PredictionModule(client, lookback_periods=lookback_periods, tests=True)

    # Calculate real volatility thresholds from the data
    print("Calculating volatility thresholds from historical data...")
    predictor.volatility_thresholds = predictor.calculate_volatility_thresholds(df)
    print()

    # Run predictions over the data
    results = []
    start_idx = max(lookback_periods, 120)  # Ensure we have enough data for all indicators
    
    for i in range(start_idx, len(df)):
        if i % 100 == 0:  # Progress indicator
            print(f"Processing row {i}/{len(df)} ({i/len(df)*100:.1f}%)")
            
        sub_df = df.iloc[:i+1]
        client.df = sub_df  # Update dummy client to only provide up to this point
        
        try:
            pred = predictor.predict()
            results.append({
                'timestamp': sub_df.index[-1],
                'close': sub_df['close'].iloc[-1],
                'regime': pred.regime.value,
                'volatility': pred.volatility_score,
                'trend_strength': pred.trend_strength,
                'confidence': pred.confidence,
                'action': pred.recommended_action
            })
        except Exception as e:
            print(f"Error at row {i}: {e}")
            continue

    # Now evaluate predictions
    print(f"\nEvaluating prediction accuracy...")
    evaluations = predictor.evaluate_historical_predictions(df, evaluation_period=20)
    
    return results, evaluations

def analyze_results(results_df):
    """Analyze and display prediction results"""
    print("\n" + "="*60)
    print("PREDICTION RESULTS ANALYSIS")
    print("="*60)
    
    # Basic statistics
    print(f"Total predictions: {len(results_df)}")
    print(f"Date range: {results_df['timestamp'].min()} to {results_df['timestamp'].max()}")
    
    # Regime distribution
    print(f"\nRegime Distribution:")
    regime_counts = results_df['regime'].value_counts()
    for regime, count in regime_counts.items():
        percentage = (count / len(results_df)) * 100
        print(f"  {regime}: {count} ({percentage:.1f}%)")
    
    # Action distribution
    print(f"\nAction Distribution:")
    action_counts = results_df['action'].value_counts()
    for action, count in action_counts.items():
        percentage = (count / len(results_df)) * 100
        print(f"  {action}: {count} ({percentage:.1f}%)")
    
    # Average metrics
    print(f"\nAverage Metrics:")
    print(f"  Volatility Score: {results_df['volatility'].mean():.3f}")
    print(f"  Trend Strength: {results_df['trend_strength'].mean():.3f}")
    print(f"  Confidence: {results_df['confidence'].mean():.3f}")
    
    # Show recent predictions
    print(f"\nLast 10 Predictions:")
    print(results_df.tail(10)[['timestamp', 'close', 'regime', 'action', 'confidence']].to_string(index=False))

def analyze_evaluations(evaluations):
    """Analyze and display evaluation results"""
    if not evaluations:
        print("\nNo evaluations available")
        return
        
    print("\n" + "="*60)
    print("PREDICTION ACCURACY ANALYSIS")
    print("="*60)
    
    # Calculate statistics
    overall_accuracies = [e.overall_accuracy for e in evaluations]
    regime_accuracies = [e.regime_accuracy for e in evaluations]
    trend_accuracies = [e.trend_accuracy for e in evaluations]
    price_accuracies = [e.price_target_accuracy for e in evaluations]
    
    print(f"Total Evaluations: {len(evaluations)}")
    print(f"Evaluation Period: {evaluations[0].evaluation_period} candles")
    
    print(f"\nAccuracy Statistics:")
    print(f"  Overall Accuracy: {np.mean(overall_accuracies):.3f} ± {np.std(overall_accuracies):.3f}")
    print(f"  Regime Accuracy:  {np.mean(regime_accuracies):.3f} ± {np.std(regime_accuracies):.3f}")
    print(f"  Trend Accuracy:   {np.mean(trend_accuracies):.3f} ± {np.std(trend_accuracies):.3f}")
    print(f"  Price Accuracy:   {np.mean(price_accuracies):.3f} ± {np.std(price_accuracies):.3f}")
    
    # Success rates
    high_accuracy = sum(1 for acc in overall_accuracies if acc > 0.7)
    medium_accuracy = sum(1 for acc in overall_accuracies if 0.5 <= acc <= 0.7)
    low_accuracy = sum(1 for acc in overall_accuracies if acc < 0.5)
    
    print(f"\nSuccess Rate Analysis:")
    print(f"  High Accuracy (>70%): {high_accuracy} ({high_accuracy/len(evaluations)*100:.1f}%)")
    print(f"  Medium Accuracy (50-70%): {medium_accuracy} ({medium_accuracy/len(evaluations)*100:.1f}%)")
    print(f"  Low Accuracy (<50%): {low_accuracy} ({low_accuracy/len(evaluations)*100:.1f}%)")
    
    # Show best and worst predictions
    best_eval = max(evaluations, key=lambda x: x.overall_accuracy)
    worst_eval = min(evaluations, key=lambda x: x.overall_accuracy)
    
    print(f"\nBest Prediction:")
    print(f"  Overall Accuracy: {best_eval.overall_accuracy:.3f}")
    print(f"  Predicted Regime: {best_eval.prediction.regime.value}")
    print(f"  Actual Price Change: {best_eval.actual_price_change*100:.2f}%")
    print(f"  Timestamp: {best_eval.prediction.timestamp}")
    
    print(f"\nWorst Prediction:")
    print(f"  Overall Accuracy: {worst_eval.overall_accuracy:.3f}")
    print(f"  Predicted Regime: {worst_eval.prediction.regime.value}")
    print(f"  Actual Price Change: {worst_eval.actual_price_change*100:.2f}%")
    print(f"  Timestamp: {worst_eval.prediction.timestamp}")
    
    # Show recent evaluations
    print(f"\nLast 10 Evaluations:")
    for i, eval_result in enumerate(evaluations[-10:]):
        print(f"  {i+1:2d}. Overall: {eval_result.overall_accuracy:.3f} | "
              f"Regime: {eval_result.regime_accuracy:.3f} | "
              f"Trend: {eval_result.trend_accuracy:.3f} | "
              f"Price: {eval_result.price_target_accuracy:.3f}")

def create_visualization(results_df, output_file='prediction_analysis.png'):
    """Create visualization of prediction results"""
    try:
        fig, axes = plt.subplots(4, 1, figsize=(15, 12))
        fig.suptitle('Historical Prediction Analysis', fontsize=16)
        
        # Plot 1: Price and Regime
        ax1 = axes[0]
        ax1.plot(results_df['timestamp'], results_df['close'], 'b-', alpha=0.7, label='Close Price')
        ax1.set_ylabel('Price')
        ax1.set_title('Price and Market Regime')
        ax1.legend()
        ax1.grid(True, alpha=0.3)
        
        # Color code by regime
        for regime in results_df['regime'].unique():
            regime_data = results_df[results_df['regime'] == regime]
            ax1.scatter(regime_data['timestamp'], regime_data['close'], 
                       label=regime, alpha=0.6, s=20)
        
        # Plot 2: Volatility and Trend Strength
        ax2 = axes[1]
        ax2.plot(results_df['timestamp'], results_df['volatility'], 'r-', label='Volatility Score')
        ax2.plot(results_df['timestamp'], results_df['trend_strength'], 'g-', label='Trend Strength')
        ax2.set_ylabel('Score')
        ax2.set_title('Volatility and Trend Strength')
        ax2.legend()
        ax2.grid(True, alpha=0.3)
        
        # Plot 3: Confidence
        ax3 = axes[2]
        ax3.plot(results_df['timestamp'], results_df['confidence'], 'purple', label='Confidence')
        ax3.set_ylabel('Confidence')
        ax3.set_title('Prediction Confidence')
        ax3.legend()
        ax3.grid(True, alpha=0.3)
        
        # Plot 4: Action Distribution over time
        ax4 = axes[3]
        action_counts = results_df.groupby([pd.Grouper(key='timestamp', freq='1h'), 'action']).size().unstack(fill_value=0)
        action_counts.plot(kind='bar', stacked=True, ax=ax4, alpha=0.7)
        ax4.set_ylabel('Count')
        ax4.set_title('Action Distribution (Hourly)')
        ax4.legend(title='Action')
        ax4.tick_params(axis='x', rotation=45)
        
        plt.tight_layout()
        plt.savefig(output_file, dpi=300, bbox_inches='tight')
        print(f"\nVisualization saved to: {output_file}")
        
    except Exception as e:
        print(f"Error creating visualization: {e}")

def main():
    print("Multi-Timeframe Historical Prediction Analysis")
    print("=" * 60)
    
    # Configuration
    symbol = 'BTC'
    days = 30
    
    # Load multi-timeframe data
    print(f"Loading {days} days of multi-timeframe data for {symbol}...")
    multi_tf_data = load_multi_timeframe_data(symbol, days)
    
    if not multi_tf_data:
        print("❌ No data loaded. Please run fetch_historical_data.py first.")
        return
    
    print(f"\n✅ Loaded data for {len(multi_tf_data)} timeframes")
    
    # Create a multi-timeframe test client
    class MultiTimeframeTestClient:
        def __init__(self, multi_tf_data):
            self.multi_tf_data = multi_tf_data
            
        def get_candles(self, timeframe_minutes, days=None):
            # Convert timeframe minutes to timeframe name
            tf_map = {3: '3min', 15: '15min', 60: '1hour'}
            tf_name = tf_map.get(timeframe_minutes, '3min')
            
            if tf_name not in self.multi_tf_data:
                return []
                
            df = self.multi_tf_data[tf_name]
            candles = []
            for ts, row in df.iterrows():
                candle = type('Candle', (), {
                    'timestamp': int(ts.timestamp() * 1000),
                    'open': row['open'],
                    'high': row['high'],
                    'low': row['low'],
                    'close': row['close'],
                    'volume': row['volume'],
                    'volume_coin': row.get('volume_coin', 0),
                    'volume_usd': row.get('volume_usd', 0)
                })()
                candles.append(candle)
            return candles
    
    # Create prediction module with a dummy client (we won't use it for data fetching)
    class DummyClientForPrediction:
        def get_candles(self, *args, **kwargs):
            return []  # We won't use this method
    
    client = DummyClientForPrediction()
    predictor = PredictionModule(client, lookback_periods=100, tests=True)
    
    # Calculate volatility thresholds from 3min data
    primary_df = multi_tf_data.get('3min', pd.DataFrame())
    if not primary_df.empty:
        print("\nCalculating volatility thresholds from real data...")
        volatility_thresholds = predictor.calculate_volatility_thresholds(primary_df)
        predictor.volatility_thresholds = volatility_thresholds
        print("✅ Volatility thresholds calculated")
    
    # Analyze each timeframe
    print("\n" + "=" * 60)
    print("MULTI-TIMEFRAME ANALYSIS:")
    print("=" * 60)
    
    all_predictions = []
    all_evaluations = []
    
    # Run multi-timeframe analysis using the loaded data
    print(f"\nRunning multi-timeframe analysis...")
    
    # Create a custom prediction method that works with our loaded data
    def run_multi_timeframe_analysis(multi_tf_data, predictor, evaluation_period=20):
        """Run predictions using multi-timeframe data without fetching from client"""
        predictions = []
        evaluations = []
        
        # Get the primary timeframe (3min) for analysis
        primary_df = multi_tf_data.get('3min', pd.DataFrame())
        if primary_df.empty:
            return predictions, evaluations
        
        # Add technical indicators to primary data
        predictor._add_technical_indicators(primary_df)
        
        # Start from a reasonable point (after enough data for indicators)
        start_idx = 50
        
        print(f"Running analysis from index {start_idx} to {len(primary_df) - evaluation_period}")
        
        for i in range(start_idx, len(primary_df) - evaluation_period):
            if i % 1000 == 0:  # Progress indicator
                print(f"Processing prediction {i-start_idx+1}/{len(primary_df) - evaluation_period - start_idx}")
            
            try:
                # Get data up to current point
                current_data = primary_df.iloc[:i+1].copy()
                
                # Calculate indicators for current data
                volatility_score = predictor.calculate_volatility_score(current_data)
                
                # For multi-timeframe trend, we need to get data from other timeframes
                # at the corresponding time points
                multi_tf_current_data = {}
                for tf_name, tf_df in multi_tf_data.items():
                    if tf_name == '3min':
                        multi_tf_current_data[tf_name] = current_data
                    else:
                        # Find corresponding data in other timeframes
                        current_timestamp = current_data.index[-1]
                        # Get data up to this timestamp in other timeframes
                        tf_current = tf_df[tf_df.index <= current_timestamp].copy()
                        if not tf_current.empty:
                            predictor._add_technical_indicators(tf_current)
                            multi_tf_current_data[tf_name] = tf_current
                
                # Calculate multi-timeframe trend strength
                trend_strength = predictor.calculate_multi_timeframe_trend_strength(multi_tf_current_data)
                
                # Determine regime and other metrics
                regime = predictor.determine_market_regime(current_data, volatility_score, trend_strength)
                confidence = predictor.calculate_confidence(current_data, regime)
                recommended_action = predictor.get_recommended_action(regime, volatility_score, trend_strength)
                price_targets = predictor.calculate_price_targets(current_data)
                
                # Create prediction result
                from prediction_module import PredictionResult
                prediction = PredictionResult(
                    regime=regime,
                    volatility_score=volatility_score,
                    trend_strength=trend_strength,
                    confidence=confidence,
                    recommended_action=recommended_action,
                    price_targets=price_targets,
                    timestamp=current_data.index[-1]
                )
                
                predictions.append(prediction)
                
                # Get future data for evaluation
                future_data = primary_df.iloc[i+1:i+1+evaluation_period].copy()
                
                if len(future_data) >= evaluation_period:
                    # Evaluate prediction
                    evaluation = predictor.evaluate_prediction(prediction, future_data)
                    if evaluation:
                        evaluations.append(evaluation)
                        
            except Exception as e:
                print(f"Error processing prediction at index {i}: {e}")
                continue
        
        return predictions, evaluations
    
    # Run the multi-timeframe analysis
    results, evaluations = run_multi_timeframe_analysis(multi_tf_data, predictor)
    
    if results:
        all_predictions.extend(results)
        all_evaluations.extend(evaluations)
        print(f"✅ Generated {len(results)} multi-timeframe predictions")
        print(f"✅ Generated {len(evaluations)} evaluations")
    else:
        print(f"❌ No predictions generated")
    
    # Analyze results
    if all_predictions and all_evaluations:
        print("\n" + "=" * 60)
        print("MULTI-TIMEFRAME PREDICTION RESULTS:")
        print("=" * 60)
        
        # Regime distribution
        regime_counts = {}
        for pred in all_predictions:
            regime = pred.regime.value
            regime_counts[regime] = regime_counts.get(regime, 0) + 1
        
        print("\nRegime Distribution:")
        total_predictions = len(all_predictions)
        for regime, count in sorted(regime_counts.items()):
            percentage = (count / total_predictions) * 100
            print(f"  {regime:15}: {count:4} ({percentage:5.1f}%)")
        
        # Action distribution
        action_counts = {}
        for pred in all_predictions:
            action = pred.recommended_action
            action_counts[action] = action_counts.get(action, 0) + 1
        
        print("\nAction Distribution:")
        for action, count in sorted(action_counts.items()):
            percentage = (count / total_predictions) * 100
            print(f"  {action:15}: {count:4} ({percentage:5.1f}%)")
        
        # Confidence analysis
        confidences = [pred.confidence for pred in all_predictions]
        avg_confidence = np.mean(confidences)
        print(f"\nConfidence Analysis:")
        print(f"  Average Confidence: {avg_confidence:.3f}")
        print(f"  Min Confidence: {min(confidences):.3f}")
        print(f"  Max Confidence: {max(confidences):.3f}")
        
        # Evaluation results
        print("\n" + "=" * 60)
        print("MULTI-TIMEFRAME EVALUATION RESULTS:")
        print("=" * 60)
        
        overall_accuracies = [eval.overall_accuracy for eval in all_evaluations]
        regime_accuracies = [eval.regime_accuracy for eval in all_evaluations]
        trend_accuracies = [eval.trend_accuracy for eval in all_evaluations]
        
        print(f"\nAccuracy Analysis:")
        print(f"  Overall Accuracy: {np.mean(overall_accuracies):.3f} ± {np.std(overall_accuracies):.3f}")
        print(f"  Regime Accuracy:  {np.mean(regime_accuracies):.3f} ± {np.std(regime_accuracies):.3f}")
        print(f"  Trend Accuracy:   {np.mean(trend_accuracies):.3f} ± {np.std(trend_accuracies):.3f}")
        
        # Success rate by regime
        print(f"\nSuccess Rate by Regime:")
        regime_success = {}
        for eval in all_evaluations:
            regime = eval.prediction.regime.value
            if regime not in regime_success:
                regime_success[regime] = []
            regime_success[regime].append(eval.overall_accuracy)
        
        for regime, accuracies in regime_success.items():
            avg_acc = np.mean(accuracies)
            print(f"  {regime:15}: {avg_acc:.3f} ({len(accuracies)} samples)")
        
        # Save results
        print(f"\nSaving results to CSV...")
        
        # Save predictions
        predictions_df = pd.DataFrame([
            {
                'timestamp': pred.timestamp,
                'regime': pred.regime.value,
                'volatility_score': pred.volatility_score,
                'trend_strength': pred.trend_strength,
                'confidence': pred.confidence,
                'recommended_action': pred.recommended_action
            } for pred in all_predictions
        ])
        predictions_df.to_csv(f'multi_tf_predictions_{symbol}_{days}d.csv', index=False)
        
        # Save evaluations
        evaluations_df = pd.DataFrame([
            {
                'timestamp': eval.prediction.timestamp,
                'predicted_regime': eval.prediction.regime.value,
                'overall_accuracy': eval.overall_accuracy,
                'regime_accuracy': eval.regime_accuracy,
                'trend_accuracy': eval.trend_accuracy,
                'price_target_accuracy': eval.price_target_accuracy,
                'actual_price_change': eval.actual_price_change,
                'actual_volatility': eval.actual_volatility
            } for eval in all_evaluations
        ])
        evaluations_df.to_csv(f'multi_tf_evaluations_{symbol}_{days}d.csv', index=False)
        
        print(f"✅ Results saved to:")
        print(f"  - multi_tf_predictions_{symbol}_{days}d.csv")
        print(f"  - multi_tf_evaluations_{symbol}_{days}d.csv")
        
        # Market making readiness assessment
        print("\n" + "=" * 60)
        print("MARKET MAKING READINESS ASSESSMENT:")
        print("=" * 60)
        
        avg_overall_accuracy = np.mean(overall_accuracies)
        avg_regime_accuracy = np.mean(regime_accuracies)
        avg_trend_accuracy = np.mean(trend_accuracies)
        
        print(f"\nMulti-Timeframe Performance Metrics:")
        print(f"  Overall Accuracy: {avg_overall_accuracy:.1%}")
        print(f"  Regime Accuracy:  {avg_regime_accuracy:.1%}")
        print(f"  Trend Accuracy:   {avg_trend_accuracy:.1%}")
        
        # Assessment criteria
        print(f"\nAssessment Criteria:")
        print(f"  ✅ Excellent: > 70% accuracy")
        print(f"  🟢 Good: 60-70% accuracy") 
        print(f"  🟡 Fair: 50-60% accuracy")
        print(f"  🔴 Poor: < 50% accuracy")
        
        # Overall assessment
        if avg_overall_accuracy > 0.70:
            assessment = "EXCELLENT - Ready for live trading"
            emoji = "✅"
        elif avg_overall_accuracy > 0.60:
            assessment = "GOOD - Ready with monitoring"
            emoji = "🟢"
        elif avg_overall_accuracy > 0.50:
            assessment = "FAIR - Needs improvement"
            emoji = "🟡"
        else:
            assessment = "POOR - Not ready for live trading"
            emoji = "🔴"
        
        print(f"\n{emoji} OVERALL ASSESSMENT: {assessment}")
        
        if avg_overall_accuracy < 0.70:
            print(f"\nRecommendations for improvement:")
            print(f"  - Fine-tune volatility thresholds")
            print(f"  - Adjust timeframe weights")
            print(f"  - Add more technical indicators")
            print(f"  - Increase training data period")
            print(f"  - Consider different market conditions")
        
        print(f"\nMulti-timeframe benefits:")
        print(f"  - 3min: Immediate signals for market making")
        print(f"  - 15min: Trend confirmation")
        print(f"  - 1hour: Major trend validation")
        print(f"  - Combined: Better accuracy and reduced false signals")
    
    else:
        print("❌ No predictions or evaluations generated")
    
    print(f"\n✅ Multi-timeframe analysis completed!")
    print(f"Next steps:")
    print(f"  1. Review the CSV files for detailed analysis")
    print(f"  2. Fine-tune parameters if needed")
    print(f"  3. Test with live websocket data")
    print(f"  4. Integrate with your market making bot")

if __name__ == '__main__':
    main()
