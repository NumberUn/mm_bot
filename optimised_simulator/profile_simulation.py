"""
Profiling script to identify performance bottlenecks in simulation

Usage:
    python profile_simulation.py

This will:
1. Run a small simulation with profiling enabled
2. Generate a detailed performance report
3. Show the slowest functions/lines
"""

import cProfile
import pstats
import io
from pstats import SortKey
import pandas as pd
import time

def profile_simulation():
    """Profile the simulation to find bottlenecks"""
    
    # Import your simulation code
    from trade_simulator import simulate_market_making
    
    # Load a subset of data for quick profiling (e.g., 10k rows)
    print("Loading data for profiling...")
    # Adjust the path to your actual data file
    import glob
    csv_files = glob.glob("historical_*.csv")
    if not csv_files:
        print("ERROR: No historical CSV files found!")
        print("Please ensure you have historical data files in the current directory")
        return
    
    df = pd.read_csv(csv_files[0], nrows=10000)  # Only load 10k rows for quick profile
    if 'timestamp' in df.columns:
        df['timestamp'] = pd.to_datetime(df['timestamp'])
        df = df.set_index('timestamp')
    
    print(f"Loaded {len(df)} rows for profiling")
    
    # Create profiler
    profiler = cProfile.Profile()
    
    # Run simulation with profiling
    print("\nStarting profiled simulation...")
    start_time = time.time()
    
    profiler.enable()
    try:
        results = simulate_market_making(
            df,
            start_balance=10000,
            source_name="profile_test",
            lite_mode=True
        )
    except Exception as e:
        print(f"Error during simulation: {e}")
        import traceback
        traceback.print_exc()
    finally:
        profiler.disable()
    
    elapsed = time.time() - start_time
    print(f"\n✅ Simulation completed in {elapsed:.2f} seconds")
    
    # Print profiling results
    print("\n" + "="*80)
    print("PROFILING RESULTS - TOP 30 SLOWEST FUNCTIONS")
    print("="*80)
    
    s = io.StringIO()
    ps = pstats.Stats(profiler, stream=s)
    ps.strip_dirs()
    ps.sort_stats(SortKey.CUMULATIVE)
    ps.print_stats(30)  # Top 30 functions
    
    print(s.getvalue())
    
    # Save detailed stats to file
    with open('profile_results.txt', 'w') as f:
        ps = pstats.Stats(profiler, stream=f)
        ps.strip_dirs()
        ps.sort_stats(SortKey.CUMULATIVE)
        ps.print_stats()
    
    print("\n✅ Detailed profiling results saved to: profile_results.txt")
    
    # Analyze specific bottlenecks
    print("\n" + "="*80)
    print("ANALYSIS")
    print("="*80)
    
    s = io.StringIO()
    ps = pstats.Stats(profiler, stream=s)
    ps.strip_dirs()
    
    # Check for common bottlenecks
    print("\nLooking for common bottlenecks:")
    
    # Database queries
    ps.sort_stats(SortKey.CUMULATIVE)
    stats_dict = ps.stats
    
    db_time = 0
    df_time = 0
    sim_time = 0
    
    for func, data in stats_dict.items():
        func_name = func[2]
        cumtime = data[3]
        
        if 'sqlite' in str(func) or 'get_prediction' in func_name or 'get_indicators' in func_name:
            db_time += cumtime
        
        if 'iloc' in func_name or 'loc' in func_name or '_ixs' in func_name:
            df_time += cumtime
        
        if 'simulate_candle' in func_name:
            sim_time += cumtime
    
    print(f"\n📊 Time breakdown (approximate):")
    print(f"  Database queries: {db_time:.2f}s ({db_time/elapsed*100:.1f}%)")
    print(f"  DataFrame access: {df_time:.2f}s ({df_time/elapsed*100:.1f}%)")
    print(f"  simulate_candle(): {sim_time:.2f}s ({sim_time/elapsed*100:.1f}%)")
    
    print("\n💡 Optimization recommendations:")
    if db_time > elapsed * 0.2:
        print("  ⚠️  Database queries are slow (>20% of time)")
        print("     → Use batch loading (see trade_simulator_optimized.py)")
    
    if df_time > elapsed * 0.1:
        print("  ⚠️  DataFrame access is slow (>10% of time)")
        print("     → Use itertuples() or numpy arrays instead of iloc[]")
    
    if sim_time > elapsed * 0.5:
        print("  ⚠️  simulate_candle() is the main bottleneck (>50% of time)")
        print("     → Consider Cython optimization for this function")
        print("     → Profile check_asks/check_bids methods specifically")
    
    print("\n" + "="*80)
    print("Next steps:")
    print("  1. Review profile_results.txt for detailed breakdown")
    print("  2. Use trade_simulator_optimized.py for 10-50x speedup")
    print("  3. Compile Cython module for additional 5-20x speedup")
    print("="*80)


def line_profile_simulation():
    """
    Line-by-line profiling using line_profiler
    Requires: pip install line_profiler
    
    Run with: kernprof -l -v profile_simulation.py
    """
    try:
        from line_profiler import LineProfiler
    except ImportError:
        print("line_profiler not installed. Install with: pip install line_profiler")
        return
    
    from trade_simulator import run_simulation
    
    # Create profiler and add functions to profile
    lp = LineProfiler()
    lp.add_function(run_simulation)
    
    # TODO: Add more functions to profile
    # lp.add_function(simulator.simulate_candle)
    # lp.add_function(simulator.check_asks)
    
    print("Run with: kernprof -l -v profile_simulation.py")


if __name__ == "__main__":
    import sys
    
    if len(sys.argv) > 1 and sys.argv[1] == '--line':
        line_profile_simulation()
    else:
        profile_simulation()

