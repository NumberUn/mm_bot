# 🚀 Simulation Performance Optimization Guide

## Problem
Original simulation takes **5 hours** - too slow for iterative testing and optimization.

## Root Causes

### 1. **Database Query Bottleneck** (CRITICAL)
- **Current**: 2 individual SQLite queries per candle
- **Problem**: For 100k candles = 200k+ queries
- **Fix**: Batch load all predictions/indicators at once
- **Expected Speedup**: **10-50x**

### 2. **DataFrame `.iloc[]` Access** (CRITICAL)
- **Current**: `historical_data.iloc[i]` in loop
- **Problem**: O(n) complexity per access in pandas
- **Fix**: Use `itertuples()` or numpy arrays
- **Expected Speedup**: **5-20x**

### 3. **Object Creation Overhead**
- **Current**: Creating new `Candle` objects every iteration
- **Problem**: Python object creation is slow
- **Fix**: Minimize allocations, reuse objects
- **Expected Speedup**: **2-5x**

### 4. **Method Call Overhead**
- **Current**: Multiple Python function calls per candle
- **Problem**: Function call overhead in hot loops
- **Fix**: Cython/C extension for hot loops
- **Expected Speedup**: **5-20x**

---

## 🎯 Quick Start - Get 10-50x Speedup in 5 Minutes

### Option 1: Use Optimized Python Version (Easiest)

**Replace your `run_simulation()` call with the optimized version:**

```python
# In trade_simulator.py, replace:
from trade_simulator import run_simulation

# With:
from trade_simulator_optimized import run_simulation_optimized as run_simulation

# Or for maximum speed:
from trade_simulator_optimized import run_simulation_numpy as run_simulation
```

**That's it!** No other changes needed.

**Expected Results:**
- 5 hours → **30-60 minutes** (5-10x faster)
- No code changes to simulator class
- Uses batch DB loading + fast iteration

---

### Option 2: Compile Cython Module (Best Performance)

**Additional 5-20x speedup on top of Option 1**

```bash
# Install Cython
pip install cython

# Compile the module
python setup_sim_core.py build_ext --inplace

# This creates sim_core.so (or .pyd on Windows)
```

**Use in your code:**
```python
import sim_core

# Use optimized functions in hot loops
# (see trade_simulator_optimized.py for integration examples)
```

**Expected Results:**
- 5 hours → **6-15 minutes** (20-50x faster)
- Requires compilation step
- Maximum performance

---

## 📊 Performance Comparison

| Method | Time | Speedup | Complexity |
|--------|------|---------|------------|
| Original | 5 hours | 1x | - |
| Optimized Python | 30-60 min | 5-10x | ⭐ Easy |
| + itertuples | 15-30 min | 10-20x | ⭐ Easy |
| + numpy arrays | 10-20 min | 15-30x | ⭐⭐ Medium |
| + Cython module | 6-15 min | 20-50x | ⭐⭐⭐ Advanced |

---

## 🔍 Step-by-Step Implementation

### Step 1: Profile First (5 minutes)

**Find the actual bottlenecks:**

```bash
python profile_simulation.py
```

This will:
1. Run a small simulation with profiling
2. Generate detailed performance report
3. Show the slowest functions
4. Provide specific optimization recommendations

**Review the output** - it will tell you:
- % of time spent in DB queries
- % of time in DataFrame operations
- % of time in simulate_candle()

### Step 2: Apply Batch Loading (10 minutes)

**The single biggest optimization - eliminates 200k+ queries**

```python
# Add to your run_simulation function:
from trade_simulator_optimized import batch_load_predictions_and_indicators

# Before the loop:
timestamps_ms = (historical_data.index.values.astype('datetime64[ms]')
                 .astype('int64'))

predictions_map, indicators_map = batch_load_predictions_and_indicators(
    cache_db_path, timestamps_ms
)

# In the loop (replace DB queries):
# OLD:
# prediction = cache_db.get_prediction_by_ts(ts_ms, conn)
# ind = cache_db.get_indicators_by_ts(ts_ms, conn)

# NEW:
prediction = predictions_map.get(ts_ms)
ind = indicators_map.get(ts_ms)
```

**Expected speedup: 10-20x** ✅

### Step 3: Fix DataFrame Iteration (5 minutes)

**Replace `.iloc[]` with fast iteration:**

```python
# OLD (slow):
for i in range(total_rows):
    row = historical_data.iloc[i]
    open_val = float(row['open'])
    # ...

# NEW (fast):
for i, row in enumerate(historical_data.itertuples(index=True)):
    open_val = float(row.open)  # Direct attribute access
    # ...

# FASTEST (numpy):
opens = historical_data['open'].values  # Get numpy array once
for i in range(total_rows):
    open_val = float(opens[i])  # Direct array access
```

**Expected additional speedup: 5-10x** ✅

### Step 4: (Optional) Compile Cython (15 minutes)

**For maximum performance:**

```bash
# Install dependencies
pip install cython numpy

# Compile
python setup_sim_core.py build_ext --inplace

# Verify
python -c "import sim_core; print('Success!')"
```

