#!/usr/bin/env python3
"""
Plot weighted trend_strength and volatility from prediction cache database
"""

import sqlite3
import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
from matplotlib.gridspec import GridSpec
import sys
import configparser

# Load config for weights
config = configparser.ConfigParser()
config_path = sys.argv[1] if len(sys.argv) > 1 else 'config.ini'
config.read(config_path, "utf-8")

# Timeframe weights from config
WEIGHTS = {
    'short': float(config['SETTINGS'].get('SHORT_TIMEFRAME_WEIGHT', 0.15)),
    'medium': float(config['SETTINGS'].get('MEDIUM_TIMEFRAME_WEIGHT', 0.25)),
    'long': float(config['SETTINGS'].get('LONG_TIMEFRAME_WEIGHT', 0.4)),
    'global': float(config['SETTINGS'].get('GLOBAL_TIMEFRAME_WEIGHT', 0.2)),
}

def load_predictions(db_path: str, max_points: int = 100000) -> pd.DataFrame:
    """Load predictions from SQLite database with subsampling for large datasets"""
    with sqlite3.connect(db_path) as conn:
        # First get total count
        count = conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
        print(f"Total predictions in DB: {count}")
        
        # Calculate step for subsampling
        if count > max_points:
            # Use modulo to subsample evenly
            step = count // max_points
            print(f"Subsampling every {step}th row to get ~{max_points} points")
            query = f"""
                SELECT 
                    ts,
                    timestamp,
                    current_price,
                    trend_strength_short,
                    trend_strength_medium,
                    trend_strength_long,
                    trend_strength_global,
                    volatility_score_short,
                    volatility_score_medium,
                    volatility_score_long,
                    volatility_score_global
                FROM predictions
                WHERE rowid % {step} = 0
                ORDER BY ts
            """
        else:
            query = """
                SELECT 
                    ts,
                    timestamp,
                    current_price,
                    trend_strength_short,
                    trend_strength_medium,
                    trend_strength_long,
                    trend_strength_global,
                    volatility_score_short,
                    volatility_score_medium,
                    volatility_score_long,
                    volatility_score_global
                FROM predictions
                ORDER BY ts
            """
        df = pd.read_sql_query(query, conn)
    
    # Convert timestamp to datetime
    df['datetime'] = pd.to_datetime(df['ts'], unit='ms')
    df.set_index('datetime', inplace=True)
    
    return df

