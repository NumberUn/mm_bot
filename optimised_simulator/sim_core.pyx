# cython: language_level=3
# cython: boundscheck=False
# cython: wraparound=False
# cython: cdivision=True
"""
Cython-optimized core simulation functions
Compile with: python setup_sim_core.py build_ext --inplace

Expected speedup: 5-20x for tight loops
"""

import numpy as np
cimport numpy as np
cimport cython
from libc.math cimport fabs

ctypedef np.float64_t DTYPE_t
ctypedef np.int64_t INT_t

@cython.boundscheck(False)
@cython.wraparound(False)
def process_candle_batch_c(
    double[:] opens,
    double[:] highs,
    double[:] lows,
    double[:] closes,
    long[:] timestamps_ms,
    object predictions_map,
    object indicators_map,
    int lookback_size
):
    """
    Process candles in batch with minimal Python overhead
    
    Returns lists of (index, candle_data, prediction, indicators) tuples
    for valid candles that should be simulated.
    """
    cdef int n = opens.shape[0]
    cdef int i
    cdef long ts_ms
    cdef list valid_candles = []
    
    for i in range(lookback_size, n):
        ts_ms = timestamps_ms[i]
        
        # Fast dictionary lookup
        prediction = predictions_map.get(ts_ms)
        if prediction is None:
            continue
        
        indicators = indicators_map.get(ts_ms)
        
        # Pack candle data as tuple for fast access
        candle_data = (
            i,  # index
            opens[i],
            highs[i],
            lows[i],
            closes[i],
            ts_ms
        )
        
        valid_candles.append((candle_data, prediction, indicators))
    
    return valid_candles


@cython.boundscheck(False)
@cython.wraparound(False)
def check_order_triggers_c(
    double[:] prices,  # Array of prices to check (open, high, low, close)
    double[:] order_prices,  # Array of order trigger prices
    int[:] order_sides,  # 1 for bid, -1 for ask
    double[:] order_sizes,
    int price_direction  # 1 for increasing, -1 for decreasing
):
    """
    Fast C-level order execution check
    
    Returns list of (order_index, execution_price) tuples for triggered orders
    """
    cdef int n_prices = prices.shape[0]
    cdef int n_orders = order_prices.shape[0]
    cdef int i, j
    cdef double price, order_price
    cdef int side
    cdef list triggered = []
    
    for i in range(n_prices):
        price = prices[i]
        
        for j in range(n_orders):
            order_price = order_prices[j]
            side = order_sides[j]
            
            # Check if order is triggered
            # Bid orders trigger when price <= order_price
            # Ask orders trigger when price >= order_price
            if side == 1 and price <= order_price:
                triggered.append((j, price, order_sizes[j]))
            elif side == -1 and price >= order_price:
                triggered.append((j, price, order_sizes[j]))
    
    return triggered


@cython.boundscheck(False)
@cython.wraparound(False)
def calculate_position_pnl_c(
    double position_size,
    double avg_entry_price,
    double current_price,
    double fee_rate
):
    """Fast PnL calculation in C"""
    cdef double pnl = 0.0
    cdef double entry_cost, exit_value
    
    if fabs(position_size) < 1e-10:
        return 0.0
    
    entry_cost = fabs(position_size) * avg_entry_price
    exit_value = fabs(position_size) * current_price
    
    if position_size > 0:  # Long
        pnl = exit_value - entry_cost
    else:  # Short
        pnl = entry_cost - exit_value
    
    # Subtract fees
    pnl -= (entry_cost + exit_value) * fee_rate
    
    return pnl


@cython.boundscheck(False)
@cython.wraparound(False)
def fast_indicator_update_c(
    double[:] prices,
    int window,
    double[:] out_sma,
    double[:] out_std
):
    """
    Fast rolling SMA and STD calculation in C
    Used for Bollinger Bands and other indicators
    """
    cdef int n = prices.shape[0]
    cdef int i, j
    cdef double sum_val, sum_sq, mean, std
    cdef int count
    
    for i in range(window - 1, n):
        sum_val = 0.0
        sum_sq = 0.0
        count = 0
        
        # Calculate rolling mean and std
        for j in range(i - window + 1, i + 1):
            sum_val += prices[j]
            sum_sq += prices[j] * prices[j]
            count += 1
        
        mean = sum_val / count
        std = ((sum_sq / count) - (mean * mean)) ** 0.5
        
        out_sma[i] = mean
        out_std[i] = std


@cython.boundscheck(False)
@cython.wraparound(False) 
def optimize_order_web_placement_c(
    double current_price,
    double volatility,
    double trend_strength,
    int max_orders,
    double balance,
    double position_size
):
    """
    Fast order web calculation in C
    Returns arrays of bid/ask prices and sizes
    """
    cdef double base_spread = volatility * 0.01
    cdef double trend_adjustment = trend_strength * 0.005
    cdef int i
    cdef list bid_prices = []
    cdef list ask_prices = []
    cdef list bid_sizes = []
    cdef list ask_sizes = []
    cdef double price, size
    
    # Calculate order levels
    for i in range(max_orders):
        # Bid orders (below current price)
        price = current_price * (1.0 - base_spread * (i + 1) - trend_adjustment)
        size = balance * 0.01 / price  # 1% of balance per order
        bid_prices.append(price)
        bid_sizes.append(size)
        
        # Ask orders (above current price)
        price = current_price * (1.0 + base_spread * (i + 1) + trend_adjustment)
        size = balance * 0.01 / price
        ask_prices.append(price)
        ask_sizes.append(size)
    
    return bid_prices, ask_prices, bid_sizes, ask_sizes

