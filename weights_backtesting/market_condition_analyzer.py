#!/usr/bin/env python3
"""
Market Condition Analyzer
Recognizes market conditions from historical data for backtesting and weight optimization
"""

import pandas as pd
import numpy as np
from typing import Dict, List, Tuple, Optional
from dataclasses import dataclass
from enum import Enum
import math
import traceback

class MarketCondition(Enum):
    """Market conditions for backtesting"""
    STRONG_UPTREND = "strong_uptrend"
    WEAK_UPTREND = "weak_uptrend"
    SIDEWAYS_BULLISH = "sideways_bullish"
    SIDEWAYS_BEARISH = "sideways_bearish"
    WEAK_DOWNTREND = "weak_downtrend"
    STRONG_DOWNTREND = "strong_downtrend"
    HIGH_VOLATILITY = "high_volatility"
    LOW_VOLATILITY = "low_volatility"
    BREAKOUT_UP = "breakout_up"
    BREAKOUT_DOWN = "breakout_down"
    CONSOLIDATION = "consolidation"

@dataclass
class MarketConditionResult:
    """Result of market condition analysis"""
    condition: MarketCondition
    confidence: float
    duration: int  # How many candles this condition lasted
    start_index: int
    end_index: int
    price_change: float  # Total price change during this period
    volatility: float
    trend_strength: float
    volume_profile: str  # "increasing", "decreasing", "stable"

