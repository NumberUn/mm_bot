#!/usr/bin/env python3
"""
Test script for Adaptive Market Making System
Demonstrates the aggressive grid-based strategy with your current market conditions
"""

import pandas as pd
from prediction_module import PredictionResult, MarketRegime
from adaptive_market_making import AdaptiveMarketMaker

def create_test_prediction():
    """Create a test prediction based on your current market conditions"""
    
    # Your current market data
    price_targets = {
        'atr_upper': 117996.28,
        'atr_lower': 117523.52,
        'bb_upper': 118514.09,
        'bb_lower': 117741.75,
        'support': 117665.0,
        'resistance': 119119.7
    }
    
    # Your current prediction values
    prediction = PredictionResult(
        regime=MarketRegime.TRENDING_DOWN,
        volatility_score=0.5076,
        trend_strength=-0.4515,
        confidence=0.7277,
        recommended_action='increase_bids_spread',
        price_targets=price_targets,
        timestamp=pd.Timestamp('2025-07-28 17:18:00')
    )
    
    return prediction

def test_adaptive_market_making():
    """Test the adaptive market making system"""
    
    print("=== Adaptive Market Making System Test ===\n")
    
    # Create market maker with your parameters
    deposit_value = 10000  # $10,000 deposit
    leverage = 10  # 10x leverage
    market_maker = AdaptiveMarketMaker(
        deposit_value=deposit_value,
        leverage=leverage,
        max_risk_per_trade=0.02,  # 2% max risk
        grid_levels=10,  # 10 levels per side
        stop_buffer=0.001  # 0.1% buffer
    )
    
    # Get test prediction
    prediction = create_test_prediction()
    
    print(f"Market Conditions:")
    print(f"  Regime: {prediction.regime}")
    print(f"  Volatility Score: {prediction.volatility_score:.3f}")
    print(f"  Trend Strength: {prediction.trend_strength:.3f}")
    print(f"  Confidence: {prediction.confidence:.3f}")
    print(f"  Recommended Action: {prediction.recommended_action}")
    
    print(f"\nCapital Configuration:")
    print(f"  Deposit: ${deposit_value:,.2f}")
    print(f"  Leverage: {leverage}x")
    print(f"  Total Capital: ${market_maker.total_capital:,.2f}")
    print(f"  Max Position per Side: ${market_maker.max_position_per_side:,.2f}")
    
    # Get market making instructions
    instructions = market_maker.get_market_making_instructions(prediction)
    
    print(f"\n=== Grid Configuration ===")
    grid_config = instructions['grid_configuration']
    print(f"  Web Center: {grid_config.web_center:.2f}")
    print(f"  Web Width: {grid_config.web_width:.2f}")
    print(f"  Grid Spacing: {grid_config.grid_spacing:.2f}")
    print(f"  Total Exposure: ${grid_config.total_exposure:,.2f}")
    print(f"  Bid Levels: {len(grid_config.bid_levels)}")
    print(f"  Ask Levels: {len(grid_config.ask_levels)}")
    print(f"  Stop Loss Levels: {len(grid_config.stop_loss_levels)}")
    
    print(f"\n=== Bid Levels (TRENDING_DOWN - Bearish Bias) ===")
    for i, level in enumerate(grid_config.bid_levels[:5]):  # Show first 5
        print(f"  Level {i+1}: ${level.price:.2f} | Size: ${level.size:.2f}")
    print(f"  ... and {len(grid_config.bid_levels)-5} more levels")
    
    print(f"\n=== Ask Levels (TRENDING_DOWN - Tighter Ask) ===")
    for i, level in enumerate(grid_config.ask_levels[:5]):  # Show first 5
        print(f"  Level {i+1}: ${level.price:.2f} | Size: ${level.size:.2f}")
    print(f"  ... and {len(grid_config.ask_levels)-5} more levels")
    
    print(f"\n=== Stop Loss Levels ===")
    for level in grid_config.stop_loss_levels:
        side = "BID" if level.side == 'bid' else "ASK"
        print(f"  {side} Stop: ${level.price:.2f} | Size: ${level.size:.2f}")
    
    print(f"\n=== Dynamic Spreads ===")
    spreads = instructions['spreads']
    print(f"  Base Spread: {spreads['base_spread']:.2f}")
    print(f"  Volatility Multiplier: {spreads['volatility_multiplier']:.3f}")
    print(f"  Bid Spread: {spreads['bid_spread']:.2f}")
    print(f"  Ask Spread: {spreads['ask_spread']:.2f}")
    print(f"  Trend Asymmetry: {spreads['trend_asymmetry']:.3f}")
    
    print(f"\n=== Risk Assessment ===")
    risk = instructions['risk_assessment']
    print(f"  Risk Score: {risk['risk_score']:.3f}")
    print(f"  Risk Level: {risk['risk_level']}")
    print(f"  Exposure Ratio: {risk['exposure_ratio']:.3f}")
    print(f"  Max Potential Loss: ${risk['max_potential_loss']:.2f}")
    print(f"  Recommendation: {risk['recommendation']}")
    
    print(f"\n=== Strategy Summary ===")
    print(f"  🎯 Aggressive grid placement inside ATR range")
    print(f"  📊 Bearish bias for TRENDING_DOWN regime")
    print(f"  💰 Full capital utilization (${grid_config.total_exposure:,.2f})")
    print(f"  🛡️ Stop-loss protection at S/R levels")
    print(f"  📈 Dynamic spreads based on volatility & trend")
    print(f"  ⚠️ Risk level: {risk['risk_level']} ({risk['risk_score']:.1%})")

def test_different_regimes():
    """Test how the system adapts to different market regimes"""
    
    print("\n" + "="*60)
    print("REGIME COMPARISON TEST")
    print("="*60)
    
    # Create market maker
    market_maker = AdaptiveMarketMaker(
        deposit_value=10000,
        leverage=10,
        grid_levels=8
    )
    
    # Test different regimes
    regimes = [
        MarketRegime.TRENDING_DOWN,
        MarketRegime.TRENDING_UP,
        MarketRegime.VOLATILE,
        MarketRegime.FLAT
    ]
    
    base_price_targets = {
        'atr_upper': 118000,
        'atr_lower': 117500,
        'bb_upper': 118500,
        'bb_lower': 117500,
        'support': 117000,
        'resistance': 118500
    }
    
    for regime in regimes:
        print(f"\n--- {regime.value.upper()} REGIME ---")
        
        # Create prediction for this regime
        prediction = PredictionResult(
            regime=regime,
            volatility_score=0.5 if regime == MarketRegime.VOLATILE else 0.3,
            trend_strength=-0.4 if regime == MarketRegime.TRENDING_DOWN else 0.4 if regime == MarketRegime.TRENDING_UP else 0.1,
            confidence=0.7,
            recommended_action='test',
            price_targets=base_price_targets,
            timestamp=pd.Timestamp.now()
        )
        
        # Get instructions
        instructions = market_maker.get_market_making_instructions(prediction)
        grid_config = instructions['grid_configuration']
        spreads = instructions['spreads']
        risk = instructions['risk_assessment']
        
        print(f"  Web Width: {grid_config.web_width:.0f} points")
        print(f"  Grid Spacing: {grid_config.grid_spacing:.1f} points")
        print(f"  Bid Spread: {spreads['bid_spread']:.1f} points")
        print(f"  Ask Spread: {spreads['ask_spread']:.1f} points")
        print(f"  Risk Level: {risk['risk_level']}")
        print(f"  Strategy: {instructions['recommended_action']}")

if __name__ == "__main__":
    test_adaptive_market_making()
    test_different_regimes() 