**Use optimized functions:**
```python
import sim_core

# Example: Fast order checking
triggered = sim_core.check_order_triggers_c(
    prices=np.array([candle.open, candle.high, candle.low, candle.close]),
    order_prices=np.array([o.price for o in orders]),
    order_sides=np.array([1 if o.side == 'bid' else -1 for o in orders]),
    order_sizes=np.array([o.size for o in orders]),
    price_direction=1
)
```

**Expected additional speedup: 2-5x** ✅

---

## 🧪 Testing & Verification

### Verify Correctness

```python
# Run both versions and compare results
from trade_simulator import run_simulation as run_sim_original
from trade_simulator_optimized import run_simulation_optimized as run_sim_opt

# Test on same data
results_original = run_sim_original(...)
results_optimized = run_sim_opt(...)

# Compare
assert abs(results_original.final_balance - results_optimized.final_balance) < 0.01
print("✅ Results match!")
```

### Benchmark Performance

```python
import time

# Original
start = time.time()
results1 = run_simulation(simulator, df, ...)
time_original = time.time() - start

# Optimized
start = time.time()
results2 = run_simulation_optimized(simulator, df, ...)
time_optimized = time.time() - start

speedup = time_original / time_optimized
print(f"🚀 Speedup: {speedup:.1f}x")
print(f"⏱️  Original: {time_original/60:.1f} minutes")
print(f"⏱️  Optimized: {time_optimized/60:.1f} minutes")
```

---

## 🎯 Expected Results Summary

**Starting Point:**
- 5 hours (300 minutes) for full simulation
- Iterating is painful

**After Optimization:**

| Optimization Level | Time | Use Case |
|-------------------|------|----------|
| Batch DB Loading | 30-60 min | Quick wins, easy to implement |
| + Fast Iteration | 15-30 min | Standard approach |
| + Numpy Arrays | 10-20 min | Production use |
| + Cython Module | 6-15 min | Maximum performance |

**Iteration becomes practical:**
- Can now run 4-8 simulations per hour
- Test different parameters quickly
- Rapid strategy development

---

## 🔧 Troubleshooting

### "ImportError: No module named sim_core"
→ Cython module not compiled. Run: `python setup_sim_core.py build_ext --inplace`

### "Results don't match between versions"
→ Check for rounding differences or missing edge cases
→ Use `assert abs(diff) < 0.01` for floating point comparison

### "Still too slow"
→ Run profiler: `python profile_simulation.py`
→ Check if `simulate_candle()` is the bottleneck
→ Consider optimizing `check_asks()`/`check_bids()` methods

### "Memory error with numpy arrays"
→ Use chunking: process data in batches
→ Or stick with itertuples() version

---

## 📈 Advanced Optimizations

### 1. Parallel Processing

```python
from multiprocessing import Pool
import numpy as np

def process_chunk(args):
    """Process a chunk of candles in parallel"""
    chunk_data, predictions, indicators = args
    # ... process chunk ...
    return results

# Split data into chunks
n_cores = 8
chunks = np.array_split(historical_data, n_cores)

# Process in parallel
with Pool(n_cores) as pool:
    results = pool.map(process_chunk, chunks)
```

**Expected speedup: 4-8x** (on 8+ core CPU)

### 2. JIT Compilation (Numba)

```python
from numba import jit

@jit(nopython=True)
def fast_pnl_calculation(position, entry_price, exit_price):
    """Ultra-fast PnL calculation"""
    return position * (exit_price - entry_price)
```

**Expected speedup: 10-100x** for numeric operations

### 3. GPU Acceleration (for huge datasets)

```python
import cupy as cp  # CUDA arrays

# Move data to GPU
prices_gpu = cp.array(historical_data['close'].values)

# Process on GPU
# ...
```

**Expected speedup: 10-100x** (if you have GPU)

---

## 📝 Checklist

- [ ] Run profiler to identify bottlenecks
- [ ] Implement batch DB loading
- [ ] Replace `.iloc[]` with `itertuples()` or numpy
- [ ] Test correctness vs original version
- [ ] Benchmark speedup
- [ ] (Optional) Compile Cython module
- [ ] (Optional) Profile again to find next bottleneck
- [ ] (Optional) Implement parallel processing

---

## 🎓 Learning Resources

- [Pandas Performance Tips](https://pandas.pydata.org/docs/user_guide/enhancingperf.html)
- [Cython Documentation](https://cython.readthedocs.io/)
- [Python Profiling Guide](https://docs.python.org/3/library/profile.html)
- [NumPy Performance](https://numpy.org/doc/stable/user/performance.html)

---

## 💡 Pro Tips

1. **Always profile first** - don't optimize blindly
2. **Start with easy wins** - batch loading gives 10x speedup with minimal code changes
3. **Verify correctness** - ensure optimized version gives same results
4. **Measure everything** - use timers to verify actual speedup
5. **Optimize hot loops** - 90% of time is spent in 10% of code

---

## 🆘 Need Help?

If optimizations don't work or you need help:
1. Run `python profile_simulation.py` and share the output
2. Check `profile_results.txt` for detailed breakdown
3. Review the "Time breakdown" section to see where time is spent

---

**Ready to get started? Run the profiler first:**

```bash
python profile_simulation.py
```

Then apply optimizations based on the results! 🚀

