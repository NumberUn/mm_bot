#ifndef PREDICTION_ENGINE_H
#define PREDICTION_ENGINE_H

#include <stdint.h>

#define PE_NUM_FRAMES       4
#define PE_FRAME_SHORT      0
#define PE_FRAME_MEDIUM     1
#define PE_FRAME_LONG       2
#define PE_FRAME_GLOBAL     3

#define PE_NUM_EXTREMES     8
#define PE_EX_ROC           0
#define PE_EX_MOMENTUM      1
#define PE_EX_VOLUME_FACTOR 2
#define PE_EX_ACCELERATION  3
#define PE_EX_MACD_HIST     4
#define PE_EX_MACD_MOM      5
#define PE_EX_RSI_LEVEL     6
#define PE_EX_PRICE_VS_SMA  7

/* ── Extremes for normalization (p5/p95 per indicator per frame) ── */
typedef struct {
    double p5[PE_NUM_EXTREMES][PE_NUM_FRAMES];
    double p95[PE_NUM_EXTREMES][PE_NUM_FRAMES];
} PEExtremes;

/* ── Per-frame OHLCV + indicators ── */
typedef struct {
    double *ts;             /* timestamp in epoch-ms */
    double *open;
    double *high;
    double *low;
    double *close;
    double *vol_coin;
    double *vol_usd;

    double *sma;
    double *ema;
    double *ema_short;
    double *macd;
    double *macd_signal;
    double *macd_hist;
    double *rsi;
    double *bb_mid;
    double *bb_upper;
    double *bb_lower;
    double *bb_width;
    double *atr;
    double *vol_sma;
    double *vol_ratio;
    double *momentum;
    double *roc;
    double *support;
    double *resistance;

    int    len;             /* current number of candles */
    int    cap;             /* allocated capacity */
    int    window;          /* indicator window for this frame */
    int    tf_minutes;      /* timeframe in minutes */
} PEFrame;

/* ── Prediction result (flat POD) ── */
typedef struct {
    double ts_ms;
    double current_price;
    double vol_score[PE_NUM_FRAMES];    /* volatility_score per frame */
    double trend[PE_NUM_FRAMES];        /* trend_strength per frame */
    double atr_val[PE_NUM_FRAMES];
    double resist[PE_NUM_FRAMES];
    double sup[PE_NUM_FRAMES];
    double bb_up[PE_NUM_FRAMES];
    double bb_lo[PE_NUM_FRAMES];
} PEResult;

/* ── Engine ── */
typedef struct {
    PEFrame  frames[PE_NUM_FRAMES];
    PEExtremes extremes;

    int    short_tf;        /* 3 */
    int    medium_tf;       /* 15 */
    int    long_tf;         /* 60 */
    int    global_tf;       /* 1440 */
    int    lookback;        /* 72000 */

    double vol_conf_alpha;  /* VOLUME_CONFIRMATION_ALPHA */
    int    macd_signal_win; /* 20 */

    /* weights */
    double w_ind[5];        /* slope, momentum, ma, macd, rsi */
    double w_vol[2];        /* atr_ratio, price_vol */
    double w_macd[3];       /* cross, hist, mom */
    double w_rsi[3];        /* level, momentum, divergence */

    int    windows[PE_NUM_FRAMES]; /* per-frame window sizes */
} PEEngine;

/* ── Public API ── */
PEEngine* pe_create(int short_tf, int medium_tf, int long_tf, int global_tf,
                    int macd_signal_win, double vol_conf_alpha,
                    const int windows[PE_NUM_FRAMES],
                    const double w_ind[5], const double w_vol[2],
                    const double w_macd[3], const double w_rsi[3]);
void      pe_destroy(PEEngine *e);

int  pe_load_frame(PEEngine *e, int fi, int n,
                   const double *ts, const double *o, const double *h,
                   const double *l, const double *c,
                   const double *vc, const double *vu);

void pe_compute_indicators(PEEngine *e, int fi);

void pe_set_extremes(PEEngine *e, const double *flat, int count);

int  pe_append_candle(PEEngine *e, int fi,
                      double ts, double o, double h, double l, double c,
                      double vc, double vu);

void pe_update_last_indicators(PEEngine *e, int fi);

int  pe_replace_last_candle(PEEngine *e, int fi,
                            double ts, double o, double h, double l, double c,
                            double vc, double vu);

int  pe_predict(PEEngine *e, int candle_idx, PEResult *out);

int  pe_frame_len(const PEEngine *e, int fi);
int  pe_set_frame_len(PEEngine *e, int fi, int new_len);

#endif /* PREDICTION_ENGINE_H */
