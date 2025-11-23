#include "prediction_module.h"

#include <math.h>
#include <float.h>
#include <stdlib.h>
#include <string.h>

#ifndef NAN
#define NAN (0.0 / 0.0)
#endif

typedef enum {
    SERIES_TIMESTAMP = 0,
    SERIES_OPEN,
    SERIES_HIGH,
    SERIES_LOW,
    SERIES_CLOSE,
    SERIES_VOLUME,
    SERIES_VOLUME_COIN,
    SERIES_VOLUME_USD,
    SERIES_SMA_SHORT,
    SERIES_SMA_MEDIUM,
    SERIES_SMA_LONG,
    SERIES_EMA_SHORT,
    SERIES_EMA_MEDIUM,
    SERIES_EMA_LONG,
    SERIES_MACD,
    SERIES_MACD_SIGNAL,
    SERIES_MACD_HISTOGRAM,
    SERIES_RSI_SHORT,
    SERIES_RSI_MEDIUM,
    SERIES_RSI_LONG,
    SERIES_BB_MIDDLE_SHORT,
    SERIES_BB_UPPER_SHORT,
    SERIES_BB_LOWER_SHORT,
    SERIES_BB_WIDTH_SHORT,
    SERIES_BB_MIDDLE_MEDIUM,
    SERIES_BB_UPPER_MEDIUM,
    SERIES_BB_LOWER_MEDIUM,
    SERIES_BB_WIDTH_MEDIUM,
    SERIES_BB_MIDDLE_LONG,
    SERIES_BB_UPPER_LONG,
    SERIES_BB_LOWER_LONG,
    SERIES_BB_WIDTH_LONG,
    SERIES_ATR_SHORT,
    SERIES_ATR_MEDIUM,
    SERIES_ATR_LONG,
    SERIES_VOLUME_SMA_SHORT,
    SERIES_VOLUME_SMA_MEDIUM,
    SERIES_VOLUME_SMA_LONG,
    SERIES_VOLUME_RATIO_SHORT,
    SERIES_VOLUME_RATIO_MEDIUM,
    SERIES_VOLUME_RATIO_LONG,
    SERIES_MOMENTUM_SHORT,
    SERIES_MOMENTUM_MEDIUM,
    SERIES_MOMENTUM_LONG,
    SERIES_ROC_SHORT,
    SERIES_ROC_MEDIUM,
    SERIES_ROC_LONG,
    SERIES_SUPPORT_SHORT,
    SERIES_SUPPORT_MEDIUM,
    SERIES_SUPPORT_LONG,
    SERIES_RESISTANCE_SHORT,
    SERIES_RESISTANCE_MEDIUM,
    SERIES_RESISTANCE_LONG,
    SERIES_COUNT
} PM_SeriesIndex;

struct PM_Module {
    PM_ModuleConfig cfg;
    size_t capacity;
    size_t size;
    int updates_since_trim;
    double *series[SERIES_COUNT];
    double ema_short_num;
    double ema_short_den;
    double ema_medium_num;
    double ema_medium_den;
    double ema_long_num;
    double ema_long_den;
    double macd_signal_num;
    double macd_signal_den;
    PM_TrendComponents last_components;
};

static double *pm_alloc_series(size_t capacity) {
    double *data = (double *)calloc(capacity, sizeof(double));
    if (!data) {
        return NULL;
    }
    for (size_t i = 0; i < capacity; ++i) {
        data[i] = NAN;
    }
    return data;
}

static void pm_free_series(double **series, size_t count) {
    if (!series) {
        return;
    }
    for (size_t i = 0; i < count; ++i) {
        free(series[i]);
        series[i] = NULL;
    }
}

static void pm_shift_left(PM_Module *module) {
    if (!module || module->size == 0) {
        return;
    }
    size_t n = module->size;
    if (n <= 1) {
        for (size_t i = 0; i < SERIES_COUNT; ++i) {
            if (module->series[i]) {
                module->series[i][0] = NAN;
            }
        }
        module->size = 0;
        // Reset all EMA states
        module->ema_short_num = NAN;
        module->ema_short_den = NAN;
        module->ema_medium_num = NAN;
        module->ema_medium_den = NAN;
        module->ema_long_num = NAN;
        module->ema_long_den = NAN;
        module->macd_signal_num = NAN;
        module->macd_signal_den = NAN;
        return;
    }
    size_t bytes = (n - 1) * sizeof(double);
    for (size_t i = 0; i < SERIES_COUNT; ++i) {
        double *arr = module->series[i];
        if (arr) {
            memmove(arr, arr + 1, bytes);
            arr[n - 1] = NAN;
        }
    }
    module->size = n - 1;
    
    // Restore EMA state variables from the stored EMA values after shift
    // This is critical: the state variables must match the actual data after shifting
    size_t last_idx = module->size - 1;
    if (last_idx > 0) {
        /* 
           CRITICAL FIX: Do NOT restore EMA state from array values here!
           The EMA state (num/den accumulators) stored in the module struct is already
           correct and corresponds to the *latest* processed candle (which is now at
           position `size-1` before shift, or effectively the "prev" state for the next new candle).
           
           Shifting the history buffer (series arrays) moves the past data window,
           but the recursive EMA state is a summary of ALL past data and does not
           change just because we discard the oldest point from the view buffer.
           
           Calling pm_restore_ema_state here was incorrectly resetting the high-precision
           accumulators to an approximation, destroying the `adjust=True` denominator.
        */
        
        // pm_restore_ema_state calls removed to preserve persistent state.
        
    } else {
        // Reset all EMA states if no data left
        module->ema_short_num = NAN;
        module->ema_short_den = NAN;
        module->ema_medium_num = NAN;
        module->ema_medium_den = NAN;
        module->ema_long_num = NAN;
        module->ema_long_den = NAN;
        module->macd_signal_num = NAN;
        module->macd_signal_den = NAN;
    }
}

static inline size_t pm_min_size(size_t a, size_t b) {
    return (a < b) ? a : b;
}

