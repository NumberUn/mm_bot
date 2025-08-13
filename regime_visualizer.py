#!/usr/bin/env python3
"""
Regime Visualizer
Visualizes price candles and market regimes side by side
"""

import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.patches import Rectangle
from core.enums import MarketRegime, Candle
from prediction_module import PredictionModule
from clients.okx import OKXClient
import seaborn as sns
import configparser
from market_extremes_calculator import MarketExtremesCalculator

import sys

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")


class RegimeVisualizer:
    """Visualizes price data and market regimes"""
    
    def __init__(self):
        # Color scheme for different regimes
        self.client = OKXClient(config['OKX'], config['SETTINGS']['COIN'])
        self.extremes_calc = MarketExtremesCalculator(self.client)
        self.prediction_module = None
        
        # Cache for predictions to avoid recalculation
        self._predictions_cache = None
        self._cached_df_hash = None
        
        self.regime_colors = {
            MarketRegime.FLAT: '#808080',        # Gray
            MarketRegime.TRENDING_UP: '#00FF00',  # Green
            MarketRegime.TRENDING_DOWN: '#FF0000', # Red
            MarketRegime.VOLATILE: '#FFA500',     # Orange
            MarketRegime.BREAKOUT: '#800080'      # Purple
        }
        
        self.regime_names = {
            MarketRegime.FLAT: 'FLAT',
            MarketRegime.TRENDING_UP: 'TRENDING_UP',
            MarketRegime.TRENDING_DOWN: 'TRENDING_DOWN',
            MarketRegime.VOLATILE: 'VOLATILE',
            MarketRegime.BREAKOUT: 'BREAKOUT'
        }
    
    def visualize_regimes(self, historical_data: pd.DataFrame, 
                         start_index: int = None, end_index: int = None,
                         save_path: str = None):
        """Create a comprehensive visualization of price, regimes, and volume"""
        
        # Determine the data range to visualize
        if start_index is None:
            start_index = 0
        if end_index is None:
            end_index = len(historical_data)
        
        # Use cached predictions if available, otherwise get subset predictions
        if self._predictions_cache is not None and len(self._predictions_cache) >= end_index:
            print("Using cached predictions for visualization!")
            predictions_subset = self._predictions_cache[start_index:end_index]
        else:
            # Get the subset of data to visualize
            data_subset = historical_data.iloc[start_index:end_index].copy()
            # Get predictions for this subset
            predictions_subset = self._get_predictions(data_subset)
        
        self.visualize_regimes_with_predictions(historical_data, predictions_subset, start_index, end_index, save_path)
    
    def visualize_regimes_with_predictions(self, historical_data: pd.DataFrame, 
                                         predictions: list,
                                         start_index: int = None, end_index: int = None,
                                         save_path: str = None):
        """Create a comprehensive visualization using existing predictions"""
        
        # Determine the data range to visualize
        if start_index is None:
            start_index = 0
        if end_index is None:
            end_index = len(historical_data)
        
        # Get the subset of data to visualize
        data_subset = historical_data.iloc[start_index:end_index].copy()
        
        # Create the figure with three subplots
        fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(15, 12), sharex=True)
        
        # Plot candles
        self._plot_candles(ax1, data_subset)
        
        # Plot regimes
        self._plot_regimes(ax2, data_subset, predictions)
        
        # Plot volume
        self._plot_volume(ax3, data_subset, predictions)
        
        # Set x-axis labels to show actual candle indices
        x_ticks = np.linspace(0, len(data_subset)-1, 10, dtype=int)
        x_labels = [start_index + i for i in x_ticks]
        
        ax3.set_xticks(x_ticks)
        ax3.set_xticklabels(x_labels)
        ax3.set_xlabel(f'Candle Index (showing candles {start_index} to {start_index + len(data_subset)-1})')
        
        # Adjust layout
        plt.tight_layout()
        
        # Save the plot
        if save_path:
            plt.savefig(save_path, dpi=300, bbox_inches='tight')
            print(f"Visualization saved to {save_path}")
        
        # Don't show plot in automated mode to prevent hanging
        plt.show()
    
    def _get_predictions(self, df: pd.DataFrame) -> list:
        """Get predictions for each candle in the dataset with caching"""
        
        # Create a simple hash of the dataframe to check if it's the same data
        df_hash = hash(f"{len(df)}_{df.index[0]}_{df.index[-1]}_{df['close'].iloc[0]}_{df['close'].iloc[-1]}")
        
        # Check if we have cached predictions for this exact dataset
        if self._predictions_cache is not None and self._cached_df_hash == df_hash:
            print("Using cached predictions!")
            return self._predictions_cache
        
        print(f"Calculating new predictions for {len(df)} candles...")
        
        # Convert to candles
        candles = self._df_to_candles(df)
        
        # Create prediction module (only once)
        if self.prediction_module is None:
            self.prediction_module = PredictionModule(candles, tests=False, extremes_calculator=self.extremes_calc)
        
        # Get predictions for each candle
        predictions = []
        min_lookback = self.prediction_module.lookback_size + 20
        
        # Add progress tracking for large datasets
        total_predictions = len(df) - min_lookback
        print(f"Generating {total_predictions} predictions (skipping first {min_lookback} candles)...")
        
        for i in range(len(df)):
            if i < min_lookback:
                # Not enough data for prediction
                predictions.append(None)
            else:
                prediction = self.prediction_module._predict_single_candle(i)
                predictions.append(prediction)
                
                # Progress tracking for large datasets
                if total_predictions > 1000 and (i - min_lookback) % 1000 == 0:
                    progress = ((i - min_lookback) / total_predictions) * 100
                    print(f"Progress: {progress:.1f}% ({i - min_lookback}/{total_predictions})")

        # Cache the results
        self._predictions_cache = predictions
        self._cached_df_hash = df_hash
        print(f"Predictions cached! Generated {len([p for p in predictions if p is not None])} valid predictions")
        
        return predictions
    
    def _plot_candles(self, ax, df: pd.DataFrame):
        """Plot candlestick chart"""
        
        # Plot candlesticks
        for i, (timestamp, row) in enumerate(df.iterrows()):
            open_price = row['open']
            high_price = row['high']
            low_price = row['low']
            close_price = row['close']
            
            # Determine color based on price movement
            if close_price >= open_price:
                color = 'green'
                alpha = 0.8
            else:
                color = 'red'
                alpha = 0.8
            
            # Plot the candle body
            body_height = abs(close_price - open_price)
            body_bottom = min(open_price, close_price)
            
            rect = Rectangle((i, body_bottom), 0.8, body_height, 
                           facecolor=color, alpha=alpha, edgecolor='black', linewidth=0.5)
            ax.add_patch(rect)
            
            # Plot the wick
            ax.plot([i + 0.4, i + 0.4], [low_price, high_price], 
                   color='black', linewidth=1)
        
        # Add moving averages
        if len(df) > 20:
            sma_short = df['close'].rolling(window=20).mean()
            sma_long = df['close'].rolling(window=50).mean()
            
            ax.plot(range(len(df)), sma_short, color='blue', linewidth=1, alpha=0.7, label='SMA 20')
            ax.plot(range(len(df)), sma_long, color='orange', linewidth=1, alpha=0.7, label='SMA 50')
            ax.legend()
        
        ax.set_title('Price Candles with Moving Averages', fontsize=14, fontweight='bold')
        ax.set_ylabel('Price (USD)', fontsize=12)
        ax.grid(True, alpha=0.3)
    
    def _plot_regimes(self, ax, df: pd.DataFrame, predictions: list):
        """Plot market regimes over time"""
        
        # Create regime timeline
        regime_data = []
        confidence_data = []
        
        for i, prediction in enumerate(predictions):
            if prediction is None:
                regime_data.append(MarketRegime.FLAT)  # Default for no prediction
                confidence_data.append(0.0)
            else:
                regime_data.append(prediction.regime)
                confidence_data.append(prediction.confidence)
        
        # Create colored bars for each regime
        current_regime = None
        start_idx = 0
        
        for i, regime in enumerate(regime_data):
            if regime != current_regime:
                # End previous regime
                if current_regime is not None:
                    self._plot_regime_bar(ax, start_idx, i, current_regime, confidence_data[start_idx:i])
                
                # Start new regime
                current_regime = regime
                start_idx = i
        
        # End the last regime
        if current_regime is not None:
            self._plot_regime_bar(ax, start_idx, len(regime_data), current_regime, confidence_data[start_idx:])
        
        # Add regime labels
        self._add_regime_labels(ax)
        
        ax.set_title('Market Regimes Identified by Prediction Module', fontsize=14, fontweight='bold')
        ax.set_ylabel('Regime', fontsize=12)
        ax.set_xlabel('Time', fontsize=12)
        ax.grid(True, alpha=0.3)
        
        # Set y-axis to show regime names
        ax.set_yticks(range(len(MarketRegime)))
        ax.set_yticklabels([self.regime_names[regime] for regime in MarketRegime])
    
    def _plot_regime_bar(self, ax, start_idx: int, end_idx: int, regime: MarketRegime, confidences: list):
        """Plot a colored bar for a regime period"""
        
        color = self.regime_colors[regime]
        regime_idx = list(MarketRegime).index(regime)
        
        # Calculate average confidence for this period
        avg_confidence = np.mean(confidences) if confidences else 0.5
        
        # Plot the regime bar with transparency based on confidence
        alpha = 0.3 + (avg_confidence * 0.7)  # 0.3 to 1.0 based on confidence
        
        rect = Rectangle((start_idx, regime_idx - 0.4), end_idx - start_idx, 0.8,
                        facecolor=color, alpha=alpha, edgecolor='black', linewidth=0.5)
        ax.add_patch(rect)
        
        # Add confidence text
        if end_idx - start_idx > 10:  # Only add text for longer periods
            mid_idx = (start_idx + end_idx) / 2
            ax.text(mid_idx, regime_idx, f'{avg_confidence:.2f}', 
                   ha='center', va='center', fontsize=8, fontweight='bold')
    
    def _plot_volume(self, ax, df: pd.DataFrame, predictions: list):
        """Plot volume histogram with regime coloring"""
        
        # Get volume data
        volume_col = 'volume_usd' if 'volume_usd' in df.columns else 'volume'
        volumes = df[volume_col].values
        
        # Create volume bars with regime coloring
        for i, (volume, prediction) in enumerate(zip(volumes, predictions)):
            if prediction is None:
                color = 'gray'
                alpha = 0.3
            else:
                color = self.regime_colors[prediction.regime]
                # Adjust alpha based on confidence
                alpha = 0.3 + (prediction.confidence * 0.7)
            
            # Plot volume bar
            ax.bar(i, volume, color=color, alpha=alpha, width=0.8, edgecolor='black', linewidth=0.2)
        
        # Add volume moving average
        if len(volumes) > 20:
            volume_sma = pd.Series(volumes).rolling(window=20).mean()
            ax.plot(range(len(volumes)), volume_sma, color='blue', linewidth=2, alpha=0.8, label='Volume SMA 20')
            ax.legend()
        
        # Add regime legend
        legend_elements = []
        for regime, color in self.regime_colors.items():
            legend_elements.append(Rectangle((0, 0), 1, 1, facecolor=color, alpha=0.7, 
                                           label=self.regime_names[regime]))
        
        ax.legend(handles=legend_elements, loc='upper right', bbox_to_anchor=(1, 1))
        
        ax.set_title('Volume with Market Regime Coloring', fontsize=14, fontweight='bold')
        ax.set_ylabel('Volume (USD)', fontsize=12)
        ax.set_xlabel('Time', fontsize=12)
        ax.grid(True, alpha=0.3)
        
        # Format volume axis
        if volume_col == 'volume_usd':
            # Format large numbers
            ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda x, p: f'{x/1e6:.1f}M'))
    
    def _add_regime_labels(self, ax):
        """Add legend for regime colors"""
        
        legend_elements = []
        for regime, color in self.regime_colors.items():
            legend_elements.append(Rectangle((0, 0), 1, 1, facecolor=color, alpha=0.7, 
                                           label=self.regime_names[regime]))
        
        ax.legend(handles=legend_elements, loc='upper right', bbox_to_anchor=(1, 1))
    
    def _df_to_candles(self, df: pd.DataFrame) -> list:
        """Convert DataFrame to list of Candle objects"""
        
        candles = []
        for _, row in df.iterrows():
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
    
    def create_regime_summary(self, historical_data: pd.DataFrame) -> dict:
        """Create a summary of regime distribution"""
        
        print("Creating regime summary...")
        
        # Get predictions
        predictions = self._get_predictions(historical_data)
        
        return self.create_regime_summary_from_predictions(predictions)
    
    def create_regime_summary_from_predictions(self, predictions: list) -> dict:
        """Create a summary of regime distribution from existing predictions"""
        
        # Count regimes
        regime_counts = {regime: 0 for regime in MarketRegime}
        regime_confidences = {regime: [] for regime in MarketRegime}
        
        for prediction in predictions:
            if prediction is not None:
                regime_counts[prediction.regime] += 1
                regime_confidences[prediction.regime].append(prediction.confidence)
        
        # Calculate statistics
        total_predictions = sum(regime_counts.values())
        regime_stats = {}
        
        for regime in MarketRegime:
            count = regime_counts[regime]
            percentage = (count / total_predictions * 100) if total_predictions > 0 else 0
            avg_confidence = np.mean(regime_confidences[regime]) if regime_confidences[regime] else 0
            
            regime_stats[regime.value] = {
                'count': count,
                'percentage': percentage,
                'avg_confidence': avg_confidence
            }
        
        return regime_stats
    
    def print_regime_summary(self, regime_stats: dict):
        """Print regime distribution summary"""
        
        print("\n" + "="*60)
        print("MARKET REGIME DISTRIBUTION")
        print("="*60)
        
        for regime_name, stats in regime_stats.items():
            print(f"{regime_name:15} | {stats['count']:5d} periods | {stats['percentage']:5.1f}% | Avg Confidence: {stats['avg_confidence']:.3f}")
        
        print("="*60)
    
    def analyze_and_recommend_optimizations(self, regime_stats: dict, predictions: list, df: pd.DataFrame = None):
        """Analyze regime distribution and provide optimization recommendations"""
        
        print("\n" + "="*80)
        print("OPTIMIZATION ANALYSIS & RECOMMENDATIONS")
        print("="*80)
        
        # 1. Regime Distribution Analysis
        print("\n1. REGIME DISTRIBUTION ANALYSIS:")
        print("-" * 40)
        
        total_predictions = sum(stats['count'] for stats in regime_stats.values())
        ideal_distribution = {
            'flat': 20.0,      # 20% for sideways markets
            'trending_up': 25.0,   # 25% for uptrends
            'trending_down': 25.0, # 25% for downtrends
            'volatile': 20.0,      # 20% for volatile periods
            'breakout': 10.0       # 10% for breakouts (should be rare)
        }
        
        for regime_name, stats in regime_stats.items():
            current_pct = stats['percentage']
            ideal_pct = ideal_distribution.get(regime_name, 20.0)
            difference = current_pct - ideal_pct
            
            status = "✓ GOOD" if abs(difference) < 5 else "⚠ NEEDS ADJUSTMENT" if abs(difference) < 10 else "✗ MAJOR ISSUE"
            
            print(f"{regime_name:15} | Current: {current_pct:5.1f}% | Ideal: {ideal_pct:5.1f}% | Diff: {difference:+6.1f}% | {status}")
        
        # 2. Confidence Analysis
        print("\n2. CONFIDENCE ANALYSIS:")
        print("-" * 40)
        
        for regime_name, stats in regime_stats.items():
            confidence = stats['avg_confidence']
            if confidence < 0.5:
                status = "✗ LOW CONFIDENCE - NEEDS IMPROVEMENT"
            elif confidence < 0.6:
                status = "⚠ MODERATE CONFIDENCE - COULD BE BETTER"
            elif confidence < 0.7:
                status = "✓ GOOD CONFIDENCE"
            else:
                status = "✓ EXCELLENT CONFIDENCE"
            
            print(f"{regime_name:15} | Avg Confidence: {confidence:.3f} | {status}")
        
        # 3. Regime Persistence Analysis
        print("\n3. REGIME PERSISTENCE ANALYSIS:")
        print("-" * 40)
        
        regime_changes = self._analyze_regime_persistence(predictions)
        for regime_name, avg_duration in regime_changes.items():
            if avg_duration < 5:
                status = "✗ TOO FREQUENT CHANGES - NEEDS PERSISTENCE LOGIC"
            elif avg_duration < 10:
                status = "⚠ MODERATE PERSISTENCE - COULD BE BETTER"
            else:
                status = "✓ GOOD PERSISTENCE"
            
            print(f"{regime_name:15} | Avg Duration: {avg_duration:.1f} periods | {status}")
        
        # 4. Specific Optimization Recommendations
        print("\n4. SPECIFIC OPTIMIZATION RECOMMENDATIONS:")
        print("-" * 40)
        
        recommendations = []
        
        # Check for over-detection issues
        if regime_stats.get('breakout', {}).get('percentage', 0) > 15:
            recommendations.append("🔴 REDUCE BREAKOUT DETECTION: Currently {:.1f}% (should be ~10%). Increase volatility/trend thresholds.")
        
        if regime_stats.get('volatile', {}).get('percentage', 0) > 25:
            recommendations.append("🟠 REDUCE VOLATILE DETECTION: Currently {:.1f}% (should be ~20%). Adjust volatility thresholds.")
        
        # Check for under-detection issues
        if regime_stats.get('trending_up', {}).get('percentage', 0) < 20:
            recommendations.append("🟢 INCREASE TRENDING_UP DETECTION: Currently {:.1f}% (should be ~25%). Lower trend strength thresholds.")
        
        if regime_stats.get('trending_down', {}).get('percentage', 0) < 20:
            recommendations.append("🔴 INCREASE TRENDING_DOWN DETECTION: Currently {:.1f}% (should be ~25%). Lower trend strength thresholds.")
        
        # Check confidence issues
        low_confidence_regimes = [name for name, stats in regime_stats.items() if stats['avg_confidence'] < 0.6]
        if low_confidence_regimes:
            recommendations.append(f"⚠ IMPROVE CONFIDENCE: Low confidence in {', '.join(low_confidence_regimes)}. Review indicator weights.")
        
        # Check persistence issues
        short_persistence_regimes = [name for name, duration in regime_changes.items() if duration < 5]
        if short_persistence_regimes:
            recommendations.append(f"⏱ ADD PERSISTENCE LOGIC: Frequent changes in {', '.join(short_persistence_regimes)}. Implement regime stability.")
        
        # Print recommendations
        if recommendations:
            for i, rec in enumerate(recommendations, 1):
                print(f"{i:2d}. {rec}")
        else:
            print("✓ No major optimization issues detected!")
        
        # 5. Implementation Priority
        print("\n5. IMPLEMENTATION PRIORITY:")
        print("-" * 40)
        
        priority_issues = []
        
        # High priority issues
        if regime_stats.get('breakout', {}).get('percentage', 0) > 20:
            priority_issues.append("🔥 HIGH: Fix BREAKOUT over-detection (affects trading signals)")
        
        if any(stats['avg_confidence'] < 0.5 for stats in regime_stats.values()):
            priority_issues.append("🔥 HIGH: Improve low confidence regimes (affects reliability)")
        
        # Medium priority issues
        if any(duration < 5 for duration in regime_changes.values()):
            priority_issues.append("🟡 MEDIUM: Add regime persistence logic (improves stability)")
        
        if abs(regime_stats.get('trending_up', {}).get('percentage', 0) - 25) > 10:
            priority_issues.append("🟡 MEDIUM: Balance trend detection (improves accuracy)")
        
        # Low priority issues
        priority_issues.append("🟢 LOW: Fine-tune indicator weights (marginal improvements)")
        priority_issues.append("🟢 LOW: Add adaptive thresholds (future enhancement)")
        
        for i, issue in enumerate(priority_issues, 1):
            print(f"{i:2d}. {issue}")
        
        # 6. Code Implementation Hints
        print("\n6. CODE IMPLEMENTATION HINTS:")
        print("-" * 40)
        
        print("📝 For BREAKOUT reduction:")
        print("   - Increase volatility_score threshold in _calculate_regime_scores()")
        print("   - Add trend_strength minimum requirement")
        print("   - Implement volume confirmation")
        
        print("\n📝 For confidence improvement:")
        print("   - Review indicator_weights in PredictionModule")
        print("   - Add more technical indicators")
        print("   - Implement signal confirmation logic")
        
        print("\n📝 For persistence logic:")
        print("   - Add last_regime tracking in PredictionModule")
        print("   - Implement confidence-based regime switching")
        print("   - Add minimum duration requirements")
        
        # 7. Volume Analysis (if volume data is available)
        if df is not None and 'volume_usd' in df.columns:
            print("\n7. VOLUME ANALYSIS:")
            print("-" * 40)
            
            volume_analysis = self._analyze_volume_with_data(predictions, df)
            for regime_name, volume_stats in volume_analysis.items():
                avg_volume = volume_stats['avg_volume']
                volume_trend = volume_stats['volume_trend']
                
                print(f"{regime_name:15} | Avg Volume: {avg_volume:.1f}M | Volume Trend: {volume_trend:+.1f}%")
                
                # Volume-based recommendations
                if regime_name == 'breakout' and volume_trend < 10:
                    print("   ⚠ BREAKOUT with low volume trend - consider volume confirmation")
                elif regime_name == 'trending_up' and volume_trend < 5:
                    print("   ⚠ TRENDING_UP with weak volume - trend may not be sustainable")
                elif regime_name == 'trending_down' and volume_trend < 5:
                    print("   ⚠ TRENDING_DOWN with weak volume - trend may not be sustainable")
        
        print("\n" + "="*80)
    
    def _analyze_regime_persistence(self, predictions: list) -> dict:
        """Analyze how long each regime persists"""
        
        regime_durations = {regime.value: [] for regime in MarketRegime}
        current_regime = None
        current_duration = 0
        
        for prediction in predictions:
            if prediction is None:
                continue
                
            if prediction.regime == current_regime:
                current_duration += 1
            else:
                if current_regime is not None:
                    regime_durations[current_regime.value].append(current_duration)
                current_regime = prediction.regime
                current_duration = 1
        
        # Add the last regime
        if current_regime is not None:
            regime_durations[current_regime.value].append(current_duration)
        
        # Calculate average durations
        avg_durations = {}
        for regime_name, durations in regime_durations.items():
            avg_durations[regime_name] = np.mean(durations) if durations else 0
        
        return avg_durations

    def _analyze_volume_patterns(self, predictions: list) -> dict:
        """Analyze volume patterns across different market regimes"""
        
        # This method needs to be called with both predictions and volume data
        # For now, we'll return placeholder data since we don't have volume data in predictions
        # In a real implementation, you'd need to pass volume data to this method
        
        volume_stats = {}
        for regime in MarketRegime:
            volume_stats[self.regime_names[regime]] = {
                'avg_volume': 0.0,
                'volume_trend': 0.0
            }
        
        return volume_stats
    
    def _analyze_volume_with_data(self, predictions: list, df: pd.DataFrame) -> dict:
        """Analyze volume patterns with actual volume data"""
        
        volume_col = 'volume_usd' if 'volume_usd' in df.columns else 'volume'
        volumes = df[volume_col].values
        
        volume_data = {
            MarketRegime.FLAT: [],
            MarketRegime.TRENDING_UP: [],
            MarketRegime.TRENDING_DOWN: [],
            MarketRegime.VOLATILE: [],
            MarketRegime.BREAKOUT: []
        }
        
        # Collect volume data for each regime
        for i, prediction in enumerate(predictions):
            if prediction is None or i >= len(volumes):
                continue
                
            volume_value = volumes[i]
            if prediction.regime in volume_data:
                volume_data[prediction.regime].append(volume_value)
        
        # Calculate statistics
        volume_stats = {}
        for regime, regime_volumes in volume_data.items():
            if regime_volumes:
                avg_volume = np.mean(regime_volumes) / 1e6  # Convert to millions
                
                # Calculate volume trend (simplified)
                if len(regime_volumes) > 1:
                    volume_trend = ((regime_volumes[-1] - regime_volumes[0]) / regime_volumes[0]) * 100
                else:
                    volume_trend = 0.0
                
                volume_stats[self.regime_names[regime]] = {
                    'avg_volume': avg_volume,
                    'volume_trend': volume_trend
                }
            else:
                volume_stats[self.regime_names[regime]] = {
                    'avg_volume': 0.0,
                    'volume_trend': 0.0
                }
        
        return volume_stats

