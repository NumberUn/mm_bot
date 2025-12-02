"""
Quick benchmark to compare original vs optimized simulation performance

Usage:
    python benchmark_simulation.py
"""

import time
import pandas as pd
import glob
from trade_simulator import simulate_market_making

def benchmark_simulation(test_size: int = 10000):
    """
    Compare performance of original vs optimized simulation
    
    Args:
        test_size: Number of candles to test with (default 10k for quick test)
    """
    print("="*80)
    print("🏁 SIMULATION PERFORMANCE BENCHMARK")
    print("="*80)
    
    # Load data
    print(f"\n📁 Loading test data ({test_size} candles)...")
    csv_files = glob.glob("historical_*.csv")
    
    if not csv_files:
        print("❌ ERROR: No historical CSV files found!")
        print("   Please ensure you have historical data files (historical_*.csv)")
        return
    
    # Load data
    df = pd.read_csv(csv_files[0], nrows=test_size)
    if 'timestamp' in df.columns:
        df['timestamp'] = pd.to_datetime(df['timestamp'])
        df = df.set_index('timestamp')
    
    print(f"✅ Loaded {len(df)} candles from {csv_files[0]}")
    
    # Benchmark original version
    print("\n" + "-"*80)
    print("🐌 Testing ORIGINAL version...")
    print("-"*80)
    
    start = time.time()
    try:
        results_original = simulate_market_making(
            df.copy(),
            start_balance=10000,
            source_name="benchmark_original",
            lite_mode=True
        )
        time_original = time.time() - start
        print(f"✅ Original completed in {time_original:.2f} seconds")
        print(f"   Final balance: ${results_original.final_balance:,.2f}")
    except Exception as e:
        print(f"❌ Original version failed: {e}")
        time_original = None
        results_original = None
    
    # Benchmark optimized version
    print("\n" + "-"*80)
    print("🚀 Testing OPTIMIZED version...")
    print("-"*80)
    
    # Check if optimized module exists
    try:
        from trade_simulator_optimized import run_simulation_numpy
        optimized_available = True
    except ImportError:
        optimized_available = False
        print("⚠️  Optimized module not available")
        print("   File 'trade_simulator_optimized.py' should exist in current directory")
    
    if optimized_available:
        # Run optimized version
        # Note: We need to set up the simulator manually for this test
        from trade_simulator import (
            MarketMakingSimulator, PredictionCacheDB, 
            get_minimal_indicators_windows, OrderWebCounter
        )
        from config import config
        
        # Setup cache DB
        cache_db_path = f"sim_cache_benchmark.db"
        cache_db = PredictionCacheDB(cache_db_path)
        
        # Create simulator
        order_web_counter = OrderWebCounter(None, algo_mode=True)
        simulator = MarketMakingSimulator(
            start_balance=10000,
            algo_mode=True,
            lite_mode=True,
            order_web_counter=order_web_counter
        )
        
        timeframe = int(config['SETTINGS'].get('TIMEFRAME', 3))
        sec_mult = int(config['SETTINGS'].get('SEC_CANDLE_MULTIPLIER', 40))
        lookback_size, _ = get_minimal_indicators_windows(timeframe, sec_mult)
        
        start = time.time()
        try:
            from trade_simulator_optimized import run_simulation_numpy
            results_optimized = run_simulation_numpy(
                simulator,
                df.copy(),
                len(df),
                lookback_size,
                cache_db_path,
                cache_db
            )
            time_optimized = time.time() - start
            print(f"✅ Optimized completed in {time_optimized:.2f} seconds")
            print(f"   Final balance: ${results_optimized.final_balance:,.2f}")
        except Exception as e:
            print(f"❌ Optimized version failed: {e}")
            import traceback
            traceback.print_exc()
            time_optimized = None
            results_optimized = None
    else:
        time_optimized = None
        results_optimized = None
    
    # Results comparison
    print("\n" + "="*80)
    print("📊 BENCHMARK RESULTS")
    print("="*80)
    
    if time_original and time_optimized:
        speedup = time_original / time_optimized
        time_saved = time_original - time_optimized
        
        print(f"\n⏱️  Original:  {time_original:>8.2f} seconds")
        print(f"⏱️  Optimized: {time_optimized:>8.2f} seconds")
        print(f"🚀 Speedup:   {speedup:>8.1f}x")
        print(f"⏳ Time saved: {time_saved:>8.2f} seconds")
        
        # Extrapolate to full dataset
        if time_original > 0:
            # Estimate for full 5-hour simulation
            original_full_hours = 5.0
            optimized_full_hours = original_full_hours / speedup
            time_saved_hours = original_full_hours - optimized_full_hours
            
            print(f"\n📈 EXTRAPOLATED TO FULL DATASET:")
            print(f"   Original:  {original_full_hours:.1f} hours")
            print(f"   Optimized: {optimized_full_hours:.1f} hours ({optimized_full_hours*60:.0f} minutes)")
            print(f"   Time saved: {time_saved_hours:.1f} hours ({time_saved_hours*60:.0f} minutes)")
        
        # Verify correctness
        if results_original and results_optimized:
            balance_diff = abs(results_original.final_balance - results_optimized.final_balance)
            if balance_diff < 1.0:  # Within $1
                print(f"\n✅ VERIFICATION: Results match! (diff: ${balance_diff:.2f})")
            else:
                print(f"\n⚠️  WARNING: Results differ by ${balance_diff:.2f}")
                print(f"   Original:  ${results_original.final_balance:,.2f}")
                print(f"   Optimized: ${results_optimized.final_balance:,.2f}")
    
    elif time_original:
        print(f"\n⏱️  Original: {time_original:.2f} seconds")
        print("⚠️  Optimized version not tested")
    
    else:
        print("\n❌ Benchmark failed - check errors above")
    
    print("\n" + "="*80)
    print("💡 RECOMMENDATIONS")
    print("="*80)
    
    if not optimized_available:
        print("\n1. ⚠️  Install optimized module:")
        print("   - Files should already exist: trade_simulator_optimized.py")
        print("   - No installation needed, just ensure the file is present")
    
    if time_optimized and time_optimized > 60:
        print("\n2. 🔧 Further optimization available:")
        print("   - Compile Cython module for additional 5-20x speedup")
        print("   - Run: python setup_sim_core.py build_ext --inplace")
    
    print("\n3. 📖 Read OPTIMIZATION_GUIDE.md for detailed instructions")
    
    print("\n" + "="*80)
    print("✅ Benchmark complete!")
    print("="*80)


if __name__ == "__main__":
    import sys
    
    # Allow custom test size from command line
    test_size = 10000
    if len(sys.argv) > 1:
        try:
            test_size = int(sys.argv[1])
            print(f"Using custom test size: {test_size} candles")
        except ValueError:
            print(f"Invalid test size, using default: {test_size}")
    
    benchmark_simulation(test_size)