static double pm_compute_sma(const double *data, size_t size, int window) {
    if (!data || size == 0) {
        return NAN;
    }
    size_t count = (size_t)window < size ? (size_t)window : size;
    double sum = 0.0;
    size_t start = size - count;
    for (size_t i = start; i < size; ++i) {
        sum += data[i];
    }
    return count > 0 ? sum / (double)count : NAN;
}

static double pm_compute_std_sample(const double *data, size_t size) {
    if (!data || size < 2) {
        return 0.0;
    }
    // Use two-pass algorithm for better numerical stability
    double sum = 0.0;
    for (size_t i = 0; i < size; ++i) {
        sum += data[i];
    }
    double mean = sum / (double)size;
    
    double sum_sq_diff = 0.0;
    for (size_t i = 0; i < size; ++i) {
        double diff = data[i] - mean;
        sum_sq_diff += diff * diff;
    }
    
    double variance = sum_sq_diff / (double)(size - 1);
    if (variance < 0.0) {
        variance = 0.0;
    }
    return sqrt(variance);
}

static double pm_compute_ema(const double *input, double *output, size_t idx, int span,
                             double *num_state, double *den_state) {
    double alpha = 2.0 / (span + 1.0);
    double current = input[idx];
    
    if (idx == 0 || !isfinite(*num_state) || !isfinite(*den_state)) {
        *num_state = current;
        *den_state = 1.0;
        output[idx] = current;
        return current;
    }
    
    double factor = 1.0 - alpha;
    double num = current + factor * (*num_state);
    double den = 1.0 + factor * (*den_state);
    
    *num_state = num;
    *den_state = den;
    
    double value = den != 0.0 ? (num / den) : current;
    output[idx] = value;
    return value;
}

static double pm_compute_rsi(const double *close, size_t size, int window) {
    if (!close || size < 2) {
        return NAN;
    }
    // Ensure we match Python's rolling behavior exactly
    // Python: rolling(window).mean() includes the current value and window-1 previous values
    // For RSI, we calculate gains/losses on diffs.
    // If we have N prices, we have N-1 diffs.
    // We need at least 'window' diffs to calculate the first RSI value properly?
    // Actually, Python's implementation uses rolling mean of gains/losses.
    
    // Calculate gains/losses over the last 'window' periods
    size_t count = pm_min_size((size_t)window, size - 1);
    
    double gain_sum = 0.0;
    double loss_sum = 0.0;
    size_t actual = 0;
    
    for (size_t i = 0; i < count; ++i) {
        // i corresponds to the diff index backwards from the end
        // diff[end] = close[size-1] - close[size-2]
        size_t curr_idx = size - 1 - i;
        size_t prev_idx = curr_idx - 1;
        
        double delta = close[curr_idx] - close[prev_idx];
        if (delta > 0) {
            gain_sum += delta;
        } else if (delta < 0) {
            loss_sum -= delta; // loss is positive magnitude
        }
        actual++;
    }

    if (actual == 0) {
        return 50.0;
    }
    
    double avg_gain = gain_sum / (double)actual;
    double avg_loss = loss_sum / (double)actual;
    
    if (avg_loss == 0.0) {
        return (avg_gain > 0.0) ? 100.0 : 50.0;
    }
    if (avg_gain == 0.0) {
        return 0.0;
    }
    double rs = avg_gain / avg_loss;
    return 100.0 - (100.0 / (1.0 + rs));
}

static void pm_compute_bollinger(const double *close, size_t size, int window,
                                 double *middle, double *upper, double *lower, double *width) {
    if (!close || size == 0) {
        *middle = NAN;
        *upper = NAN;
        *lower = NAN;
        *width = NAN;
        return;
    }
    size_t count = pm_min_size((size_t)window, size);
    size_t start = size - count;
    double sum = 0.0;
    for (size_t i = start; i < size; ++i) {
        sum += close[i];
    }
    double mean = (count > 0) ? (sum / (double)count) : NAN;
    double variance = 0.0;
    if (count > 1 && !isnan(mean)) {
        double accum = 0.0;
        for (size_t i = start; i < size; ++i) {
            double diff = close[i] - mean;
            accum += diff * diff;
        }
        variance = accum / (double)(count - 1);
        if (variance < 0.0) {
            variance = 0.0;
        }
    }
    double std_dev = sqrt(variance);
    double upper_val = mean + 2.0 * std_dev;
    double lower_val = mean - 2.0 * std_dev;
    double width_val = (!isnan(mean) && fabs(mean) > 1e-12) ? (upper_val - lower_val) / mean : NAN;
    *middle = mean;
    *upper = upper_val;
    *lower = lower_val;
    *width = width_val;
}

static double pm_compute_atr(const PM_Module *module, size_t idx, int window) {
    if (!module || idx == 0) {
        return NAN;
    }
    const double *high = module->series[SERIES_HIGH];
    const double *low = module->series[SERIES_LOW];
    const double *close = module->series[SERIES_CLOSE];
    size_t size = idx + 1;
    size_t slice_len = pm_min_size((size_t)(window + 1), size);
    size_t start = size - slice_len;
    if (slice_len == 0) {
        return NAN;
    }
    double *tr_values = (double *)malloc(sizeof(double) * slice_len);
    if (!tr_values) {
        return NAN;
    }
    size_t tr_count = 0;
    for (size_t i = start; i < size; ++i) {
        double high_low = high[i] - low[i];
        double prev_close = (i == 0) ? close[i] : close[i - 1];
        double high_close = fabs(high[i] - prev_close);
        double low_close = fabs(low[i] - prev_close);
        double tr = high_low;
        if (high_close > tr) {
            tr = high_close;
        }
        if (low_close > tr) {
            tr = low_close;
        }
        tr_values[tr_count++] = tr;
    }
    size_t window_count = pm_min_size((size_t)window, tr_count);
    double sum = 0.0;
    for (size_t i = tr_count - window_count; i < tr_count; ++i) {
        sum += tr_values[i];
    }
    free(tr_values);
    return (window_count > 0) ? (sum / (double)window_count) : NAN;
}

static double pm_compute_volume_sma(const double *volume_usd, size_t size, int window) {
    return pm_compute_sma(volume_usd, size, window);
}