def main():
    """Main function to run the visualizer"""
    
    # Load data
    print("Loading historical data...")
    df = pd.read_csv('historical_3min_BTC_30d.csv', index_col=0, parse_dates=True)
    print(f"Loaded {len(df)} candles")
    
    # Create visualizer
    visualizer = RegimeVisualizer()
    
    # Get predictions (will be cached automatically)
    print("Getting predictions for entire dataset...")
    predictions = visualizer._get_predictions(df)
    
    # Create regime summary (will use cache)
    print("Creating regime summary...")
    regime_stats = visualizer.create_regime_summary(df)
    visualizer.print_regime_summary(regime_stats)
    
    # Run optimization analysis
    visualizer.analyze_and_recommend_optimizations(regime_stats, predictions, df)
    
    # Create visualization for a subset of data (last 1000 candles for performance)
    start_idx = max(0, len(df) - 1000)
    print(f"\nCreating visualization for candles {start_idx} to {len(df)}...")
    
    # Visualize (will use cache)
    visualizer.visualize_regimes(df, start_index=start_idx, 
                                save_path='regime_visualization.png')
    
    # Print comprehensive analysis statistics
    print_comprehensive_statistics(visualizer.prediction_module, df, predictions)

def print_trend_analysis(df, predictions):
    """Detailed analysis of trending periods for algorithmic trading"""
    from core.enums import MarketRegime
    
    print(f"\n💹 DETAILED TREND ANALYSIS")
    print("="*80)
    
    # Group predictions by regime with timestamps
    trend_periods = []
    current_period = None
    
    # Build trend periods
    for i, prediction in enumerate(predictions):
        if prediction is None:
            continue
            
        # Calculate the actual index in the dataframe (accounting for skipped first 360 candles)
        actual_df_index = i + 360  # predictions start from candle 360
        
        if actual_df_index >= len(df):
            break
            
        regime = prediction.regime
        timestamp = df.index[actual_df_index]
        price = df['close'].iloc[actual_df_index]
        volume = df['volume_usd'].iloc[actual_df_index]
        
        if regime in [MarketRegime.TRENDING_UP, MarketRegime.TRENDING_DOWN]:
            if current_period is None or current_period['regime'] != regime:
                # Start new period
                if current_period is not None:
                    trend_periods.append(current_period)
                
                current_period = {
                    'regime': regime,
                    'start_idx': actual_df_index,
                    'start_time': timestamp,
                    'start_price': price,
                    'predictions': [prediction],
                    'volumes': [volume],
                    'duration': 1
                }
            else:
                # Continue current period
                current_period['predictions'].append(prediction)
                current_period['volumes'].append(volume)
                current_period['duration'] += 1
                current_period['end_idx'] = actual_df_index
                current_period['end_time'] = timestamp
                current_period['end_price'] = price
        else:
            # End current trend period
            if current_period is not None:
                trend_periods.append(current_period)
                current_period = None
    
    # Add final period if exists
    if current_period is not None:
        trend_periods.append(current_period)
    
    if not trend_periods:
        print("   No trend periods found for analysis")
        return
    
    # Analyze uptrends and downtrends separately
    uptrends = [p for p in trend_periods if p['regime'] == MarketRegime.TRENDING_UP]
    downtrends = [p for p in trend_periods if p['regime'] == MarketRegime.TRENDING_DOWN]
    
    print(f"\n📈 UPTREND ANALYSIS ({len(uptrends)} periods):")
    if uptrends:
        analyze_trend_periods(uptrends, "UPTREND")
    else:
        print("   No uptrend periods found")
    
    print(f"\n📉 DOWNTREND ANALYSIS ({len(downtrends)} periods):")
    if downtrends:
        analyze_trend_periods(downtrends, "DOWNTREND")
    else:
        print("   No downtrend periods found")
    
    print(f"\n🔬 TREND RESEARCH OPPORTUNITIES:")
    print_research_suggestions(uptrends, downtrends, df)
    
    # Generate trend visualization
    create_trend_visualization(uptrends, downtrends, df)

