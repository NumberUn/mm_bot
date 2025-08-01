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
import seaborn as sns

class RegimeVisualizer:
    """Visualizes price data and market regimes"""
    
    def __init__(self):
        # Color scheme for different regimes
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
        
        # Get the subset of data to visualize
        data_subset = historical_data.iloc[start_index:end_index].copy()
        
        # Get predictions for this subset
        predictions = self._get_predictions(data_subset)
        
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
        
        plt.show()
    
    def _get_predictions(self, df: pd.DataFrame) -> list:
        """Get predictions for each candle in the dataset"""
        
        # Convert to candles
        candles = self._df_to_candles(df)
        
        # Create prediction module
        prediction_module = PredictionModule(candles, tests=False)
        
        # Get predictions for each candle
        predictions = []
        min_lookback = prediction_module.lookback_size + 20
        
        for i in range(len(df)):
            if i < min_lookback:
                # Not enough data for prediction
                predictions.append(None)
            else:
                try:
                    prediction = prediction_module._predict_single_candle(i)
                    predictions.append(prediction)
                except Exception as e:
                    print(f"Error getting prediction at index {i}: {e}")
                    predictions.append(None)
        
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
    
    # Create regime summary
    regime_stats = visualizer.create_regime_summary(df)
    visualizer.print_regime_summary(regime_stats)
    
    # Get predictions for analysis
    predictions = visualizer._get_predictions(df)
    
    # Run optimization analysis
    visualizer.analyze_and_recommend_optimizations(regime_stats, predictions, df)
    
    # Create visualization for a subset of data (last 1000 candles for performance)
    start_idx = max(0, len(df) - 1000)
    print(f"\nCreating visualization for candles {start_idx} to {len(df)}...")
    
    visualizer.visualize_regimes(df, start_index=start_idx, 
                                save_path='regime_visualization.png')

if __name__ == "__main__":
    main() 