static double pm_compute_momentum(const double *close, size_t size, int window, double *roc_out) {
    if (!close || size == 0 || window <= 0) {
        if (roc_out) {
            *roc_out = NAN;
        }
        return NAN;
    }
    if (size <= (size_t)window) {
        if (roc_out) {
            *roc_out = NAN;
        }
        return NAN;
    }
    double past_price = close[size - window - 1];
    double latest = close[size - 1];
    if (isnan(past_price)) {
        if (roc_out) {
            *roc_out = NAN;
        }
        return NAN;
    }
    double momentum = latest - past_price;
    double roc = (!isnan(past_price) && fabs(past_price) > 1e-12) ? momentum / past_price : NAN;
    if (roc_out) {
        *roc_out = roc;
    }
    return momentum;
}

static double pm_compute_min(const double *data, size_t size, int window) {
    if (!data || size == 0) {
        return NAN;
    }
    size_t count = pm_min_size((size_t)window, size);
    size_t start = size - count;
    double min_val = data[start];
    for (size_t i = start + 1; i < size; ++i) {
        double v = data[i];
        if (v < min_val) {
            min_val = v;
        }
    }
    return min_val;
}

static double pm_compute_max(const double *data, size_t size, int window) {
    if (!data || size == 0) {
        return NAN;
    }
    size_t count = pm_min_size((size_t)window, size);
    size_t start = size - count;
    double max_val = data[start];
    for (size_t i = start + 1; i < size; ++i) {
        double v = data[i];
        if (v > max_val) {
            max_val = v;
        }
    }
    return max_val;
}

static double pm_compute_returns_std(const double *close, size_t size, int window) {
    if (!close || size < 2) {
        return 0.0;
    }
    // Adjust start_idx to match Python's behavior (window - 1 returns)
    size_t start_idx = (size > (size_t)window) ? (size - window + 1) : 1;
    if (start_idx == 0) {
        start_idx = 1;
    }
    size_t num = size - start_idx;
    if (num < 2) {
        return 0.0;
    }
    double *returns_buffer = (double *)malloc(sizeof(double) * num);
    if (!returns_buffer) {
        return 0.0;
    }
    size_t idx = 0;
    for (size_t i = start_idx; i < size; ++i) {
        double prev = close[i - 1];
        double curr = close[i];
        double r = (fabs(prev) > 1e-12) ? ((curr - prev) / prev) : 0.0;
        returns_buffer[idx++] = r;
    }
    double std_dev = pm_compute_std_sample(returns_buffer, idx);
    free(returns_buffer);
    return std_dev;
}

static double pm_linear_regression_slope(const double *y, size_t start, size_t end) {
    if (!y || end <= start + 1) {
        return 0.0;
    }
    size_t n = end - start;
    double sum_x = 0.0;
    double sum_y = 0.0;
    double sum_xy = 0.0;
    double sum_x2 = 0.0;
    for (size_t i = 0; i < n; ++i) {
        double xi = (double)i;
        double yi = y[start + i];
        sum_x += xi;
        sum_y += yi;
        sum_xy += xi * yi;
        sum_x2 += xi * xi;
    }
    double denom = n * sum_x2 - sum_x * sum_x;
    if (fabs(denom) < 1e-12) {
        return 0.0;
    }
    double slope = (n * sum_xy - sum_x * sum_y) / denom;
    double price_max = y[start];
    double price_min = y[start];
    for (size_t i = start + 1; i < end; ++i) {
        if (y[i] > price_max) price_max = y[i];
        if (y[i] < price_min) price_min = y[i];
    }
    double price_range = price_max - price_min;
    if (price_range <= 1e-12 || n <= 1) {
        return 0.0;
    }
    double denom_norm = price_range / (double)n;
    if (fabs(denom_norm) < 1e-12) {
        return 0.0;
    }
    double normalized = slope / denom_norm;
    if (!isfinite(normalized)) {
        return 0.0;
    }
    return normalized;
}

static void pm_compute_quadratic_coeffs(const double *y, size_t start, size_t end,
                                        double *a_out) {
    size_t n = end - start;
    if (!y || n < 3) {
        if (a_out) {
            *a_out = 0.0;
        }
        return;
    }
    double S0 = (double)n;
    double S1 = 0.0, S2 = 0.0, S3 = 0.0, S4 = 0.0;
    double T0 = 0.0, T1 = 0.0, T2 = 0.0;
    for (size_t i = 0; i < n; ++i) {
        double xi = (double)i;
        double yi = y[start + i];
        double xi2 = xi * xi;
        double xi3 = xi2 * xi;
        double xi4 = xi3 * xi;
        S1 += xi;
        S2 += xi2;
        S3 += xi3;
        S4 += xi4;
        T0 += yi;
        T1 += xi * yi;
        T2 += xi2 * yi;
    }
    double detA =
        S0 * (S2 * S4 - S3 * S3) -
        S1 * (S1 * S4 - S3 * S2) +
        S2 * (S1 * S3 - S2 * S2);
    if (fabs(detA) < 1e-12) {
        if (a_out) {
            *a_out = 0.0;
        }
        return;
    }
    double detA_a =
        S0 * (S2 * T2 - S3 * T1) -
        S1 * (S1 * T2 - S3 * T0) +
        S2 * (S1 * T1 - S2 * T0);
    double a = detA_a / detA;
    if (!isfinite(a)) {
        a = 0.0;
    }
    if (a_out) {
        *a_out = a;
    }
}

static double pm_compute_acceleration(const double *close, size_t size, int window) {
    if (!close || window <= 0) {
        return 0.0;
    }
    size_t lookback = (size_t)window;
    if (size < lookback || lookback < 3) {
        return 0.0;
    }
    size_t start = size - lookback;
    double a = 0.0;
    pm_compute_quadratic_coeffs(close, start, size, &a);
    return 2.0 * a;
}

static double pm_weighted_sum3(double v_short, double v_medium, double v_long,
                               double w_short, double w_medium, double w_long) {
    return v_short * w_short + v_medium * w_medium + v_long * w_long;
}