def analyze_trend_periods(periods, trend_type):
    """Analyze a collection of trend periods"""
    if not periods:
        return
        
    # Calculate statistics
    returns = []
    durations = []
    avg_confidences = []
    avg_volumes = []
    volatilities = []
    
    for period in periods:
        # Price change calculation
        if 'end_price' in period:
            price_change = (period['end_price'] - period['start_price']) / period['start_price'] * 100
            returns.append(price_change)
        
        # Duration
        durations.append(period['duration'])
        
        # Average confidence
        confidences = [p.confidence for p in period['predictions']]
        avg_confidences.append(np.mean(confidences))
        
        # Average volume
        avg_volumes.append(np.mean(period['volumes']))
        
        # Volatility during trend (if we have enough data)
        if len(period['predictions']) > 1:
            trend_strengths = [p.trend_strength for p in period['predictions']]
            volatilities.append(np.std(trend_strengths))
    
    # Print statistics
    if returns:
        print(f"   💰 PRICE PERFORMANCE:")
        print(f"      Average Return: {np.mean(returns):+.2f}% per period")
        print(f"      Median Return: {np.median(returns):+.2f}%")
        print(f"      Best Period: {max(returns):+.2f}%")
        print(f"      Worst Period: {min(returns):+.2f}%")
        print(f"      Success Rate: {sum(1 for r in returns if r > 0)/len(returns)*100:.1f}% (positive periods)")
        print(f"      Return Std Dev: {np.std(returns):.2f}%")
    
    print(f"   ⏱️  DURATION ANALYSIS:")
    print(f"      Average Duration: {np.mean(durations):.1f} candles ({np.mean(durations)*3:.1f} minutes)")
    print(f"      Median Duration: {np.median(durations):.1f} candles")
    print(f"      Longest Period: {max(durations)} candles ({max(durations)*3:.1f} minutes)")
    print(f"      Shortest Period: {min(durations)} candles")
    
    print(f"   🎯 CONFIDENCE ANALYSIS:")
    print(f"      Average Confidence: {np.mean(avg_confidences):.3f}")
    print(f"      High Confidence Periods (>70%): {sum(1 for c in avg_confidences if c > 0.7)/len(avg_confidences)*100:.1f}%")
    
    print(f"   📊 VOLUME ANALYSIS:")
    print(f"      Average Volume: ${np.mean(avg_volumes):,.0f}")
    print(f"      Volume Range: {max(avg_volumes)/min(avg_volumes):.1f}x")
    
    if volatilities:
        print(f"   📈 TREND CONSISTENCY:")
        print(f"      Average Trend Volatility: {np.mean(volatilities):.3f}")
        print(f"      Most Consistent Period: {min(volatilities):.3f} volatility")
    
    # Additional insights
    if returns and durations:
        # Correlation between duration and returns
        correlation = np.corrcoef(durations, returns)[0, 1] if len(durations) == len(returns) else 0
        print(f"   🔗 DURATION-RETURN CORRELATION: {correlation:.3f}")
        
        # Return per candle
        return_per_candle = [r/d for r, d in zip(returns, durations)]
        print(f"   ⚡ EFFICIENCY:")
        print(f"      Average Return per Candle: {np.mean(return_per_candle):+.3f}%")
        print(f"      Best Return per Candle: {max(return_per_candle):+.3f}%")

