#!/usr/bin/env python3

import sys
import configparser
sys.path.append('.')

from market_extremes_calculator import MarketExtremesCalculator
from fetch_historical_data import DataFetcher
from clients.okx import OKXClient

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']

def test_extremes_calculation():
    """Test the market extremes calculator"""
    
    # Initialize OKX client and data fetcher
    client = OKXClient(config['OKX'], settings['COIN'])
    data_fetcher = DataFetcher(client)

    # Initialize extremes calculator
    extremes_calc = MarketExtremesCalculator(client)
    
    # Fetch and calculate extremes
    print("Fetching 1 year of historical data and calculating extremes...")
    extremes = extremes_calc.fetch_and_calculate_extremes("BTC")
    
    if extremes:
        print("\n=== TESTING NORMALIZATION ===")
        
        # Test ROC normalization (directional: -1 to 1)
        test_roc = 0.05  # 5% change
        normalized_roc = extremes_calc.normalize_value(test_roc, 'roc', 'weighted', 'directional')
        print(f"ROC {test_roc:.3f} -> Normalized (-1:1): {normalized_roc:.3f}")
        
        # Test momentum normalization (directional: -1 to 1)
        test_momentum = 100.0  # Price change of 100
        normalized_momentum = extremes_calc.normalize_value(test_momentum, 'momentum', 'weighted', 'directional')
        print(f"Momentum {test_momentum:.1f} -> Normalized (-1:1): {normalized_momentum:.3f}")
        
        # Test volume factor normalization (strength: 0 to 1)
        test_volume_factor = 2.0  # 3x normal volume (ratio=3, factor=2)
        normalized_volume = extremes_calc.normalize_value(test_volume_factor, 'volume_factor', 'weighted', 'strength')
        print(f"Volume Factor {test_volume_factor:.1f} -> Normalized (0:1): {normalized_volume:.3f}")
        
        print("\n=== TESTING DIFFERENT VALUES ===")
        # Test extreme values
        extreme_roc = 0.02  # Large 2% change
        norm_extreme_roc = extremes_calc.normalize_value(extreme_roc, 'roc', 'weighted', 'directional')
        print(f"Extreme ROC {extreme_roc:.3f} -> Normalized: {norm_extreme_roc:.3f}")
        
        small_roc = 0.001  # Small 0.1% change
        norm_small_roc = extremes_calc.normalize_value(small_roc, 'roc', 'weighted', 'directional')
        print(f"Small ROC {small_roc:.3f} -> Normalized: {norm_small_roc:.3f}")
        
        negative_momentum = -500.0  # Negative momentum
        norm_neg_momentum = extremes_calc.normalize_value(negative_momentum, 'momentum', 'weighted', 'directional')
        print(f"Negative Momentum {negative_momentum:.1f} -> Normalized: {norm_neg_momentum:.3f}")
        
        # Save extremes for future use
        extremes_calc.save_extremes_to_file()
        print("\nExtremes saved to market_extremes.json")
        
    else:
        print("ERROR: Could not calculate extremes")

if __name__ == "__main__":
    test_extremes_calculation()