static void pm_compute_indicators_for_index(PM_Module *module, size_t idx) {
    if (!module || idx >= module->capacity) {
        return;
    }
    PM_ModuleConfig *cfg = &module->cfg;
    size_t size = idx + 1;
    double *close = module->series[SERIES_CLOSE];
    double *high = module->series[SERIES_HIGH];
    double *low = module->series[SERIES_LOW];
    double *volume_usd = module->series[SERIES_VOLUME_USD];
    double *ema_short = module->series[SERIES_EMA_SHORT];
    double *ema_medium = module->series[SERIES_EMA_MEDIUM];
    double *ema_long = module->series[SERIES_EMA_LONG];
    double *macd = module->series[SERIES_MACD];
    double *macd_signal = module->series[SERIES_MACD_SIGNAL];
    double *macd_hist = module->series[SERIES_MACD_HISTOGRAM];
    double *rsi_short = module->series[SERIES_RSI_SHORT];
    double *rsi_medium = module->series[SERIES_RSI_MEDIUM];
    double *rsi_long = module->series[SERIES_RSI_LONG];

    module->series[SERIES_SMA_SHORT][idx] = pm_compute_sma(close, size, cfg->short_window);
    module->series[SERIES_SMA_MEDIUM][idx] = pm_compute_sma(close, size, cfg->medium_window);
    module->series[SERIES_SMA_LONG][idx] = pm_compute_sma(close, size, cfg->long_window);

    pm_compute_ema(close, ema_short, idx, cfg->short_window, &module->ema_short_num, &module->ema_short_den);
    pm_compute_ema(close, ema_medium, idx, cfg->medium_window, &module->ema_medium_num, &module->ema_medium_den);
    pm_compute_ema(close, ema_long, idx, cfg->long_window, &module->ema_long_num, &module->ema_long_den);

    macd[idx] = ema_medium[idx] - ema_long[idx];
    pm_compute_ema(macd, macd_signal, idx, cfg->macd_signal_window, &module->macd_signal_num, &module->macd_signal_den);
    macd_hist[idx] = macd[idx] - macd_signal[idx];

    rsi_short[idx] = pm_compute_rsi(close, size, cfg->short_window);
    rsi_medium[idx] = pm_compute_rsi(close, size, cfg->medium_window);
    rsi_long[idx] = pm_compute_rsi(close, size, cfg->long_window);

    double *bb_middle_short = module->series[SERIES_BB_MIDDLE_SHORT];
    double *bb_upper_short = module->series[SERIES_BB_UPPER_SHORT];
    double *bb_lower_short = module->series[SERIES_BB_LOWER_SHORT];
    double *bb_width_short = module->series[SERIES_BB_WIDTH_SHORT];
    pm_compute_bollinger(close, size, cfg->short_window,
                         &bb_middle_short[idx], &bb_upper_short[idx],
                         &bb_lower_short[idx], &bb_width_short[idx]);

    double *bb_middle_medium = module->series[SERIES_BB_MIDDLE_MEDIUM];
    double *bb_upper_medium = module->series[SERIES_BB_UPPER_MEDIUM];
    double *bb_lower_medium = module->series[SERIES_BB_LOWER_MEDIUM];
    double *bb_width_medium = module->series[SERIES_BB_WIDTH_MEDIUM];
    pm_compute_bollinger(close, size, cfg->medium_window,
                         &bb_middle_medium[idx], &bb_upper_medium[idx],
                         &bb_lower_medium[idx], &bb_width_medium[idx]);

    double *bb_middle_long = module->series[SERIES_BB_MIDDLE_LONG];
    double *bb_upper_long = module->series[SERIES_BB_UPPER_LONG];
    double *bb_lower_long = module->series[SERIES_BB_LOWER_LONG];
    double *bb_width_long = module->series[SERIES_BB_WIDTH_LONG];
    pm_compute_bollinger(close, size, cfg->long_window,
                         &bb_middle_long[idx], &bb_upper_long[idx],
                         &bb_lower_long[idx], &bb_width_long[idx]);

    module->series[SERIES_ATR_SHORT][idx] = pm_compute_atr(module, idx, cfg->short_window);
    module->series[SERIES_ATR_MEDIUM][idx] = pm_compute_atr(module, idx, cfg->medium_window);
    module->series[SERIES_ATR_LONG][idx] = pm_compute_atr(module, idx, cfg->long_window);

    module->series[SERIES_VOLUME_SMA_SHORT][idx] = pm_compute_volume_sma(volume_usd, size, cfg->short_window);
    module->series[SERIES_VOLUME_SMA_MEDIUM][idx] = pm_compute_volume_sma(volume_usd, size, cfg->medium_window);
    module->series[SERIES_VOLUME_SMA_LONG][idx] = pm_compute_volume_sma(volume_usd, size, cfg->long_window);

    double vol_sma_short = module->series[SERIES_VOLUME_SMA_SHORT][idx];
    double vol_sma_medium = module->series[SERIES_VOLUME_SMA_MEDIUM][idx];
    double vol_sma_long = module->series[SERIES_VOLUME_SMA_LONG][idx];
    double volume_latest = module->series[SERIES_VOLUME_USD][idx];

    module->series[SERIES_VOLUME_RATIO_SHORT][idx] =
        (!isnan(vol_sma_short) && fabs(vol_sma_short) > 1e-12) ? volume_latest / vol_sma_short : NAN;
    module->series[SERIES_VOLUME_RATIO_MEDIUM][idx] =
        (!isnan(vol_sma_medium) && fabs(vol_sma_medium) > 1e-12) ? volume_latest / vol_sma_medium : NAN;
    module->series[SERIES_VOLUME_RATIO_LONG][idx] =
        (!isnan(vol_sma_long) && fabs(vol_sma_long) > 1e-12) ? volume_latest / vol_sma_long : NAN;

    double roc_short = NAN;
    double roc_medium = NAN;
    double roc_long = NAN;

    module->series[SERIES_MOMENTUM_SHORT][idx] =
        pm_compute_momentum(close, size, cfg->short_window, &roc_short);
    module->series[SERIES_MOMENTUM_MEDIUM][idx] =
        pm_compute_momentum(close, size, cfg->medium_window, &roc_medium);
    module->series[SERIES_MOMENTUM_LONG][idx] =
        pm_compute_momentum(close, size, cfg->long_window, &roc_long);

    module->series[SERIES_ROC_SHORT][idx] = roc_short;
    module->series[SERIES_ROC_MEDIUM][idx] = roc_medium;
    module->series[SERIES_ROC_LONG][idx] = roc_long;

    module->series[SERIES_SUPPORT_SHORT][idx] = pm_compute_min(low, size, cfg->short_window);
    module->series[SERIES_SUPPORT_MEDIUM][idx] = pm_compute_min(low, size, cfg->medium_window);
    module->series[SERIES_SUPPORT_LONG][idx] = pm_compute_min(low, size, cfg->long_window);

    module->series[SERIES_RESISTANCE_SHORT][idx] = pm_compute_max(high, size, cfg->short_window);
    module->series[SERIES_RESISTANCE_MEDIUM][idx] = pm_compute_max(high, size, cfg->medium_window);
    module->series[SERIES_RESISTANCE_LONG][idx] = pm_compute_max(high, size, cfg->long_window);
}