def print_research_suggestions(uptrends, downtrends, df):
    """Suggest research directions based on trend analysis"""
    
    print("   📋 ALGORITHMIC TRADING RESEARCH SUGGESTIONS:")
    print()
    
    if uptrends:
        print("   🔍 UPTREND OPPORTUNITIES:")
        print("      • Entry Strategy: Test entering on trend confirmation with >70% confidence")
        print("      • Position Sizing: Scale position size based on trend strength predictions")
        print("      • Exit Strategy: Monitor for regime change to VOLATILE or FLAT")
        print("      • Risk Management: Set stop-loss at recent support levels")
        print()
    
    if downtrends:
        print("   🔍 DOWNTREND OPPORTUNITIES:")
        print("      • Short Strategy: Enter short positions on high-confidence downtrend signals")
        print("      • Hedging: Use downtrend predictions to hedge long positions")
        print("      • Rebalancing: Reduce exposure during predicted downtrends")
        print()
    
    print("   📊 FURTHER ANALYSIS IDEAS:")
    print("      • Backtest entry/exit timing using confidence thresholds")
    print("      • Analyze volume patterns at trend start/end points")
    print("      • Study regime transition probabilities")
    print("      • Test different position sizing based on trend strength")
    print("      • Analyze performance during different market hours/days")
    print("      • Correlate trend predictions with external market factors")
    print("      • Test regime-based portfolio rebalancing strategies")

