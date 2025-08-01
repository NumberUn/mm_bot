#!/usr/bin/env python3
"""
Debug script to identify data quality issues
"""

import pandas as pd
import numpy as np
import sys
import os

# Add parent directory to path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

def analyze_data_quality(df: pd.DataFrame):
    """Analyze data quality and identify issues"""
    
    print("🔍 DATA QUALITY ANALYSIS")
    print("=" * 50)
    
    print(f"Dataset shape: {df.shape}")
    print(f"Date range: {df.index[0]} to {df.index[-1]}")
    print()
    
    # Check each column
    for col in df.columns:
        print(f"📊 Column: {col}")
        
        # Basic stats
        data = df[col].dropna()
        print(f"  Non-null values: {len(data)}/{len(df)} ({len(data)/len(df)*100:.1f}%)")
        
        if len(data) > 0:
            print(f"  Min: {data.min()}")
            print(f"  Max: {data.max()}")
            print(f"  Mean: {data.mean():.6f}")
            print(f"  Std: {data.std():.6f}")
            
            # Check for problematic values
            zero_count = (data == 0).sum()
            negative_count = (data < 0).sum()
            inf_count = np.isinf(data).sum()
            nan_count = df[col].isna().sum()
            
            if zero_count > 0:
                print(f"  ⚠️  Zeros: {zero_count} values")
            if negative_count > 0:
                print(f"  ⚠️  Negatives: {negative_count} values")
            if inf_count > 0:
                print(f"  ❌ Infinities: {inf_count} values")
            if nan_count > 0:
                print(f"  ❌ NaN values: {nan_count}")
            
            # Check for constant data
            if data.std() == 0:
                print(f"  ❌ CONSTANT DATA - No variation!")
            
            # Check for extreme values
            if data.max() > 1e10 or data.min() < -1e10:
                print(f"  ⚠️  Extreme values detected")
        
        print()

def test_polyfit_issues(df: pd.DataFrame):
    """Test polyfit with different data segments to identify problematic areas"""
    
    print("🧪 POLYFIT DIAGNOSTICS")
    print("=" * 50)
    
    # Test volume data specifically
    volume_col = 'volume_usd' if 'volume_usd' in df.columns else 'volume'
    
    if volume_col in df.columns:
        print(f"Testing polyfit on {volume_col} column...")
        
        # Test different window sizes
        for window in [10, 20, 30, 50]:
            print(f"\nTesting window size: {window}")
            
            problematic_windows = []
            
            for i in range(0, len(df) - window, window):
                window_data = df[volume_col].iloc[i:i+window]
                
                try:
                    # Test polyfit
                    x = np.arange(len(window_data))
                    y = window_data.values
                    
                    # Check for issues before polyfit
                    if len(y) < 2:
                        problematic_windows.append(f"Window {i}-{i+window}: Insufficient data")
                        continue
                    
                    if np.all(y == y[0]):
                        problematic_windows.append(f"Window {i}-{i+window}: Constant data")
                        continue
                    
                    if np.any(np.isnan(y)) or np.any(np.isinf(y)):
                        problematic_windows.append(f"Window {i}-{i+window}: NaN/Inf values")
                        continue
                    
                    if np.any(y <= 0):
                        problematic_windows.append(f"Window {i}-{i+window}: Non-positive values")
                        continue
                    
                    # Try polyfit
                    coeffs = np.polyfit(x, y, 1)
                    print(f"  Window {i}-{i+window}: OK (slope={coeffs[0]:.6f})")
                    
                except Exception as e:
                    problematic_windows.append(f"Window {i}-{i+window}: {str(e)}")
            
            if problematic_windows:
                print(f"  ❌ Found {len(problematic_windows)} problematic windows:")
                for problem in problematic_windows[:5]:  # Show first 5
                    print(f"    {problem}")
                if len(problematic_windows) > 5:
                    print(f"    ... and {len(problematic_windows)-5} more")
            else:
                print(f"  ✅ All windows OK")

def test_correlation_issues(df: pd.DataFrame):
    """Test correlation calculation issues"""
    
    print("\n🔗 CORRELATION DIAGNOSTICS")
    print("=" * 50)
    
    # Test price data
    price_data = df['close'].dropna()
    
    print(f"Testing correlation on price data...")
    print(f"Price data length: {len(price_data)}")
    
    # Test different window sizes
    for window in [10, 20, 30, 50]:
        print(f"\nTesting window size: {window}")
        
        problematic_windows = []
        
        for i in range(0, len(price_data) - window, window):
            window_data = price_data.iloc[i:i+window]
            
            try:
                x = np.arange(len(window_data))
                y = window_data.values
                
                # Check for issues
                if len(y) < 2:
                    problematic_windows.append(f"Window {i}-{i+window}: Insufficient data")
                    continue
                
                if np.all(y == y[0]):
                    problematic_windows.append(f"Window {i}-{i+window}: Constant data")
                    continue
                
                if np.any(np.isnan(y)) or np.any(np.isinf(y)):
                    problematic_windows.append(f"Window {i}-{i+window}: NaN/Inf values")
                    continue
                
                # Try correlation
                corr_matrix = np.corrcoef(x, y)
                correlation = corr_matrix[0, 1]
                
                if np.isnan(correlation):
                    problematic_windows.append(f"Window {i}-{i+window}: NaN correlation")
                else:
                    print(f"  Window {i}-{i+window}: OK (corr={correlation:.3f})")
                    
            except Exception as e:
                problematic_windows.append(f"Window {i}-{i+window}: {str(e)}")
        
        if problematic_windows:
            print(f"  ❌ Found {len(problematic_windows)} problematic windows:")
            for problem in problematic_windows[:5]:
                print(f"    {problem}")
            if len(problematic_windows) > 5:
                print(f"    ... and {len(problematic_windows)-5} more")
        else:
            print(f"  ✅ All windows OK")

def main():
    """Main diagnostic function"""
    
    # Load the data
    csv_file = "historical_3min_BTC_30d.csv"
    
    if not os.path.exists(csv_file):
        print(f"❌ File not found: {csv_file}")
        return
    
    print(f"Loading data from: {csv_file}")
    df = pd.read_csv(csv_file, index_col=0, parse_dates=True)
    
    # Run diagnostics
    analyze_data_quality(df)
    test_polyfit_issues(df)
    test_correlation_issues(df)
    
    print("\n" + "=" * 50)
    print("🔧 RECOMMENDATIONS")
    print("=" * 50)
    print("Based on the analysis above, we can identify the root cause")
    print("and fix the data quality issues properly.")

if __name__ == "__main__":
    main() 