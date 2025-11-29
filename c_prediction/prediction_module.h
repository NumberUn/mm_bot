// prediction_module.h
// High-performance C implementation of the prediction engine formerly in prediction_module.py

#pragma once

#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

#define PM_MAX_COIN_LENGTH 32

typedef struct {
    double timestamp_ms;
    double open;
    double high;
    double low;
    double close;
    double volume;
    double volume_coin;
    double volume_usd;
} PM_Candle;

typedef struct {
    double volatility_score;
    double trend_strength;
    double timestamp_ms;
    double resistance;
    double support;
    double bb_upper;
    double bb_lower;
    double atr_upper;
    double atr_lower;
    double bb_upper_long;
    double bb_lower_long;
    double atr_long;
    int has_values;
} PM_PredictionResult;

typedef struct {
    double multi_timeframe;
    double momentum;
    double moving_averages;
    double macd;
    double rsi;
    double trend_strength;
    double momentum_roc_trend;
    double momentum_momentum;
    double momentum_acceleration;
    double momentum_volume_factor;
    double macd_cross;
    double macd_hist_trend;
    double macd_momentum;
    double rsi_level;
    double rsi_momentum;
    double rsi_divergence;
} PM_TrendComponents;

typedef struct {
    int timeframe;
    int sec_candle_multiplier;
    char coin[PM_MAX_COIN_LENGTH];

    int short_window;
    int medium_window;
    int long_window;
    int macd_signal_window;

    double indicator_weights_multi_timeframe;
    double indicator_weights_momentum;
    double indicator_weights_moving_averages;
    double indicator_weights_macd;
    double indicator_weights_rsi;

    double timeframe_weight_short;
    double timeframe_weight_medium;
    double timeframe_weight_long;

    double volatility_weight_atr;
    double volatility_weight_price;

    int lookback_size;
} PM_ModuleConfig;

typedef struct PM_Module PM_Module;

PM_Module *pm_module_create(const PM_ModuleConfig *config);
void pm_module_destroy(PM_Module *module);

int pm_module_is_ready(const PM_Module *module);

int pm_module_batch_load(PM_Module *module, const PM_Candle *candles, size_t candle_count);
int pm_module_add_candle(PM_Module *module, const PM_Candle *candle);
int pm_module_update_candle(PM_Module *module, const PM_Candle *candle);

PM_PredictionResult pm_module_predict_latest(PM_Module *module);
int pm_module_get_trend_components(PM_Module *module, PM_TrendComponents *out_components);

#ifdef __cplusplus
}
#endif