def create_trend_visualization(uptrends, downtrends, df):
    """Create additional visualizations for trend analysis"""
    
    if not uptrends and not downtrends:
        return
    
    try:
        # Create trend performance charts
        fig, ((ax1, ax2), (ax3, ax4)) = plt.subplots(2, 2, figsize=(16, 12))
        fig.suptitle('Algorithmic Trading - Trend Analysis Dashboard', fontsize=16, fontweight='bold')
        
        # 1. Uptrend vs Downtrend Returns Distribution
        if uptrends and downtrends:
            up_returns = []
            down_returns = []
            
            for period in uptrends:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    up_returns.append(ret)
            
            for period in downtrends:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    down_returns.append(ret)
            
            if up_returns and down_returns:
                ax1.hist(up_returns, bins=20, alpha=0.7, color='green', label=f'Uptrends (n={len(up_returns)})')
                ax1.hist(down_returns, bins=20, alpha=0.7, color='red', label=f'Downtrends (n={len(down_returns)})')
                ax1.set_xlabel('Return per Period (%)')
                ax1.set_ylabel('Frequency')
                ax1.set_title('Return Distribution by Trend Type')
                ax1.legend()
                ax1.grid(True, alpha=0.3)
        
        # 2. Duration vs Return Scatter Plot
        if uptrends or downtrends:
            all_durations = []
            all_returns = []
            colors = []
            
            for period in uptrends:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    all_durations.append(period['duration'])
                    all_returns.append(ret)
                    colors.append('green')
            
            for period in downtrends:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    all_durations.append(period['duration'])
                    all_returns.append(ret)
                    colors.append('red')
            
            if all_durations and all_returns:
                ax2.scatter(all_durations, all_returns, c=colors, alpha=0.6, s=50)
                ax2.set_xlabel('Duration (candles)')
                ax2.set_ylabel('Return (%)')
                ax2.set_title('Duration vs Return Analysis')
                ax2.grid(True, alpha=0.3)
                
                # Add trend line
                if len(all_durations) > 1:
                    z = np.polyfit(all_durations, all_returns, 1)
                    p = np.poly1d(z)
                    ax2.plot(all_durations, p(all_durations), "r--", alpha=0.8, 
                            label=f'Trend line (slope: {z[0]:.3f})')
                    ax2.legend()
        
        # 3. Confidence vs Return Analysis
        if uptrends or downtrends:
            all_confidences = []
            all_returns = []
            colors = []
            
            for period in uptrends:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    avg_conf = np.mean([p.confidence for p in period['predictions']])
                    all_confidences.append(avg_conf)
                    all_returns.append(ret)
                    colors.append('green')
            
            for period in downtrends:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    avg_conf = np.mean([p.confidence for p in period['predictions']])
                    all_confidences.append(avg_conf)
                    all_returns.append(ret)
                    colors.append('red')
            
            if all_confidences and all_returns:
                ax3.scatter(all_confidences, all_returns, c=colors, alpha=0.6, s=50)
                ax3.set_xlabel('Average Confidence')
                ax3.set_ylabel('Return (%)')
                ax3.set_title('Confidence vs Return Analysis')
                ax3.grid(True, alpha=0.3)
                
                # Add confidence threshold line
                ax3.axvline(x=0.7, color='black', linestyle='--', alpha=0.5, label='70% confidence threshold')
                ax3.legend()
        
        # 4. Trend Efficiency (Return per Candle)
        if uptrends and downtrends:
            up_efficiency = []
            down_efficiency = []
            
            for period in uptrends:
                if 'end_price' in period and period['duration'] > 0:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    efficiency = ret / period['duration']
                    up_efficiency.append(efficiency)
            
            for period in downtrends:
                if 'end_price' in period and period['duration'] > 0:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    efficiency = ret / period['duration']
                    down_efficiency.append(efficiency)
            
            if up_efficiency and down_efficiency:
                box_data = [up_efficiency, down_efficiency]
                box_labels = [f'Uptrends\n(n={len(up_efficiency)})', f'Downtrends\n(n={len(down_efficiency)})']
                box_colors = ['lightgreen', 'lightcoral']
                
                bp = ax4.boxplot(box_data, tick_labels=box_labels, patch_artist=True)
                for patch, color in zip(bp['boxes'], box_colors):
                    patch.set_facecolor(color)
                    patch.set_alpha(0.7)
                
                ax4.set_ylabel('Return per Candle (%)')
                ax4.set_title('Trend Efficiency Comparison')
                ax4.grid(True, alpha=0.3)
                ax4.axhline(y=0, color='black', linestyle='-', alpha=0.3)
        
        plt.tight_layout()
        
        # Save the trend analysis chart
        trend_chart_path = 'trend_analysis_dashboard.png'
        plt.savefig(trend_chart_path, dpi=300, bbox_inches='tight')
        print(f"\n📊 Trend analysis dashboard saved to: {trend_chart_path}")
        plt.close()
        
    except Exception as e:
        print(f"   Error creating trend visualization: {e}")