static double pm_calculate_volatility_score(PM_Module *module, size_t idx) {
    if (!module || idx >= module->size) {
        return NAN;
    }
    PM_ModuleConfig *cfg = &module->cfg;
    const double *atr_short = module->series[SERIES_ATR_SHORT];
    const double *atr_medium = module->series[SERIES_ATR_MEDIUM];
    const double *atr_long = module->series[SERIES_ATR_LONG];
    double atr_short_val = atr_short[idx];
    double atr_medium_val = atr_medium[idx];
    double atr_long_val = atr_long[idx];

    double avg_atr_short = pm_compute_sma(atr_short, idx + 1, cfg->short_window);
    double avg_atr_medium = pm_compute_sma(atr_medium, idx + 1, cfg->medium_window);
    double avg_atr_long = pm_compute_sma(atr_long, idx + 1, cfg->long_window);

    double atr_ratio_short = (avg_atr_short > 0.0) ? atr_short_val / avg_atr_short : 1.0;
    double atr_ratio_medium = (avg_atr_medium > 0.0) ? atr_medium_val / avg_atr_medium : 1.0;
    double atr_ratio_long = (avg_atr_long > 0.0) ? atr_long_val / avg_atr_long : 1.0;

    double atr_ratio = pm_weighted_sum3(
        atr_ratio_short,
        atr_ratio_medium,
        atr_ratio_long,
        cfg->timeframe_weight_short,
        cfg->timeframe_weight_medium,
        cfg->timeframe_weight_long);

    const double *close = module->series[SERIES_CLOSE];
    size_t size = idx + 1;
    double price_vol_short = pm_compute_returns_std(close, size, cfg->short_window);
    double price_vol_medium = pm_compute_returns_std(close, size, cfg->medium_window);
    double price_vol_long = pm_compute_returns_std(close, size, cfg->long_window);

    double price_volatility = pm_weighted_sum3(
        price_vol_short,
        price_vol_medium,
        price_vol_long,
        cfg->timeframe_weight_short,
        cfg->timeframe_weight_medium,
        cfg->timeframe_weight_long);

    return atr_ratio * cfg->volatility_weight_atr +
           price_volatility * cfg->volatility_weight_price;
}

static double pm_calculate_trend_component(PM_Module *module, size_t idx, int window) {
    if (!module || window <= 1) {
        return 0.0;
    }
    if ((size_t)window > idx + 1) {
        return 0.0;
    }
    const double *close = module->series[SERIES_CLOSE];
    size_t end = idx + 1;
    size_t start = end - (size_t)window;
    return pm_linear_regression_slope(close, start, end);
}

static double pm_calculate_momentum_trend(PM_Module *module, size_t idx) {
    if (!module) {
        return 0.0;
    }
    PM_ModuleConfig *cfg = &module->cfg;
    const double *close = module->series[SERIES_CLOSE];
    const double *roc_short = module->series[SERIES_ROC_SHORT];
    const double *roc_medium = module->series[SERIES_ROC_MEDIUM];
    const double *roc_long = module->series[SERIES_ROC_LONG];
    const double *momentum_short = module->series[SERIES_MOMENTUM_SHORT];
    const double *momentum_medium = module->series[SERIES_MOMENTUM_MEDIUM];
    const double *momentum_long = module->series[SERIES_MOMENTUM_LONG];
    const double *volume_ratio_short = module->series[SERIES_VOLUME_RATIO_SHORT];
    const double *volume_ratio_medium = module->series[SERIES_VOLUME_RATIO_MEDIUM];
    const double *volume_ratio_long = module->series[SERIES_VOLUME_RATIO_LONG];

    double roc_trend = pm_weighted_sum3(
        isnan(roc_short[idx]) ? 0.0 : roc_short[idx],
        isnan(roc_medium[idx]) ? 0.0 : roc_medium[idx],
        isnan(roc_long[idx]) ? 0.0 : roc_long[idx],
        cfg->timeframe_weight_short,
        cfg->timeframe_weight_medium,
        cfg->timeframe_weight_long);

    double momentum_weighted = pm_weighted_sum3(
        isnan(momentum_short[idx]) ? 0.0 : momentum_short[idx],
        isnan(momentum_medium[idx]) ? 0.0 : momentum_medium[idx],
        isnan(momentum_long[idx]) ? 0.0 : momentum_long[idx],
        cfg->timeframe_weight_short,
        cfg->timeframe_weight_medium,
        cfg->timeframe_weight_long);

    double acceleration_short = pm_compute_acceleration(close, idx + 1, cfg->short_window * 3);
    double acceleration_medium = pm_compute_acceleration(close, idx + 1, cfg->medium_window * 3);
    double acceleration_long = pm_compute_acceleration(close, idx + 1, cfg->long_window * 3);
    double acceleration = pm_weighted_sum3(
        acceleration_short,
        acceleration_medium,
        acceleration_long,
        cfg->timeframe_weight_short,
        cfg->timeframe_weight_medium,
        cfg->timeframe_weight_long);

    double volume_factor_short = (!isnan(volume_ratio_short[idx])) ? (volume_ratio_short[idx] - 1.0) : 0.0;
    double volume_factor_medium = (!isnan(volume_ratio_medium[idx])) ? (volume_ratio_medium[idx] - 1.0) : 0.0;
    double volume_factor_long = (!isnan(volume_ratio_long[idx])) ? (volume_ratio_long[idx] - 1.0) : 0.0;
    double volume_factor = pm_weighted_sum3(
        volume_factor_short,
        volume_factor_medium,
        volume_factor_long,
        cfg->timeframe_weight_short,
        cfg->timeframe_weight_medium,
        cfg->timeframe_weight_long);

    double accum = 0.0;
    double count = 0.0;
    if (!isnan(roc_trend)) {
        accum += roc_trend;
        count += 1.0;
    }
    if (!isnan(momentum_weighted)) {
        accum += momentum_weighted;
        count += 1.0;
    }
    if (!isnan(acceleration)) {
        accum += acceleration;
        count += 1.0;
    }
    if (!isnan(volume_factor)) {
        accum += volume_factor;
        count += 1.0;
    }
    double result = (count == 0.0) ? 0.0 : (accum / count);
    module->last_components.momentum_roc_trend = roc_trend;
    module->last_components.momentum_momentum = momentum_weighted;
    module->last_components.momentum_acceleration = acceleration;
    module->last_components.momentum_volume_factor = volume_factor;
    return result;
}