def calculate_weighted_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Calculate weighted trend_strength and volatility"""
    
    # Weighted trend strength
    df['weighted_trend'] = (
        df['trend_strength_short'] * WEIGHTS['short'] +
        df['trend_strength_medium'] * WEIGHTS['medium'] +
        df['trend_strength_long'] * WEIGHTS['long'] +
        df['trend_strength_global'] * WEIGHTS['global']
    )
    
    # Weighted volatility
    df['weighted_volatility'] = (
        df['volatility_score_short'] * WEIGHTS['short'] +
        df['volatility_score_medium'] * WEIGHTS['medium'] +
        df['volatility_score_long'] * WEIGHTS['long'] +
        df['volatility_score_global'] * WEIGHTS['global']
    )
    
    return df

def plot_indicators(df: pd.DataFrame, save_path: str = "prediction_indicators.png"):
    """Plot weighted trend_strength and volatility"""
    
    fig = plt.figure(figsize=(18, 12), constrained_layout=True)
    gs = GridSpec(3, 1, figure=fig, height_ratios=[1.0, 1.0, 1.0])
    
    plot_df = df
    
    # 1. Price chart (top)
    ax_price = fig.add_subplot(gs[0])
    ax_price.plot(plot_df.index, plot_df['current_price'], 'b-', linewidth=0.5, alpha=0.8)
    ax_price.set_title('BTC Price Over Time', fontsize=14, fontweight='bold')
    ax_price.set_ylabel('Price ($)', fontsize=12)
    ax_price.grid(True, alpha=0.3)
    ax_price.set_xlim(plot_df.index[0], plot_df.index[-1])
    
    # 2. Weighted Trend Strength (middle)
    ax_trend = fig.add_subplot(gs[1], sharex=ax_price)
    
    # Color based on positive/negative
    colors_trend = np.where(plot_df['weighted_trend'] >= 0, '#2ecc71', '#e74c3c')
    ax_trend.fill_between(plot_df.index, 0, plot_df['weighted_trend'], 
                          where=plot_df['weighted_trend'] >= 0, 
                          color='#2ecc71', alpha=0.6, label='Bullish')
    ax_trend.fill_between(plot_df.index, 0, plot_df['weighted_trend'], 
                          where=plot_df['weighted_trend'] < 0, 
                          color='#e74c3c', alpha=0.6, label='Bearish')
    ax_trend.axhline(y=0, color='black', linestyle='-', linewidth=1)
    
    # Add threshold lines
    trend_threshold = float(config['SETTINGS'].get('TREND_TRESHOLD', 0.71))
    ax_trend.axhline(y=trend_threshold, color='green', linestyle='--', linewidth=1, alpha=0.7, label=f'Trend Threshold ({trend_threshold})')
    ax_trend.axhline(y=-trend_threshold, color='red', linestyle='--', linewidth=1, alpha=0.7)
    
    ax_trend.set_title(f'Weighted Trend Strength (weights: short={WEIGHTS["short"]}, med={WEIGHTS["medium"]}, long={WEIGHTS["long"]}, global={WEIGHTS["global"]})', 
                       fontsize=14, fontweight='bold')
    ax_trend.set_ylabel('Trend Strength', fontsize=12)
    ax_trend.set_ylim(-1.1, 1.1)
    ax_trend.grid(True, alpha=0.3)
    ax_trend.legend(loc='upper right')
    
    # 3. Weighted Volatility (bottom)
    ax_vol = fig.add_subplot(gs[2], sharex=ax_price)
    
    # Color gradient based on volatility level
    ax_vol.fill_between(plot_df.index, 0, plot_df['weighted_volatility'], 
                        color='#9b59b6', alpha=0.6)
    ax_vol.plot(plot_df.index, plot_df['weighted_volatility'], 
                color='#8e44ad', linewidth=0.5)
    
    # Add threshold line
    vol_threshold = float(config['SETTINGS'].get('VOL_THRESHOLD', 0.67))
    ax_vol.axhline(y=vol_threshold, color='orange', linestyle='--', linewidth=1.5, 
                   label=f'Volatility Threshold ({vol_threshold})')
    
    ax_vol.set_title(f'Weighted Volatility Score', fontsize=14, fontweight='bold')
    ax_vol.set_ylabel('Volatility Score', fontsize=12)
    ax_vol.set_xlabel('Date', fontsize=12)
    ax_vol.set_ylim(0, 1.1)
    ax_vol.grid(True, alpha=0.3)
    ax_vol.legend(loc='upper right')
    
    # Add stats annotation
    stats_text = (
        f"Trend Stats:\n"
        f"  Mean: {df['weighted_trend'].mean():.3f}\n"
        f"  Std: {df['weighted_trend'].std():.3f}\n"
        f"  % Bullish: {(df['weighted_trend'] > 0).sum() / len(df) * 100:.1f}%\n"
        f"  % Strong Trend (|t|>{trend_threshold}): {(df['weighted_trend'].abs() > trend_threshold).sum() / len(df) * 100:.1f}%\n\n"
        f"Volatility Stats:\n"
        f"  Mean: {df['weighted_volatility'].mean():.3f}\n"
        f"  Std: {df['weighted_volatility'].std():.3f}\n"
        f"  % High Vol (>{vol_threshold}): {(df['weighted_volatility'] > vol_threshold).sum() / len(df) * 100:.1f}%"
    )
    
    fig.text(0.01, 0.01, stats_text, fontsize=10, fontfamily='monospace',
             verticalalignment='bottom',
             bbox=dict(boxstyle="round,pad=0.5", facecolor="white", alpha=0.9, edgecolor='gray'))
    
    plt.savefig(save_path, dpi=200, bbox_inches='tight')
    plt.close()
    
    print(f"Prediction indicators chart saved to: {save_path}")


def plot_individual_timeframes(df: pd.DataFrame, save_path: str = "prediction_indicators_detailed.png"):
    """Plot individual timeframe indicators for comparison"""
    
    fig, axes = plt.subplots(4, 2, figsize=(18, 16), sharex=True)
    fig.suptitle('Trend Strength & Volatility by Timeframe', fontsize=16, fontweight='bold')
    
    plot_df = df
    
    timeframes = ['short', 'medium', 'long', 'global']
    colors = ['#3498db', '#2ecc71', '#e67e22', '#9b59b6']
    
    for i, (tf, color) in enumerate(zip(timeframes, colors)):
        # Trend strength (left column)
        ax_t = axes[i, 0]
        trend_col = f'trend_strength_{tf}'
        ax_t.fill_between(plot_df.index, 0, plot_df[trend_col], 
                          where=plot_df[trend_col] >= 0, color='green', alpha=0.5)
        ax_t.fill_between(plot_df.index, 0, plot_df[trend_col], 
                          where=plot_df[trend_col] < 0, color='red', alpha=0.5)
        ax_t.axhline(y=0, color='black', linewidth=0.5)
        ax_t.set_ylabel(f'{tf.capitalize()}\n(w={WEIGHTS[tf]})', fontsize=10)
        ax_t.set_ylim(-1.1, 1.1)
        ax_t.grid(True, alpha=0.3)
        if i == 0:
            ax_t.set_title('Trend Strength', fontsize=12, fontweight='bold')
        
        # Volatility (right column)
        ax_v = axes[i, 1]
        vol_col = f'volatility_score_{tf}'
        ax_v.fill_between(plot_df.index, 0, plot_df[vol_col], color=color, alpha=0.5)
        ax_v.plot(plot_df.index, plot_df[vol_col], color=color, linewidth=0.3)
        ax_v.set_ylim(0, 1.1)
        ax_v.grid(True, alpha=0.3)
        if i == 0:
            ax_v.set_title('Volatility Score', fontsize=12, fontweight='bold')
    
    axes[-1, 0].set_xlabel('Date', fontsize=12)
    axes[-1, 1].set_xlabel('Date', fontsize=12)
    
    plt.tight_layout()
    plt.savefig(save_path, dpi=200, bbox_inches='tight')
    plt.close()
    
    print(f"Detailed indicators chart saved to: {save_path}")


if __name__ == "__main__":
    import time
    
    db_path = "pred_cache_BTC_3-15-60-1440.db"
    
    print(f"Loading predictions from {db_path}...")
    df = load_predictions(db_path)
    print(f"Loaded {len(df)} predictions")
    print(f"Date range: {df.index[0]} to {df.index[-1]}")
    
    print("\nCalculating weighted indicators...")
    df = calculate_weighted_indicators(df)
    
    print(f"\nWeights used: {WEIGHTS}")
    
    timestamp_suffix = int(time.time() * 1000)
    
    # Main plot with weighted indicators
    plot_indicators(df, f"prediction_indicators_{timestamp_suffix}.png")
    
    # Detailed plot with individual timeframes
    plot_individual_timeframes(df, f"prediction_indicators_detailed_{timestamp_suffix}.png")
    
    print("\nDone!")