def print_high_confidence_analysis(df, predictions):
    """Analyze only maximum-confidence (>80%) trending periods for algorithmic trading"""
    from core.enums import MarketRegime
    
    print(f"\n🎯 MAXIMUM-CONFIDENCE TREND ANALYSIS (>80% Confidence)")
    print("="*80)
    print(f"⚠️  TESTING LAST RESORT: If these results are poor, the prediction system may be fundamentally flawed")
    
    # Filter for maximum-confidence predictions only
    high_conf_predictions = [p for p in predictions if p is not None and p.confidence > 0.80]
    
    print(f"📊 MAXIMUM-CONFIDENCE FILTER RESULTS:")
    print(f"   Total Predictions: {len([p for p in predictions if p is not None])}")
    print(f"   Maximum-Confidence Predictions: {len(high_conf_predictions)} ({len(high_conf_predictions)/len([p for p in predictions if p is not None])*100:.1f}%)")
    
    if not high_conf_predictions:
        print("   ❌ NO maximum-confidence predictions found - SYSTEM NEEDS MAJOR OVERHAUL")
        print("   🚨 RECOMMENDATION: Consider fundamental redesign of prediction algorithm")
        return
    
    # Build maximum-confidence trend periods
    trend_periods = []
    current_period = None
    
    for i, prediction in enumerate(predictions):
        if prediction is None or prediction.confidence <= 0.80:
            # End current trend period if confidence drops
            if current_period is not None:
                trend_periods.append(current_period)
                current_period = None
            continue
            
        # Calculate the actual index in the dataframe (accounting for skipped first 360 candles)
        actual_df_index = i + 360  # predictions start from candle 360
        
        if actual_df_index >= len(df):
            break
            
        regime = prediction.regime
        timestamp = df.index[actual_df_index]
        price = df['close'].iloc[actual_df_index]
        volume = df['volume_usd'].iloc[actual_df_index]
        
        if regime in [MarketRegime.TRENDING_UP, MarketRegime.TRENDING_DOWN]:
            if current_period is None or current_period['regime'] != regime:
                # Start new period
                if current_period is not None:
                    trend_periods.append(current_period)
                
                current_period = {
                    'regime': regime,
                    'start_idx': actual_df_index,
                    'start_time': timestamp,
                    'start_price': price,
                    'predictions': [prediction],
                    'volumes': [volume],
                    'duration': 1
                }
            else:
                # Continue current period
                current_period['predictions'].append(prediction)
                current_period['volumes'].append(volume)
                current_period['duration'] += 1
                current_period['end_idx'] = actual_df_index
                current_period['end_time'] = timestamp
                current_period['end_price'] = price
        else:
            # End current trend period if regime changes to non-trending
            if current_period is not None:
                trend_periods.append(current_period)
                current_period = None
    
    # Add final period if exists
    if current_period is not None:
        trend_periods.append(current_period)
    
    if not trend_periods:
        print("   ❌ NO maximum-confidence trend periods found - PREDICTION SYSTEM FAILED")
        print("   🚨 CRITICAL: Even at 80% confidence, no tradeable trends detected")
        print("   💡 SUGGESTIONS:")
        print("      • Completely redesign technical indicators")
        print("      • Use different timeframes or data sources")
        print("      • Consider machine learning approaches")
        print("      • Focus on market making instead of trend following")
        return
    
    # Analyze maximum-confidence uptrends and downtrends
    hc_uptrends = [p for p in trend_periods if p['regime'] == MarketRegime.TRENDING_UP]
    hc_downtrends = [p for p in trend_periods if p['regime'] == MarketRegime.TRENDING_DOWN]
    
    # Add diagnostic information
    total_predictions = len([p for p in predictions if p is not None])
    conf_80_plus = len([p for p in predictions if p is not None and p.confidence > 0.80])
    conf_85_plus = len([p for p in predictions if p is not None and p.confidence > 0.85])
    conf_90_plus = len([p for p in predictions if p is not None and p.confidence > 0.90])
    
    print(f"\n🔍 CONFIDENCE DISTRIBUTION ANALYSIS:")
    print(f"   >80% Confidence: {conf_80_plus} ({conf_80_plus/total_predictions*100:.1f}%)")
    print(f"   >85% Confidence: {conf_85_plus} ({conf_85_plus/total_predictions*100:.1f}%)")
    print(f"   >90% Confidence: {conf_90_plus} ({conf_90_plus/total_predictions*100:.1f}%)")
    
    print(f"\n📈 MAXIMUM-CONFIDENCE UPTREND ANALYSIS ({len(hc_uptrends)} periods):")
    if hc_uptrends:
        analyze_trend_periods(hc_uptrends, "MAXIMUM-CONFIDENCE UPTREND")
        analyze_high_confidence_trading_metrics(hc_uptrends, "UPTREND", df)
    else:
        print("   ❌ NO maximum-confidence uptrend periods found")
    
    print(f"\n📉 MAXIMUM-CONFIDENCE DOWNTREND ANALYSIS ({len(hc_downtrends)} periods):")
    if hc_downtrends:
        analyze_trend_periods(hc_downtrends, "MAXIMUM-CONFIDENCE DOWNTREND")
        analyze_high_confidence_trading_metrics(hc_downtrends, "DOWNTREND", df)
    else:
        print("   ❌ NO maximum-confidence downtrend periods found")
    
    # Generate actionable trading insights
    print_algorithmic_trading_insights(hc_uptrends, hc_downtrends)
    
    # Create high-confidence specific visualization
    create_high_confidence_visualization(hc_uptrends, hc_downtrends, df)

def analyze_high_confidence_trading_metrics(periods, trend_type, df):
    """Analyze specific metrics relevant for algorithmic trading"""
    if not periods:
        return
    
    print(f"\n   🤖 ALGORITHMIC TRADING METRICS:")
    
    # Calculate entry/exit quality
    entry_confidences = []
    exit_confidences = []
    max_drawdowns = []
    
    for period in periods:
        if len(period['predictions']) >= 2:
            # Entry confidence (first prediction)
            entry_confidences.append(period['predictions'][0].confidence)
            
            # Exit confidence (last prediction) 
            exit_confidences.append(period['predictions'][-1].confidence)
            
            # Calculate maximum drawdown during period
            if 'end_price' in period:
                prices = []
                start_idx = period['start_idx']
                end_idx = period.get('end_idx', start_idx)
                
                # Get price series for this period
                for i in range(max(0, start_idx), min(len(period['predictions']) + start_idx, end_idx + 1)):
                    if i < len(df):
                        prices.append(df['close'].iloc[i])
                
                if len(prices) > 1:
                    # Calculate drawdown
                    peak = prices[0]
                    max_dd = 0
                    for price in prices:
                        if trend_type == "UPTREND":
                            peak = max(peak, price)
                            drawdown = (peak - price) / peak
                        else:  # DOWNTREND
                            peak = min(peak, price)  # In downtrend, peak is the highest point we fell from
                            drawdown = (price - peak) / abs(peak) if peak != 0 else 0
                        max_dd = max(max_dd, abs(drawdown))
                    max_drawdowns.append(max_dd * 100)  # Convert to percentage
    
    if entry_confidences:
        print(f"      Entry Quality: Avg confidence {np.mean(entry_confidences):.3f} (range: {min(entry_confidences):.3f}-{max(entry_confidences):.3f})")
    if exit_confidences:
        print(f"      Exit Quality: Avg confidence {np.mean(exit_confidences):.3f} (range: {min(exit_confidences):.3f}-{max(exit_confidences):.3f})")
    if max_drawdowns:
        print(f"      Risk Metrics: Avg max drawdown {np.mean(max_drawdowns):.2f}% (worst: {max(max_drawdowns):.2f}%)")
    
    # Calculate win rate and risk-reward ratio
    if periods:
        profitable_periods = 0
        total_return = 0
        winning_returns = []
        losing_returns = []
        
        for period in periods:
            if 'end_price' in period:
                ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                total_return += ret
                
                if ret > 0:
                    profitable_periods += 1
                    winning_returns.append(ret)
                else:
                    losing_returns.append(abs(ret))
        
        win_rate = profitable_periods / len(periods) * 100
        avg_win = np.mean(winning_returns) if winning_returns else 0
        avg_loss = np.mean(losing_returns) if losing_returns else 0
        risk_reward = avg_win / avg_loss if avg_loss > 0 else float('inf')
        
        print(f"      Win Rate: {win_rate:.1f}% ({profitable_periods}/{len(periods)} periods)")
        print(f"      Risk/Reward: {risk_reward:.2f} (avg win: {avg_win:.2f}%, avg loss: {avg_loss:.2f}%)")
        print(f"      Total Return: {total_return:.2f}% across {len(periods)} periods")