static double pm_calculate_macd_trend(PM_Module *module, size_t idx) {
    if (!module) {
        return 0.0;
    }
    PM_ModuleConfig *cfg = &module->cfg;
    const double *macd = module->series[SERIES_MACD];
    const double *macd_signal = module->series[SERIES_MACD_SIGNAL];
    const double *macd_hist = module->series[SERIES_MACD_HISTOGRAM];

    double macd_current = macd[idx];
    double macd_signal_current = macd_signal[idx];
    double macd_cross = (macd_current > macd_signal_current) ? 1.0 : -1.0;

    int hist_window = cfg->macd_signal_window;
    size_t start_hist = 0;
    if ((size_t)hist_window <= idx + 1) {
        start_hist = idx + 1 - (size_t)hist_window;
    }
    double hist_diff_sum = 0.0;
    int hist_count = 0;
    for (size_t i = start_hist + 1; i <= idx; ++i) {
        double curr = macd_hist[i];
        double prev = macd_hist[i - 1];
        if (!isnan(curr) && !isnan(prev)) {
            hist_diff_sum += (curr - prev);
            hist_count += 1;
        }
    }
    double hist_trend = (hist_count > 0) ? (hist_diff_sum / hist_count) : 0.0;

    int macd_momentum_window = cfg->macd_signal_window * 2;
    double macd_momentum = 0.0;
    if ((size_t)macd_momentum_window < idx + 1) {
        size_t shifted_idx = idx - (size_t)macd_momentum_window;
        double macd_shifted = macd[shifted_idx];
        if (fabs(macd_shifted) > 1e-12) {
            macd_momentum = (macd_current - macd_shifted) / fabs(macd_shifted);
        } else {
            macd_momentum = 0.0;
        }
    }

    module->last_components.macd_cross = macd_cross;
    module->last_components.macd_hist_trend = hist_trend;
    module->last_components.macd_momentum = macd_momentum;
    return macd_cross * 0.4 + hist_trend * 0.3 + macd_momentum * 0.3;
}

static double pm_calculate_rsi_trend(PM_Module *module, size_t idx) {
    if (!module) {
        return 0.0;
    }
    PM_ModuleConfig *cfg = &module->cfg;
    const double *rsi_short = module->series[SERIES_RSI_SHORT];
    const double *rsi_medium = module->series[SERIES_RSI_MEDIUM];
    const double *rsi_long = module->series[SERIES_RSI_LONG];

    double weighted_rsi = pm_weighted_sum3(
        rsi_short[idx],
        rsi_medium[idx],
        rsi_long[idx],
        cfg->timeframe_weight_short,
        cfg->timeframe_weight_medium,
        cfg->timeframe_weight_long);

    if (isnan(weighted_rsi)) {
        return 0.0;
    }

    double rsi_level = weighted_rsi - 50.0;

    double rsi_momentum = 0.0;
    int rsi_momentum_window = cfg->long_window;
    if ((size_t)rsi_momentum_window < idx + 1) {
        size_t shifted_idx = idx - (size_t)rsi_momentum_window;
        double past_rsi = rsi_long[shifted_idx];
        if (!isnan(past_rsi)) {
            rsi_momentum = weighted_rsi - past_rsi;
        }
    }

    double divergence_factor = 0.0;
    int divergence_window = cfg->medium_window * 2;
    if ((size_t)divergence_window < idx + 1) {
        size_t start_idx = idx + 1 - (size_t)divergence_window;
        const double *close = module->series[SERIES_CLOSE];
        const double *rsi_long_series = module->series[SERIES_RSI_LONG];
        double price_high = close[start_idx];
        double price_low = close[start_idx];
        double rsi_high = rsi_long_series[start_idx];
        double rsi_low = rsi_long_series[start_idx];
        for (size_t i = start_idx + 1; i <= idx; ++i) {
            double price_val = close[i];
            double rsi_val = rsi_long_series[i];
            if (price_val > price_high) {
                price_high = price_val;
            }
            if (price_val < price_low) {
                price_low = price_val;
            }
            if (rsi_val > rsi_high) {
                rsi_high = rsi_val;
            }
            if (rsi_val < rsi_low) {
                rsi_low = rsi_val;
            }
        }
        double current_price = close[idx];
        if (!isnan(price_high) && !isnan(rsi_high) &&
            current_price > price_high * 0.98 &&
            weighted_rsi < rsi_high * 0.9) {
            divergence_factor = -0.3;
        } else if (!isnan(price_low) && !isnan(rsi_low) &&
                   current_price < price_low * 1.02 &&
                   weighted_rsi > rsi_low * 1.1) {
            divergence_factor = 0.3;
        }
    }

    module->last_components.rsi_level = rsi_level;
    module->last_components.rsi_momentum = rsi_momentum;
    module->last_components.rsi_divergence = divergence_factor;
    return rsi_level * 0.5 + rsi_momentum * 0.3 + divergence_factor * 0.2;
}