class MarketConditionAnalyzer:
    """Analyzes historical data to recognize market conditions"""
    
    def __init__(self, lookback_period: int = 50):
        self.lookback_period = lookback_period
        
        # Thresholds for condition recognition - Updated based on actual data distribution
        self.thresholds = {
            'strong_trend': 0.6,      # Reduced from 0.7 to detect more trends
            'weak_trend': 0.2,        # Reduced from 0.3 to detect more weak trends
            'high_volatility': 0.0018, # Updated from 0.5 to 0.0018 based on data analysis (80th percentile)
            'low_volatility': 0.0009,  # Updated from 0.15 to 0.0009 based on data analysis (20th percentile)
            'breakout_threshold': 0.8, # Breakout confidence threshold
            'consolidation_threshold': 0.15  # Increased from 0.1 to be more selective
        }
    
    def analyze_market_conditions(self, df: pd.DataFrame) -> List[MarketConditionResult]:
        """Analyze market conditions throughout the dataset"""
        
        conditions = []
        current_index = self.lookback_period
        
        while current_index < len(df):
            # Analyze current market condition
            condition_result = self._analyze_single_period(df, current_index)
            
            if condition_result:
                conditions.append(condition_result)
                # Skip to the end of this condition
                current_index = condition_result.end_index + 1
            else:
                current_index += 1
        
        return conditions
    
    def _analyze_single_period(self, df: pd.DataFrame, start_index: int) -> Optional[MarketConditionResult]:
        """Analyze market condition starting from a specific index"""
        
        # Calculate technical indicators for the analysis period
        end_index = min(start_index + self.lookback_period, len(df))
        analysis_df = df.iloc[start_index:end_index]
        
        if len(analysis_df) < 20:  # Need minimum data
            return None
        
        # Calculate key metrics
        try:
            price_change = self._calculate_price_change(analysis_df)
            volatility = self._calculate_volatility(analysis_df)
            trend_strength = self._calculate_trend_strength(analysis_df)
            volume_profile = self._analyze_volume_profile(analysis_df)
        except Exception as e:
            print(f"DEBUG: Metric calculation failed for period {start_index}: {e}")
            print(f"DEBUG: Analysis DataFrame shape: {analysis_df.shape}")
            print(f"DEBUG: Analysis DataFrame head: {analysis_df.head()}")
            return None
        
        # DEBUG: Print metrics for first few periods only
        if start_index < 3:  # Reduced from 5 to 3
            print(f"DEBUG Period {start_index}: price_change={price_change:.4f}, volatility={volatility:.4f}, trend_strength={trend_strength:.4f}, volume_profile={volume_profile}")
        
        # Determine market condition
        condition, confidence = self._classify_market_condition(
            price_change, volatility, trend_strength, volume_profile, analysis_df
        )
        
        # DEBUG: Print classification for first few periods only
        if start_index < 3:  # Reduced from 5 to 3
            print(f"DEBUG Classification: {condition.value}, confidence={confidence:.4f}")
        
        # Find how long this condition persists
        duration = self._find_condition_duration(df, start_index, condition, confidence)
        
        # DEBUG: Print duration for first few periods only
        if start_index < 3:  # Reduced from 5 to 3
            print(f"DEBUG Duration: {duration} candles")
        
        return MarketConditionResult(
            condition=condition,
            confidence=confidence,
            duration=duration,
            start_index=start_index,
            end_index=start_index + duration - 1,
            price_change=price_change,
            volatility=volatility,
            trend_strength=trend_strength,
            volume_profile=volume_profile
        )
    
    def _calculate_price_change(self, df: pd.DataFrame) -> float:
        """Calculate total price change over the period"""
        start_price = df['close'].iloc[0]
        end_price = df['close'].iloc[-1]
        return (end_price - start_price) / start_price
    
    def _calculate_volatility(self, df: pd.DataFrame) -> float:
        """Calculate volatility using ATR and price changes"""
        try:
            # Use ATR if available and has valid values, otherwise calculate from price changes
            if 'atr' in df.columns:
                # Filter out NaN values from ATR
                valid_atr = df['atr'].dropna()
                if len(valid_atr) > 0:
                    avg_atr = valid_atr.mean()
                    avg_price = df['close'].mean()
                    if avg_price > 0:
                        return avg_atr / avg_price
                    else:
                        raise ValueError("Average price is zero or negative")
                else:
                    print(f"DEBUG: ATR column exists but all values are NaN")
            
            # Fallback to price change calculation
            returns = df['close'].pct_change().dropna()
            if len(returns) > 1:
                return returns.std()
            else:
                # If we have very few data points, use a simple approach
                if len(df) >= 2:
                    # Calculate simple price change volatility
                    price_changes = []
                    for i in range(1, len(df)):
                        change = (df['close'].iloc[i] - df['close'].iloc[i-1]) / df['close'].iloc[i-1]
                        price_changes.append(change)
                    return np.std(price_changes) if len(price_changes) > 0 else 0.0
                else:
                    raise ValueError("Insufficient data for volatility calculation")
                
        except Exception as e:
            # DEBUG: Print the actual error instead of returning NaN
            print(f"DEBUG: Volatility calculation failed: {e}")
            print(f"DEBUG: DataFrame shape: {df.shape}")
            print(f"DEBUG: Close prices: {df['close'].tolist()}")
            raise  # Re-raise the exception instead of returning NaN
    
    def _calculate_trend_strength(self, df: pd.DataFrame) -> float:
        """Calculate trend strength using multiple indicators"""
        
        try:
            # Need at least 2 points for correlation
            if len(df) < 2:
                return 0.0
            
            # Linear regression R-squared
            x = np.arange(len(df))
            y = df['close'].values
            
            # Check for constant values which cause correlation issues
            if np.std(y) == 0 or np.std(x) == 0:
                return 0.0
            
            # Check for NaN values in close prices
            if np.isnan(y).any():
                print(f"DEBUG: NaN values found in close prices: {y}")
                return 0.0
            
            with np.errstate(divide='ignore', invalid='ignore'):
                correlation = np.corrcoef(x, y)[0, 1]
                if np.isnan(correlation):
                    print(f"DEBUG: Correlation is NaN. x={x}, y={y}")
                    return 0.0
                trend_strength = abs(correlation)
                
                # Only flag as suspicious if we have very few data points AND perfect correlation
                # Perfect correlation with 2-3 points is actually normal for short timeframes
                if trend_strength > 0.99 and len(df) <= 3:
                    # This is normal for very short periods - don't flag as suspicious
                    pass
                elif trend_strength > 0.999 and len(df) > 3:
                    # Only flag as suspicious for longer periods with near-perfect correlation
                    print(f"DEBUG: Suspicious trend strength: {trend_strength}")
                    print(f"DEBUG: x={x}, y={y}")
                    print(f"DEBUG: correlation={correlation}")
            
            # Add moving average alignment
            if 'sma_short' in df.columns and 'sma_long' in df.columns:
                ma_alignment = self._calculate_ma_alignment(df)
                trend_strength = (trend_strength + ma_alignment) / 2
            
            return trend_strength
            
        except Exception as e:
            print(f"DEBUG: Trend strength calculation failed: {e}")
            print(f"DEBUG: DataFrame shape: {df.shape}")
            print(f"DEBUG: Close prices: {df['close'].tolist()}")
            raise  # Re-raise the exception instead of returning 0.0
    
    def _calculate_ma_alignment(self, df: pd.DataFrame) -> float:
        """Calculate moving average alignment strength"""
        try:
            if 'sma_short' not in df.columns or 'sma_long' not in df.columns:
                # DEBUG: Missing MA columns
                print(f"DEBUG: Missing MA columns. Available: {list(df.columns)}")
                # Calculate alignment from price action instead of arbitrary 0.5
                if len(df) >= 10:
                    recent_prices = df['close'].tail(10).values
                    price_trend = (recent_prices[-1] - recent_prices[0]) / recent_prices[0]
                    return min(abs(price_trend) * 5, 0.8)  # Scale trend to 0-0.8 range
                return 0.4  # Conservative neutral value when no data available
            
            # Get the last valid values (skip NaN values at the beginning)
            short_ma_series = df['sma_short'].dropna()
            long_ma_series = df['sma_long'].dropna()
            
            if len(short_ma_series) == 0 or len(long_ma_series) == 0:
                # If no valid MA values, use a simple trend calculation instead
                if len(df) >= 5:
                    # Calculate simple trend using recent price changes
                    recent_prices = df['close'].tail(5).values
                    if len(recent_prices) >= 2:
                        trend = (recent_prices[-1] - recent_prices[0]) / recent_prices[0]
                        return min(abs(trend) * 10, 0.8)  # Scale trend to 0-0.8 range
                print(f"DEBUG: No valid MA values found - using neutral trend value")
                # Calculate from price action instead of arbitrary 0.5
                if len(df) >= 3:
                    recent_prices = df['close'].tail(3).values
                    price_trend = (recent_prices[-1] - recent_prices[0]) / recent_prices[0]
                    return min(abs(price_trend) * 8, 0.6)  # Scale trend to 0-0.6 range
                return 0.4  # Conservative neutral value when no data available
            
            short_ma = short_ma_series.iloc[-1]
            long_ma = long_ma_series.iloc[-1]
            current_price = df['close'].iloc[-1]
            
            # Check for NaN values
            if np.isnan(short_ma) or np.isnan(long_ma) or np.isnan(current_price):
                print(f"DEBUG: NaN values in MA calculation: short_ma={short_ma}, long_ma={long_ma}, current_price={current_price}")
                # Calculate from price action instead of arbitrary 0.5
                if len(df) >= 3:
                    recent_prices = df['close'].tail(3).values
                    price_trend = (recent_prices[-1] - recent_prices[0]) / recent_prices[0]
                    return min(abs(price_trend) * 8, 0.6)  # Scale trend to 0-0.6 range
                return 0.4  # Conservative neutral value when no data available
            
            # Check if MAs are aligned with trend
            if short_ma > long_ma and current_price > short_ma:
                return 0.8  # Strong bullish alignment
            elif short_ma < long_ma and current_price < short_ma:
                return 0.8  # Strong bearish alignment
            elif short_ma > long_ma:
                return 0.6  # Moderate bullish alignment (increased from 0.5)
            elif short_ma < long_ma:
                return 0.6  # Moderate bearish alignment (increased from 0.5)
            else:
                return 0.2  # Weak alignment
                
        except Exception as e:
            print(f"DEBUG: MA alignment calculation failed: {e}")
            # Calculate from price action instead of arbitrary 0.5
            try:
                if len(df) >= 3:
                    recent_prices = df['close'].tail(3).values
                    price_trend = (recent_prices[-1] - recent_prices[0]) / recent_prices[0]
                    return min(abs(price_trend) * 8, 0.6)  # Scale trend to 0-0.6 range
            except:
                pass
            return 0.4  # Conservative neutral value when no data available
    
    def _analyze_volume_profile(self, df: pd.DataFrame) -> str:
        """Analyze volume profile over the period"""
        if 'volume' not in df.columns and 'volume_usd' not in df.columns:
            return "stable"
        
        # Use volume_usd if available, otherwise volume
        volume_col = 'volume_usd' if 'volume_usd' in df.columns else 'volume'
        
        # Need at least 2 points to fit a line
        if len(df) < 2:
            return "stable"
        
        # Calculate volume trend using percentage changes instead of raw values
        try:
            # Check for NaN values in volume
            if df[volume_col].isna().any():
                print(f"DEBUG: NaN values found in volume column: {df[volume_col].tolist()}")
                return "stable"
            
            # Calculate percentage changes instead of using raw values
            volume_pct_changes = df[volume_col].pct_change().dropna()
            
            if len(volume_pct_changes) < 2:
                return "stable"
            
            # Filter out extreme outliers that could skew the trend calculation
            # Remove values beyond 3 standard deviations
            volume_std = volume_pct_changes.std()
            volume_mean = volume_pct_changes.mean()
            
            # Create a mask for reasonable values (within 3 std devs)
            reasonable_mask = (volume_pct_changes >= volume_mean - 3 * volume_std) & \
                            (volume_pct_changes <= volume_mean + 3 * volume_std)
            
            filtered_pct_changes = volume_pct_changes[reasonable_mask]
            
            # If we have too few points after filtering, use original data
            if len(filtered_pct_changes) < 2:
                filtered_pct_changes = volume_pct_changes
            
            # Calculate trend using filtered percentage changes
            with np.errstate(divide='ignore', invalid='ignore'):
                volume_trend = np.polyfit(range(len(filtered_pct_changes)), filtered_pct_changes, 1)[0]
                
            # More realistic threshold for volume trend - allow for larger swings
            # Volume can have much larger percentage changes than price
            if abs(volume_trend) > 5.0:  # Increased from 1.0 to 5.0 for crypto volatility
                # Commented out debug output since crypto volume can be very volatile
                # print(f"DEBUG: Suspicious volume trend (pct): {volume_trend}")
                # print(f"DEBUG: Volume pct changes: {filtered_pct_changes.tolist()}")
                return "stable"
                
        except Exception as e:
            print(f"DEBUG: Volume trend calculation failed: {e}")
            print(f"DEBUG: Volume data: {df[volume_col].tolist()}")
            return "stable"
        
        # Calculate coefficient of variation using filtered percentage changes
        volume_pct_std = filtered_pct_changes.std()
        volume_pct_mean = filtered_pct_changes.mean()
        
        # Use absolute values for CV calculation
        if abs(volume_pct_mean) > 0:
            volume_cv = volume_pct_std / abs(volume_pct_mean)
        else:
            volume_cv = volume_pct_std  # If mean is zero, just use std
        
        # More realistic thresholds for volume classification
        # Volume can be much more volatile than price
        if volume_trend > 0.05 and volume_cv < 5.0:  # Positive trend with moderate volatility
            return "increasing"
        elif volume_trend < -0.05 and volume_cv < 5.0:  # Negative trend with moderate volatility
            return "decreasing"
        else:
            return "stable"
    
    def _classify_market_condition(self, price_change: float, volatility: float, 
                                 trend_strength: float, volume_profile: str,
                                 df: pd.DataFrame) -> Tuple[MarketCondition, float]:
        """Classify market condition based on metrics"""
        
        # DEBUG: Print thresholds and values for first few classifications only
        debug_enabled = False  # Disable debug output to prevent infinite loops
        if debug_enabled:
            print(f"DEBUG Classification check:")
            print(f"  price_change: {price_change:.4f}")
            print(f"  volatility: {volatility:.4f} (threshold: {self.thresholds['high_volatility']:.4f})")
            print(f"  trend_strength: {trend_strength:.4f} (strong: {self.thresholds['strong_trend']:.4f}, weak: {self.thresholds['weak_trend']:.4f})")
            print(f"  volume_profile: {volume_profile}")
        
        # Check for breakouts first
        if self._is_breakout(df, price_change, volume_profile):
            if debug_enabled:
                print(f"DEBUG: BREAKOUT detected")
            if price_change > 0:
                return MarketCondition.BREAKOUT_UP, 0.9
            else:
                return MarketCondition.BREAKOUT_DOWN, 0.9
        
        # Check for high volatility conditions
        if volatility > self.thresholds['high_volatility']:
            if debug_enabled:
                print(f"DEBUG: HIGH_VOLATILITY check")
            if trend_strength > self.thresholds['strong_trend']:
                if price_change > 0:
                    if debug_enabled:
                        print(f"DEBUG: STRONG_UPTREND (high vol)")
                    return MarketCondition.STRONG_UPTREND, 0.85
                else:
                    if debug_enabled:
                        print(f"DEBUG: STRONG_DOWNTREND (high vol)")
                    return MarketCondition.STRONG_DOWNTREND, 0.85
            else:
                if debug_enabled:
                    print(f"DEBUG: HIGH_VOLATILITY")
                return MarketCondition.HIGH_VOLATILITY, 0.8
        
        # Check for low volatility conditions
        if volatility < self.thresholds['low_volatility']:
            if debug_enabled:
                print(f"DEBUG: LOW_VOLATILITY check")
            if trend_strength < self.thresholds['consolidation_threshold']:
                if debug_enabled:
                    print(f"DEBUG: CONSOLIDATION")
                return MarketCondition.CONSOLIDATION, 0.7
            else:
                if price_change > 0:
                    if debug_enabled:
                        print(f"DEBUG: SIDEWAYS_BULLISH")
                    return MarketCondition.SIDEWAYS_BULLISH, 0.6
                else:
                    if debug_enabled:
                        print(f"DEBUG: SIDEWAYS_BEARISH")
                    return MarketCondition.SIDEWAYS_BEARISH, 0.6
        
        # Check for trending conditions
        if trend_strength > self.thresholds['strong_trend']:
            if price_change > 0:
                if debug_enabled:
                    print(f"DEBUG: STRONG_UPTREND")
                return MarketCondition.STRONG_UPTREND, 0.8
            else:
                if debug_enabled:
                    print(f"DEBUG: STRONG_DOWNTREND")
                return MarketCondition.STRONG_DOWNTREND, 0.8
        elif trend_strength > self.thresholds['weak_trend']:
            if price_change > 0:
                if debug_enabled:
                    print(f"DEBUG: WEAK_UPTREND")
                return MarketCondition.WEAK_UPTREND, 0.6
            else:
                if debug_enabled:
                    print(f"DEBUG: WEAK_DOWNTREND")
                return MarketCondition.WEAK_DOWNTREND, 0.6
        
        # Default to consolidation
        if debug_enabled:
            print(f"DEBUG: DEFAULT CONSOLIDATION")
        return MarketCondition.CONSOLIDATION, 0.5
    
    def _is_breakout(self, df: pd.DataFrame, price_change: float, volume_profile: str) -> bool:
        """Detect breakout conditions"""
        
        # Check if price broke out of recent range
        recent_high = df['high'].max()
        recent_low = df['low'].min()
        current_price = df['close'].iloc[-1]
        
        # Breakout criteria - Made more sensitive for crypto data
        # Removed volume requirement since data shows 100% stable volume profiles
        # Reduced from 2% to 1% price change threshold based on data analysis
        breakout_up = (current_price > recent_high * 0.98 and 
                      price_change > 0.01)  # Reduced from 0.02 to 0.01 (1%)
        
        breakout_down = (current_price < recent_low * 1.02 and 
                        price_change < -0.01)  # Reduced from -0.02 to -0.01 (-1%)
        
        return breakout_up or breakout_down
    
    def _find_condition_duration(self, df: pd.DataFrame, start_index: int, 
                               condition: MarketCondition, confidence: float) -> int:
        """Find how long the condition persists"""
        
        max_duration = min(100, len(df) - start_index)  # Max 100 candles
        
        # DEBUG: Print duration calculation for first few periods
        debug_enabled = start_index < 3  # Reduced from 5 to 3
        
        # Start with minimum duration of 2 to avoid single-row issues
        for duration in range(2, max_duration + 1):
            end_index = start_index + duration
            if end_index >= len(df):
                break
            
            # Check if condition still holds
            test_df = df.iloc[start_index:end_index]
            
            # Skip if we don't have enough data for meaningful analysis
            if len(test_df) < 5:  # Need at least 5 candles for reliable analysis
                continue
                
            try:
                price_change = self._calculate_price_change(test_df)
                volatility = self._calculate_volatility(test_df)
                trend_strength = self._calculate_trend_strength(test_df)
                volume_profile = self._analyze_volume_profile(test_df)
                
                new_condition, new_confidence = self._classify_market_condition(
                    price_change, volatility, trend_strength, volume_profile, test_df
                )
                
                # DEBUG: Print condition changes for first few periods
                if debug_enabled and duration <= 3:  # Reduced from 5 to 3
                    print(f"DEBUG Duration {duration}: {new_condition.value} (confidence: {new_confidence:.4f}) vs original {condition.value} (confidence: {confidence:.4f})")
                
                # If condition changed significantly, stop
                if new_condition != condition or abs(new_confidence - confidence) > 0.3:
                    if debug_enabled:
                        print(f"DEBUG: Condition changed at duration {duration}")
                    break
                    
            except Exception as e:
                # If calculation fails, assume condition has changed
                if debug_enabled:
                    print(f"DEBUG: Calculation failed at duration {duration}: {e}")
                break
        
        if debug_enabled:
            print(f"DEBUG: Final duration: {duration}")
        
        return duration
    
    def get_condition_statistics(self, conditions: List[MarketConditionResult]) -> Dict:
        """Get statistics about market conditions"""
        
        stats = {}
        for condition in MarketCondition:
            condition_results = [c for c in conditions if c.condition == condition]
            
            if condition_results:
                stats[condition.value] = {
                    'count': len(condition_results),
                    'avg_duration': np.mean([c.duration for c in condition_results]),
                    'avg_price_change': np.mean([c.price_change for c in condition_results]),
                    'avg_volatility': np.mean([c.volatility for c in condition_results]),
                    'avg_trend_strength': np.mean([c.trend_strength for c in condition_results]),
                    'avg_confidence': np.mean([c.confidence for c in condition_results])
                }
        
        return stats 