def print_algorithmic_trading_insights(hc_uptrends, hc_downtrends):
    """Generate specific algorithmic trading recommendations"""
    
    print(f"\n🚀 ALGORITHMIC TRADING STRATEGY RECOMMENDATIONS:")
    print("="*60)
    
    if hc_uptrends:
        up_returns = []
        up_durations = []
        for period in hc_uptrends:
            if 'end_price' in period:
                ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                up_returns.append(ret)
                up_durations.append(period['duration'])
        
        if up_returns:
            print(f"\n📈 UPTREND STRATEGY:")
            print(f"   💡 RECOMMENDED APPROACH: Long positions on ultra-high-confidence uptrend signals")
            print(f"   🎯 ENTRY: Enter when confidence > 75% AND regime = TRENDING_UP")
            print(f"   ⏰ HOLD TIME: Average optimal hold {np.mean(up_durations):.1f} candles ({np.mean(up_durations)*3:.1f} minutes)")
            print(f"   💰 EXPECTED RETURN: {np.mean(up_returns):.2f}% per position (σ={np.std(up_returns):.2f}%)")
            print(f"   🛡️ RISK MANAGEMENT: Stop-loss at -0.5% or regime change to VOLATILE/FLAT")
    
    if hc_downtrends:
        down_returns = []
        down_durations = []
        for period in hc_downtrends:
            if 'end_price' in period:
                ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                down_returns.append(ret)
                down_durations.append(period['duration'])
        
        if down_returns:
            print(f"\n📉 DOWNTREND STRATEGY:")
            print(f"   💡 RECOMMENDED APPROACH: Short positions or hedging on ultra-high-confidence downtrend signals")
            print(f"   🎯 ENTRY: Enter short when confidence > 75% AND regime = TRENDING_DOWN")
            print(f"   ⏰ HOLD TIME: Average optimal hold {np.mean(down_durations):.1f} candles ({np.mean(down_durations)*3:.1f} minutes)")
            print(f"   💰 EXPECTED RETURN: {np.mean(down_returns):.2f}% per position (σ={np.std(down_returns):.2f}%)")
            print(f"   🛡️ RISK MANAGEMENT: Stop-loss at -0.5% or regime change to VOLATILE/FLAT")
    
    print(f"\n⚙️ IMPLEMENTATION GUIDELINES:")
    print(f"   🔄 POSITION SIZING: Risk 1-2% of capital per trade")
    print(f"   📊 MONITORING: Check regime every 3 minutes (1 candle)")
    print(f"   🚪 EXIT CONDITIONS:")
    print(f"      • Regime changes to VOLATILE, FLAT, or BREAKOUT")
    print(f"      • Confidence drops below 75%")
    print(f"      • Stop-loss or take-profit levels hit")
    print(f"   📈 SCALING: Increase position size for confidence > 80%")

def create_high_confidence_visualization(hc_uptrends, hc_downtrends, df):
    """Create visualization specifically for high-confidence trends"""
    
    if not hc_uptrends and not hc_downtrends:
        return
    
    try:
        # Create high-confidence trend analysis charts
        fig, ((ax1, ax2), (ax3, ax4)) = plt.subplots(2, 2, figsize=(16, 12))
        fig.suptitle('Ultra-High-Confidence Algorithmic Trading Analysis (>75% Confidence)', fontsize=16, fontweight='bold')
        
        # 1. High-confidence return distribution
        if hc_uptrends and hc_downtrends:
            hc_up_returns = []
            hc_down_returns = []
            
            for period in hc_uptrends:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    hc_up_returns.append(ret)
            
            for period in hc_downtrends:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    hc_down_returns.append(ret)
            
            if hc_up_returns and hc_down_returns:
                ax1.hist(hc_up_returns, bins=15, alpha=0.7, color='darkgreen', label=f'UHC Uptrends (n={len(hc_up_returns)})')
                ax1.hist(hc_down_returns, bins=15, alpha=0.7, color='darkred', label=f'UHC Downtrends (n={len(hc_down_returns)})')
                ax1.axvline(x=0, color='black', linestyle='--', alpha=0.5)
                ax1.set_xlabel('Return per Period (%)')
                ax1.set_ylabel('Frequency')
                ax1.set_title('Ultra-High-Confidence Return Distribution')
                ax1.legend()
                ax1.grid(True, alpha=0.3)
        
        # 2. Confidence vs Return for high-confidence periods
        if hc_uptrends or hc_downtrends:
            all_confidences = []
            all_returns = []
            colors = []
            
            for period in hc_uptrends:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    avg_conf = np.mean([p.confidence for p in period['predictions']])
                    all_confidences.append(avg_conf)
                    all_returns.append(ret)
                    colors.append('darkgreen')
            
            for period in hc_downtrends:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    avg_conf = np.mean([p.confidence for p in period['predictions']])
                    all_confidences.append(avg_conf)
                    all_returns.append(ret)
                    colors.append('darkred')
            
            if all_confidences and all_returns:
                ax2.scatter(all_confidences, all_returns, c=colors, alpha=0.7, s=60)
                ax2.set_xlabel('Average Confidence')
                ax2.set_ylabel('Return (%)')
                ax2.set_title('Ultra-High-Confidence: Confidence vs Return')
                ax2.grid(True, alpha=0.3)
                ax2.axvline(x=0.75, color='blue', linestyle='-', alpha=0.7, label='75% threshold')
                ax2.axvline(x=0.80, color='purple', linestyle='--', alpha=0.7, label='80% scaling threshold')
                ax2.axhline(y=0, color='black', linestyle='-', alpha=0.3)
                ax2.legend()
        
        # 3. Risk-Reward Analysis
        if hc_uptrends and hc_downtrends:
            up_wins = []
            up_losses = []
            down_wins = []
            down_losses = []
            
            for period in hc_uptrends:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    if ret > 0:
                        up_wins.append(ret)
                    else:
                        up_losses.append(abs(ret))
            
            for period in hc_downtrends:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    if ret > 0:
                        down_wins.append(ret)
                    else:
                        down_losses.append(abs(ret))
            
            # Create risk-reward visualization
            categories = []
            values = []
            colors_bar = []
            
            if up_wins:
                categories.append('Up Wins')
                values.append(np.mean(up_wins))
                colors_bar.append('green')
            if up_losses:
                categories.append('Up Losses')
                values.append(-np.mean(up_losses))
                colors_bar.append('red')
            if down_wins:
                categories.append('Down Wins')
                values.append(np.mean(down_wins))
                colors_bar.append('darkgreen')
            if down_losses:
                categories.append('Down Losses')
                values.append(-np.mean(down_losses))
                colors_bar.append('darkred')
            
            if categories and values:
                bars = ax3.bar(categories, values, color=colors_bar, alpha=0.7)
                ax3.set_ylabel('Average Return (%)')
                ax3.set_title('Risk-Reward Profile')
                ax3.grid(True, alpha=0.3)
                ax3.axhline(y=0, color='black', linestyle='-', alpha=0.5)
                
                # Add value labels on bars
                for bar, value in zip(bars, values):
                    height = bar.get_height()
                    ax3.text(bar.get_x() + bar.get_width()/2., height + (0.01 if height > 0 else -0.03),
                            f'{value:.2f}%', ha='center', va='bottom' if height > 0 else 'top')
        
        # 4. Trading Performance Timeline
        if hc_uptrends or hc_downtrends:
            all_periods = hc_uptrends + hc_downtrends
            all_periods.sort(key=lambda x: x['start_time'])
            
            cumulative_return = 0
            timeline_returns = [0]
            timeline_dates = [all_periods[0]['start_time'] if all_periods else None]
            
            for period in all_periods:
                if 'end_price' in period:
                    ret = (period['end_price'] - period['start_price']) / period['start_price'] * 100
                    cumulative_return += ret
                    timeline_returns.append(cumulative_return)
                    timeline_dates.append(period.get('end_time', period['start_time']))
            
            if len(timeline_returns) > 1 and timeline_dates[0] is not None:
                ax4.plot(timeline_dates, timeline_returns, color='blue', linewidth=2, alpha=0.8)
                ax4.fill_between(timeline_dates, timeline_returns, alpha=0.3, color='blue')
                ax4.set_xlabel('Time')
                ax4.set_ylabel('Cumulative Return (%)')
                ax4.set_title('Ultra-High-Confidence Strategy Performance')
                ax4.grid(True, alpha=0.3)
                ax4.axhline(y=0, color='black', linestyle='-', alpha=0.5)
        
        plt.tight_layout()
        
        # Save the ultra-high-confidence analysis chart
        hc_chart_path = 'ultra_high_confidence_analysis.png'
        plt.savefig(hc_chart_path, dpi=300, bbox_inches='tight')
        print(f"\n📊 Ultra-high-confidence analysis dashboard saved to: {hc_chart_path}")
        plt.close()
        
    except Exception as e:
        print(f"   Error creating high-confidence visualization: {e}")