static double pm_calculate_trend_strength_internal(PM_Module *module, size_t idx, PM_TrendComponents *out_components) {
    if (!module || idx >= module->size) {
        if (out_components) {
            memset(out_components, 0, sizeof(PM_TrendComponents));
        }
        return NAN;
    }
    PM_ModuleConfig *cfg = &module->cfg;
    const double *close = module->series[SERIES_CLOSE];
    double current_price = close[idx];
    double sma_short = module->series[SERIES_SMA_SHORT][idx];
    double sma_medium = module->series[SERIES_SMA_MEDIUM][idx];
    double sma_long = module->series[SERIES_SMA_LONG][idx];

    double short_trend = pm_calculate_trend_component(module, idx, cfg->short_window);
    double medium_trend = pm_calculate_trend_component(module, idx, cfg->medium_window);
    double long_trend = pm_calculate_trend_component(module, idx, cfg->long_window);

    double multi_timeframe_trend = pm_weighted_sum3(
        short_trend, medium_trend, long_trend,
        cfg->timeframe_weight_short,
        cfg->timeframe_weight_medium,
        cfg->timeframe_weight_long);

    double momentum_trend = pm_calculate_momentum_trend(module, idx);

    double price_vs_sma_short = (!isnan(sma_short) && fabs(sma_short) > 1e-12) ? (current_price - sma_short) / sma_short : 0.0;
    double price_vs_sma_medium = (!isnan(sma_medium) && fabs(sma_medium) > 1e-12) ? (current_price - sma_medium) / sma_medium : 0.0;
    double price_vs_sma_long = (!isnan(sma_long) && fabs(sma_long) > 1e-12) ? (current_price - sma_long) / sma_long : 0.0;

    double ma_trend = pm_weighted_sum3(
        price_vs_sma_short,
        price_vs_sma_medium,
        price_vs_sma_long,
        cfg->timeframe_weight_short,
        cfg->timeframe_weight_medium,
        cfg->timeframe_weight_long);

    double macd_trend = pm_calculate_macd_trend(module, idx);
    double rsi_trend = pm_calculate_rsi_trend(module, idx);

    double trend_strength =
        multi_timeframe_trend * cfg->indicator_weights_multi_timeframe +
        momentum_trend * cfg->indicator_weights_momentum +
        ma_trend * cfg->indicator_weights_moving_averages +
        macd_trend * cfg->indicator_weights_macd +
        rsi_trend * cfg->indicator_weights_rsi;

    module->last_components.multi_timeframe = multi_timeframe_trend;
    module->last_components.momentum = momentum_trend;
    module->last_components.moving_averages = ma_trend;
    module->last_components.macd = macd_trend;
    module->last_components.rsi = rsi_trend;
    module->last_components.trend_strength = trend_strength;

    if (out_components) {
        *out_components = module->last_components;
    }

    return trend_strength;
}

static double pm_calculate_trend_strength(PM_Module *module, size_t idx) {
    return pm_calculate_trend_strength_internal(module, idx, NULL);
}

static void pm_calculate_price_targets(PM_Module *module, size_t idx,
                                       double *support, double *resistance,
                                       double *bb_upper, double *bb_lower,
                                       double *atr_upper, double *atr_lower) {
    const double *close = module->series[SERIES_CLOSE];
    double current_price = close[idx];
    
    // Use min/max of the computed support/resistance series over the long window
    // This effectively looks back roughly 2 * long_window
    size_t size = idx + 1;
    *support = pm_compute_min(module->series[SERIES_SUPPORT_LONG], size, module->cfg.long_window);
    *resistance = pm_compute_max(module->series[SERIES_RESISTANCE_LONG], size, module->cfg.long_window);

    *bb_upper = module->series[SERIES_BB_UPPER_LONG][idx];
    *bb_lower = module->series[SERIES_BB_LOWER_LONG][idx];

    double atr = module->series[SERIES_ATR_LONG][idx];
    *atr_upper = current_price + (atr * 2.0);
    *atr_lower = current_price - (atr * 2.0);
}

PM_Module *pm_module_create(const PM_ModuleConfig *config) {
    if (!config) {
        return NULL;
    }
    PM_Module *module = (PM_Module *)calloc(1, sizeof(PM_Module));
    if (!module) {
        return NULL;
    }
    module->cfg = *config;
    module->capacity = (size_t)config->lookback_size + 16;
    module->size = 0;
    module->updates_since_trim = 0;
    for (size_t i = 0; i < SERIES_COUNT; ++i) {
        module->series[i] = pm_alloc_series(module->capacity);
        if (!module->series[i]) {
            pm_free_series(module->series, SERIES_COUNT);
            free(module);
            return NULL;
        }
    }
    module->ema_short_num = NAN;
    module->ema_short_den = NAN;
    module->ema_medium_num = NAN;
    module->ema_medium_den = NAN;
    module->ema_long_num = NAN;
    module->ema_long_den = NAN;
    module->macd_signal_num = NAN;
    module->macd_signal_den = NAN;
    memset(&module->last_components, 0, sizeof(PM_TrendComponents));
    return module;
}

void pm_module_destroy(PM_Module *module) {
    if (!module) {
        return;
    }
    pm_free_series(module->series, SERIES_COUNT);
    free(module);
}

int pm_module_batch_load(PM_Module *module, const PM_Candle *candles, size_t candle_count) {
    if (!module || !candles) {
        return 0;
    }
    for (size_t i = 0; i < candle_count; ++i) {
        if (!pm_module_add_candle(module, &candles[i])) {
            return 0;
        }
    }
    return 1;
}

int pm_module_add_candle(PM_Module *module, const PM_Candle *candle) {
    if (!module || !candle) {
        return 0;
    }
    if (module->size >= module->capacity) {
        pm_shift_left(module);
    }
    size_t idx = module->size;
    module->series[SERIES_TIMESTAMP][idx] = candle->timestamp_ms;
    module->series[SERIES_OPEN][idx] = candle->open;
    module->series[SERIES_HIGH][idx] = candle->high;
    module->series[SERIES_LOW][idx] = candle->low;
    module->series[SERIES_CLOSE][idx] = candle->close;
    module->series[SERIES_VOLUME][idx] = candle->volume;
    module->series[SERIES_VOLUME_COIN][idx] = candle->volume_coin;
    module->series[SERIES_VOLUME_USD][idx] = candle->volume_usd;

    pm_compute_indicators_for_index(module, idx);

    module->size = idx + 1;
    module->updates_since_trim += 1;
    if (module->updates_since_trim >= 512 && module->size > (size_t)module->cfg.lookback_size + 4) {
        size_t desired = (size_t)module->cfg.lookback_size + 4;
        while (module->size > desired) {
            pm_shift_left(module);
        }
        module->updates_since_trim = 0;
    }
    return 1;
}

int pm_module_update_last_candle(PM_Module *module, const PM_Candle *candle) {
    if (!module || !candle) {
        return 0;
    }
    if (module->size == 0) {
        return pm_module_add_candle(module, candle);
    }
    size_t idx = module->size - 1;
    // Update the last candle in place
    module->series[SERIES_TIMESTAMP][idx] = candle->timestamp_ms;
    module->series[SERIES_OPEN][idx] = candle->open;
    module->series[SERIES_HIGH][idx] = candle->high;
    module->series[SERIES_LOW][idx] = candle->low;
    module->series[SERIES_CLOSE][idx] = candle->close;
    module->series[SERIES_VOLUME][idx] = candle->volume;
    module->series[SERIES_VOLUME_COIN][idx] = candle->volume_coin;
    module->series[SERIES_VOLUME_USD][idx] = candle->volume_usd;

    // Need to revert EMA state before recomputing?
    // For recursive EMA: state depends on previous value.
    // We don't store "previous state" explicitly separately, but we can re-derive it?
    // No, the state variables (ema_short_num, etc.) currently hold the state *after* processing the last candle.
    // If we update the last candle, we must roll back the state variables to their values *before* the last candle was processed.
    // 
    // For recursive EMA: S_t = alpha * x_t + (1-alpha) * S_{t-1}
    // We have S_t stored in module->ema_short_num. We know x_t (the *old* last value).
    // We can solve for S_{t-1}:
    // S_{t-1} = (S_t - alpha * x_t) / (1 - alpha)
    // This assumes infinite precision, but floating point might drift slightly.
    // A better way: store S_{t-1} or recompute from scratch if needed?
    // But recomputing from scratch is O(N).
    //
    // Actually, wait. `pm_compute_indicators_for_index` computes EMA using:
    //   if (idx == 0 || !isfinite(*num_state)) { ... }
    //   else { double prev_ema = *num_state; ... }
    //
    // Wait, `pm_compute_indicators_for_index` reads `*num_state` as the *previous* value?
    // No! `pm_compute_ema` takes `num_state` as a pointer.
    // And it UPDATES it: `*num_state = new_ema;`
    // So `num_state` currently holds `S_t`.
    // When `pm_compute_indicators_for_index` was called for `idx`, it effectively consumed `S_{t-1}` and produced `S_t`.
    //
    // If we call it AGAIN for `idx`, it will use the current `num_state` (which is `S_t`) as the "previous" value!
    // So it will compute `S_{t+1}` logic but overwrite `output[idx]`.
    // This double-counting is WRONG.
    //
    // To support `update_last_candle`, we MUST revert the state variables to `S_{t-1}` before re-running.
    // How?
    // We can look at the EMA array at `idx-1`. `output[idx-1]` IS `S_{t-1}`!
    // (Assuming `idx > 0`).
    // If `idx == 0`, `S_{t-1}` is conceptually undefined/init state.
    
    if (idx > 0) {
        // Revert EMA states using the stored values at idx-1
        module->ema_short_num = module->series[SERIES_EMA_SHORT][idx - 1];
        module->ema_medium_num = module->series[SERIES_EMA_MEDIUM][idx - 1];
        module->ema_long_num = module->series[SERIES_EMA_LONG][idx - 1];
        module->macd_signal_num = module->series[SERIES_MACD_SIGNAL][idx - 1];
        // den_state is just 1.0 constant now, so safe to leave or reset
        module->ema_short_den = 1.0;
        module->ema_medium_den = 1.0;
        module->ema_long_den = 1.0;
        module->macd_signal_den = 1.0;
    } else {
        // Reset to init state
        module->ema_short_num = NAN;
        module->ema_medium_num = NAN;
        module->ema_long_num = NAN;
        module->macd_signal_num = NAN;
        module->ema_short_den = NAN;
        module->ema_medium_den = NAN;
        module->ema_long_den = NAN;
        module->macd_signal_den = NAN;
    }

    pm_compute_indicators_for_index(module, idx);
    
    // No size increment, just update
    return 1;
}

int pm_module_is_ready(const PM_Module *module) {
    if (!module) {
        return 0;
    }
    return module->size >= (size_t)module->cfg.lookback_size + 1;
}

PM_PredictionResult pm_module_predict_latest(PM_Module *module) {
    PM_PredictionResult result = {0};
    result.has_values = 0;
    if (!module || !pm_module_is_ready(module)) {
        return result;
    }
    size_t idx = module->size - 1;
    result.volatility_score = pm_calculate_volatility_score(module, idx);
    result.trend_strength = pm_calculate_trend_strength(module, idx);
    double support = NAN, resistance = NAN, bb_upper = NAN, bb_lower = NAN, atr_upper = NAN, atr_lower = NAN;
    pm_calculate_price_targets(module, idx, &support, &resistance, &bb_upper, &bb_lower, &atr_upper, &atr_lower);
    result.support = support;
    result.resistance = resistance;
    result.bb_upper = bb_upper;
    result.bb_lower = bb_lower;
    result.atr_upper = atr_upper;
    result.atr_lower = atr_lower;
    result.timestamp_ms = module->series[SERIES_TIMESTAMP][idx];
    result.has_values = 1;
    return result;
}

int pm_module_get_trend_components(PM_Module *module, PM_TrendComponents *out_components) {
    if (!module || !out_components || module->size == 0) {
        return 0;
    }
    size_t idx = module->size - 1;
    pm_calculate_trend_strength_internal(module, idx, out_components);
    return 1;
}