def print_comprehensive_statistics(prediction_module, df, predictions):
    """Print comprehensive statistics for the analyzed period"""
    print("\n" + "="*80)
    print("📊 COMPREHENSIVE ANALYSIS STATISTICS")
    print("="*80)
    
    # Basic period info
    start_time = df.index[0]
    end_time = df.index[-1]
    total_candles = len(df)
    analyzed_candles = len(predictions)
    period_duration = end_time - start_time
    
    print(f"\n🕒 PERIOD ANALYSIS:")
    print(f"   Start Time: {start_time}")
    print(f"   End Time: {end_time}")
    print(f"   Duration: {period_duration}")
    print(f"   Total Candles: {total_candles:,}")
    print(f"   Analyzed Candles: {analyzed_candles:,}")
    print(f"   Analysis Coverage: {analyzed_candles/total_candles*100:.1f}%")
    
    # Price movement statistics
    start_price = df['close'].iloc[0]
    end_price = df['close'].iloc[-1]
    price_change = end_price - start_price
    price_change_pct = (price_change / start_price) * 100
    max_price = df['close'].max()
    min_price = df['close'].min()
    price_range = max_price - min_price
    price_volatility = df['close'].pct_change().std() * 100
    
    print(f"\n💰 PRICE STATISTICS:")
    print(f"   Start Price: ${start_price:,.2f}")
    print(f"   End Price: ${end_price:,.2f}")
    print(f"   Price Change: ${price_change:,.2f} ({price_change_pct:+.2f}%)")
    print(f"   High: ${max_price:,.2f}")
    print(f"   Low: ${min_price:,.2f}")
    print(f"   Range: ${price_range:,.2f} ({price_range/start_price*100:.2f}%)")
    print(f"   Volatility (std): {price_volatility:.3f}%")
    
    # Regime distribution
    from collections import Counter
    regime_counts = Counter([p.regime for p in predictions if p is not None])
    total_regime_candles = sum(regime_counts.values())
    
    print(f"\n🎯 REGIME DISTRIBUTION:")
    for regime, count in regime_counts.most_common():
        percentage = (count / total_regime_candles) * 100
        print(f"   {regime.name}: {count:,} candles ({percentage:.1f}%)")
    
    # Confidence statistics
    confidences = [p.confidence for p in predictions if p is not None]
    avg_confidence = sum(confidences) / len(confidences)
    min_confidence = min(confidences)
    max_confidence = max(confidences)
    high_conf_count = sum(1 for c in confidences if c > 0.7)
    
    print(f"\n🎲 CONFIDENCE STATISTICS:")
    print(f"   Average Confidence: {avg_confidence:.3f}")
    print(f"   Min Confidence: {min_confidence:.3f}")
    print(f"   Max Confidence: {max_confidence:.3f}")
    print(f"   High Confidence (>70%): {high_conf_count} ({high_conf_count/len(confidences)*100:.1f}%)")
    
    # Volatility and trend statistics
    volatilities = [p.volatility_score for p in predictions if p is not None]
    trends = [p.trend_strength for p in predictions if p is not None]
    
    avg_volatility = sum(volatilities) / len(volatilities)
    avg_trend = sum(trends) / len(trends)
    
    print(f"\n📈 TECHNICAL INDICATORS:")
    print(f"   Average Volatility Score: {avg_volatility:.3f}")
    print(f"   Average Trend Strength: {avg_trend:.3f}")
    print(f"   Strong Trends (|trend| > 0.5): {sum(1 for t in trends if abs(t) > 0.5)} ({sum(1 for t in trends if abs(t) > 0.5)/len(trends)*100:.1f}%)")
    print(f"   High Volatility (>0.6): {sum(1 for v in volatilities if v > 0.6)} ({sum(1 for v in volatilities if v > 0.6)/len(volatilities)*100:.1f}%)")
    
    # Trading recommendations distribution
    recommendations = [p.recommended_action for p in predictions if p is not None]
    rec_counts = Counter(recommendations)
    
    print(f"\n📋 TRADING RECOMMENDATIONS:")
    for action, count in rec_counts.most_common():
        percentage = (count / len(recommendations)) * 100
        print(f"   {action}: {count:,} times ({percentage:.1f}%)")
    
    # Volume statistics
    avg_volume = df['volume_usd'].mean()
    max_volume = df['volume_usd'].max()
    min_volume = df['volume_usd'].min()
    
    print(f"\n📊 VOLUME STATISTICS:")
    print(f"   Average Volume: ${avg_volume:,.0f}")
    print(f"   Max Volume: ${max_volume:,.0f}")
    print(f"   Min Volume: ${min_volume:,.0f}")
    print(f"   Volume Range: {max_volume/min_volume:.1f}x")
    
    # Extremes calculator statistics (if available)
    if hasattr(prediction_module, 'extremes_calculator') and prediction_module.extremes_calculator:
        extremes = prediction_module.extremes_calculator.extremes
        print(f"\n🎯 NORMALIZATION EXTREMES:")
        print(f"   Loaded {len(extremes)} indicator groups")
        for group in ['roc', 'momentum', 'volume_factor']:
            if group in extremes and 'weighted' in extremes[group]:
                data = extremes[group]['weighted']
                print(f"   {group.upper()}: range [{data['p5']:.4f}, {data['p95']:.4f}], mean {data['mean']:.4f}")
    
    # Market making insights
    from core.enums import MarketRegime
    flat_count = regime_counts.get(MarketRegime.FLAT, 0)
    trending_up_count = regime_counts.get(MarketRegime.TRENDING_UP, 0)
    trending_down_count = regime_counts.get(MarketRegime.TRENDING_DOWN, 0)
    volatile_count = regime_counts.get(MarketRegime.VOLATILE, 0)
    breakout_count = regime_counts.get(MarketRegime.BREAKOUT, 0)
    
    trending_count = trending_up_count + trending_down_count
    market_making_friendly = flat_count + volatile_count
    trend_following_friendly = trending_count + breakout_count
    
    print(f"\n🤖 MARKET MAKING INSIGHTS:")
    print(f"   Market Making Friendly: {market_making_friendly} candles ({market_making_friendly/total_regime_candles*100:.1f}%)")
    print(f"     - FLAT periods: {flat_count} ({flat_count/total_regime_candles*100:.1f}%)")
    print(f"     - VOLATILE periods: {volatile_count} ({volatile_count/total_regime_candles*100:.1f}%)")
    print(f"   Trend Following Friendly: {trend_following_friendly} candles ({trend_following_friendly/total_regime_candles*100:.1f}%)")
    print(f"     - TRENDING_UP periods: {trending_up_count} ({trending_up_count/total_regime_candles*100:.1f}%)")
    print(f"     - TRENDING_DOWN periods: {trending_down_count} ({trending_down_count/total_regime_candles*100:.1f}%)")
    print(f"     - BREAKOUT periods: {breakout_count} ({breakout_count/total_regime_candles*100:.1f}%)")
    
    # Regime persistence analysis
    regime_changes = 0
    if len(predictions) > 1:
        for i in range(1, len(predictions)):
            if predictions[i] is not None and predictions[i-1] is not None:
                if predictions[i].regime != predictions[i-1].regime:
                    regime_changes += 1
            # Skipping None predictions silently
    
    avg_regime_duration = len(predictions) / (regime_changes + 1) if regime_changes > 0 else len(predictions)
    
    print(f"\n⏱️  REGIME PERSISTENCE:")
    print(f"   Total Regime Changes: {regime_changes}")
    print(f"   Average Regime Duration: {avg_regime_duration:.1f} candles ({avg_regime_duration * 3:.1f} minutes)")
    print(f"   Regime Stability: {(1 - regime_changes/len(predictions))*100:.1f}%")
    
    # Detailed trend analysis
    print_trend_analysis(df, predictions)
    
    # High-confidence trend analysis
    print_high_confidence_analysis(df, predictions)
    
    print("\n" + "="*80)

if __name__ == "__main__":
    main() 