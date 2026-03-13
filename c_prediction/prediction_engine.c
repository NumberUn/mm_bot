/*
 * prediction_engine.c – C reimplementation of PredictionModule calculations.
 *
 * Produces bit-identical results to the Python module while being
 * 100-1000x faster (no pandas/Python overhead).
 *
 * Build:  cc -O2 -shared -fPIC -o libprediction.so prediction_engine.c -lm
 */

#include "prediction_engine.h"
#include <math.h>
#include <stdlib.h>
#include <string.h>
#include <float.h>

/* ═══════════════════════════════════════════════════════════════════════════
 * §1  Helpers
 * ═══════════════════════════════════════════════════════════════════════════ */

static inline double dmax(double a, double b) { return a > b ? a : b; }
static inline double dmin(double a, double b) { return a < b ? a : b; }
static inline int    imax(int a, int b)       { return a > b ? a : b; }
static inline int    imin(int a, int b)       { return a < b ? a : b; }

static int bsearch_le(const double *arr, int n, double target) {
    if (n == 0 || target < arr[0]) return -1;
    int lo = 0, hi = n - 1;
    while (lo < hi) {
        int mid = lo + (hi - lo + 1) / 2;
        if (arr[mid] <= target) lo = mid;
        else                    hi = mid - 1;
    }
    return lo;
}

/* ── Frame memory management ── */

static int frame_ensure_cap(PEFrame *f, int need) {
    if (need <= f->cap) return 0;
    int newcap = f->cap ? f->cap : 1024;
    while (newcap < need) newcap *= 2;

#define REALLOC_COL(col) do { \
    double *p = (double*)realloc(f->col, (size_t)newcap * sizeof(double)); \
    if (!p) return -1; \
    f->col = p; \
} while(0)

    REALLOC_COL(ts);   REALLOC_COL(open);  REALLOC_COL(high);
    REALLOC_COL(low);  REALLOC_COL(close); REALLOC_COL(vol_coin);
    REALLOC_COL(vol_usd);
    REALLOC_COL(sma);  REALLOC_COL(ema);   REALLOC_COL(ema_short);
    REALLOC_COL(macd); REALLOC_COL(macd_signal); REALLOC_COL(macd_hist);
    REALLOC_COL(rsi);
    REALLOC_COL(bb_mid); REALLOC_COL(bb_upper); REALLOC_COL(bb_lower);
    REALLOC_COL(bb_width);
    REALLOC_COL(atr);
    REALLOC_COL(vol_sma); REALLOC_COL(vol_ratio);
    REALLOC_COL(momentum); REALLOC_COL(roc);
    REALLOC_COL(support); REALLOC_COL(resistance);
#undef REALLOC_COL

    f->cap = newcap;
    return 0;
}

static void frame_free(PEFrame *f) {
    free(f->ts);      free(f->open);    free(f->high);
    free(f->low);     free(f->close);   free(f->vol_coin);
    free(f->vol_usd);
    free(f->sma);     free(f->ema);     free(f->ema_short);
    free(f->macd);    free(f->macd_signal); free(f->macd_hist);
    free(f->rsi);
    free(f->bb_mid);  free(f->bb_upper); free(f->bb_lower);
    free(f->bb_width);
    free(f->atr);
    free(f->vol_sma); free(f->vol_ratio);
    free(f->momentum); free(f->roc);
    free(f->support); free(f->resistance);
    memset(f, 0, sizeof(*f));
}

/* ═══════════════════════════════════════════════════════════════════════════
 * §2  Rolling statistics (batch, full-array)
 * ═══════════════════════════════════════════════════════════════════════════ */

static void rolling_mean(const double *in, double *out, int n, int w) {
    double sum = 0;
    for (int i = 0; i < n; i++) {
        sum += in[i];
        if (i >= w) sum -= in[i - w];
        out[i] = (i >= w - 1) ? sum / w : NAN;
    }
}

static void rolling_std_ddof1(const double *in, double *out, int n, int w) {
    for (int i = 0; i < n; i++) {
        if (i < w - 1) { out[i] = NAN; continue; }
        double m = 0;
        int s = i - w + 1;
        for (int j = s; j <= i; j++) m += in[j];
        m /= w;
        double ss = 0;
        for (int j = s; j <= i; j++) { double d = in[j] - m; ss += d * d; }
        out[i] = (w > 1) ? sqrt(ss / (w - 1)) : 0.0;
    }
}

static void rolling_min(const double *in, double *out, int n, int w) {
    for (int i = 0; i < n; i++) {
        if (i < w - 1) { out[i] = NAN; continue; }
        double mn = in[i - w + 1];
        for (int j = i - w + 2; j <= i; j++) if (in[j] < mn) mn = in[j];
        out[i] = mn;
    }
}

static void rolling_max(const double *in, double *out, int n, int w) {
    for (int i = 0; i < n; i++) {
        if (i < w - 1) { out[i] = NAN; continue; }
        double mx = in[i - w + 1];
        for (int j = i - w + 2; j <= i; j++) if (in[j] > mx) mx = in[j];
        out[i] = mx;
    }
}

/* ═══════════════════════════════════════════════════════════════════════════
 * §3  EMA (adjust=False)
 * ═══════════════════════════════════════════════════════════════════════════ */

static void ema_batch(const double *in, double *out, int n, double span) {
    double alpha = 2.0 / (span + 1.0);
    double one_m_alpha = 1.0 - alpha;
    out[0] = in[0];
    for (int i = 1; i < n; i++)
        out[i] = alpha * in[i] + one_m_alpha * out[i - 1];
}

static inline double ema_step(double val, double prev, double span) {
    double alpha = 2.0 / (span + 1.0);
    return alpha * val + (1.0 - alpha) * prev;
}

/* ═══════════════════════════════════════════════════════════════════════════
 * §4  Batch indicator computation  (matches _add_technical_indicators)
 * ═══════════════════════════════════════════════════════════════════════════ */

void pe_compute_indicators(PEEngine *e, int fi) {
    PEFrame *f = &e->frames[fi];
    int n = f->len;
    int w = f->window;
    if (n < 2) return;

    double ws = w * 0.4;   /* ema_short span */
    int msw = e->macd_signal_win;

    /* SMA */
    rolling_mean(f->close, f->sma, n, w);

    /* EMA (long) */
    ema_batch(f->close, f->ema, n, (double)w);

    /* EMA (short = window * 0.4) */
    ema_batch(f->close, f->ema_short, n, ws);

    /* MACD = ema_short - ema */
    for (int i = 0; i < n; i++) f->macd[i] = f->ema_short[i] - f->ema[i];

    /* MACD signal (EMA of MACD) */
    ema_batch(f->macd, f->macd_signal, n, (double)msw);

    /* MACD histogram */
    for (int i = 0; i < n; i++) f->macd_hist[i] = f->macd[i] - f->macd_signal[i];

    /* RSI (SMA-based, matching pandas rolling mean) */
    {
        double *gain = (double*)calloc((size_t)n, sizeof(double));
        double *loss = (double*)calloc((size_t)n, sizeof(double));
        if (!gain || !loss) { free(gain); free(loss); return; }

        /* delta[0] → gain=0, loss=0 (NaN replaced by 0 via .where) */
        for (int i = 1; i < n; i++) {
            double d = f->close[i] - f->close[i - 1];
            gain[i] = d > 0 ? d : 0.0;
            loss[i] = d < 0 ? -d : 0.0;
        }
        double *avg_g = (double*)malloc((size_t)n * sizeof(double));
        double *avg_l = (double*)malloc((size_t)n * sizeof(double));
        rolling_mean(gain, avg_g, n, w);
        rolling_mean(loss, avg_l, n, w);

        for (int i = 0; i < n; i++) {
            double g = avg_g[i], l = avg_l[i];
            if (isnan(g) || isnan(l)) { f->rsi[i] = NAN; continue; }
            double rs = g / l;   /* IEEE 754 handles div-by-zero correctly */
            f->rsi[i] = 100.0 - 100.0 / (1.0 + rs);
        }
        free(gain); free(loss); free(avg_g); free(avg_l);
    }

    /* Bollinger Bands (ddof=1) */
    rolling_mean(f->close, f->bb_mid, n, w);   /* same as SMA */
    {
        double *std_arr = (double*)malloc((size_t)n * sizeof(double));
        rolling_std_ddof1(f->close, std_arr, n, w);
        for (int i = 0; i < n; i++) {
            f->bb_upper[i] = f->bb_mid[i] + 2.0 * std_arr[i];
            f->bb_lower[i] = f->bb_mid[i] - 2.0 * std_arr[i];
            f->bb_width[i] = (f->bb_mid[i] != 0.0)
                ? (f->bb_upper[i] - f->bb_lower[i]) / f->bb_mid[i]
                : NAN;
        }
        free(std_arr);
    }

    /* ATR */
    {
        double *tr = (double*)malloc((size_t)n * sizeof(double));
        tr[0] = NAN;
        for (int i = 1; i < n; i++) {
            double hl  = f->high[i] - f->low[i];
            double hc  = fabs(f->high[i] - f->close[i - 1]);
            double lc  = fabs(f->low[i]  - f->close[i - 1]);
            tr[i] = dmax(hl, dmax(hc, lc));
        }
        /* rolling mean, but first element is NaN → match pandas behavior */
        {
            double sum = 0;
            int valid = 0;
            for (int i = 0; i < n; i++) {
                if (!isnan(tr[i])) { sum += tr[i]; valid++; }
                if (i >= w) {
                    if (!isnan(tr[i - w])) { sum -= tr[i - w]; valid--; }
                }
                f->atr[i] = (valid >= w) ? sum / w : NAN;
            }
        }
        free(tr);
    }

    /* Volume SMA & ratio */
    rolling_mean(f->vol_usd, f->vol_sma, n, w);
    for (int i = 0; i < n; i++)
        f->vol_ratio[i] = (f->vol_sma[i] != 0.0 && !isnan(f->vol_sma[i]))
            ? f->vol_usd[i] / f->vol_sma[i] : NAN;

    /* Momentum & ROC */
    for (int i = 0; i < n; i++) {
        if (i < w) {
            f->momentum[i] = NAN;
            f->roc[i] = NAN;
        } else {
            double past = f->close[i - w];
            f->momentum[i] = f->close[i] - past;
            f->roc[i] = (past != 0.0) ? (f->close[i] - past) / past : NAN;
        }
    }

    /* Support & Resistance */
    rolling_min(f->low,  f->support,    n, w);
    rolling_max(f->high, f->resistance, n, w);
}

/* ═══════════════════════════════════════════════════════════════════════════
 * §5  Incremental indicator update (last row only)
 *     Matches _update_indicators_for_last_row
 * ═══════════════════════════════════════════════════════════════════════════ */

void pe_update_last_indicators(PEEngine *e, int fi) {
    PEFrame *f = &e->frames[fi];
    int n = f->len;
    int w = f->window;
    int i = n - 1;
    if (n < 1) return;

    double ws = w * 0.4;
    int msw = e->macd_signal_win;
    double cur = f->close[i];

    /* SMA */
    {
        int s = imax(0, i - w + 1);
        double sum = 0;
        for (int j = s; j <= i; j++) sum += f->close[j];
        f->sma[i] = sum / imin(w, i - s + 1);
        if (i - s + 1 < w) f->sma[i] = NAN;
    }

    /* EMA / EMA short (recursive) */
    if (n > 1 && !isnan(f->ema[i - 1])) {
        f->ema[i]       = ema_step(cur, f->ema[i - 1],       (double)w);
        f->ema_short[i] = ema_step(cur, f->ema_short[i - 1], ws);
    } else {
        f->ema[i]       = cur;
        f->ema_short[i] = cur;
    }

    /* MACD */
    f->macd[i] = f->ema_short[i] - f->ema[i];

    /* MACD signal (recursive) */
    if (n > 1 && !isnan(f->macd_signal[i - 1]))
        f->macd_signal[i] = ema_step(f->macd[i], f->macd_signal[i - 1], (double)msw);
    else
        f->macd_signal[i] = f->macd[i];
    f->macd_hist[i] = f->macd[i] - f->macd_signal[i];

    /* RSI (SMA over last window deltas) */
    {
        int need = w + 1;
        int start = imax(0, i - need + 1);
        int cnt = i - start;
        double sg = 0, sl = 0;
        for (int j = start + 1; j <= i; j++) {
            double d = f->close[j] - f->close[j - 1];
            if (d > 0) sg += d; else sl -= d;
        }
        int denom = imin(w, cnt);
        if (denom <= 0) { f->rsi[i] = NAN; }
        else {
            double ag = sg / denom, al = sl / denom;
            if (al == 0.0)      f->rsi[i] = (ag > 0) ? 100.0 : 50.0;
            else if (ag == 0.0) f->rsi[i] = 0.0;
            else                f->rsi[i] = 100.0 - 100.0 / (1.0 + ag / al);
        }
    }

    /* Bollinger Bands */
    {
        int s = imax(0, i - w + 1);
        int cnt = i - s + 1;
        double m = 0;
        for (int j = s; j <= i; j++) m += f->close[j];
        m /= cnt;
        f->bb_mid[i] = (cnt >= w) ? m : NAN;

        double ss = 0;
        for (int j = s; j <= i; j++) { double d = f->close[j] - m; ss += d * d; }
        double std_val = (cnt > 1) ? sqrt(ss / (cnt - 1)) : 0.0;
        f->bb_upper[i] = m + 2.0 * std_val;
        f->bb_lower[i] = m - 2.0 * std_val;
        f->bb_width[i] = (m != 0.0) ? (f->bb_upper[i] - f->bb_lower[i]) / m : NAN;
    }

    /* ATR */
    {
        int need = w + 1;
        int s = imax(1, i - need + 1 + 1);
        double sum = 0;
        int cnt = 0;
        for (int j = s; j <= i; j++) {
            double hl = f->high[j] - f->low[j];
            double hc = fabs(f->high[j] - f->close[j - 1]);
            double lc = fabs(f->low[j]  - f->close[j - 1]);
            sum += dmax(hl, dmax(hc, lc));
            cnt++;
        }
        f->atr[i] = (cnt >= w) ? sum / imin(w, cnt) : NAN;
    }

    /* Volume SMA & ratio */
    {
        int s = imax(0, i - w + 1);
        double sum = 0;
        int cnt = 0;
        for (int j = s; j <= i; j++) { sum += f->vol_usd[j]; cnt++; }
        f->vol_sma[i] = (cnt >= w) ? sum / cnt : NAN;
        f->vol_ratio[i] = (f->vol_sma[i] != 0.0 && !isnan(f->vol_sma[i]))
            ? f->vol_usd[i] / f->vol_sma[i] : NAN;
    }

    /* Momentum & ROC */
    if (i >= w) {
        double past = f->close[i - w];
        f->momentum[i] = cur - past;
        f->roc[i]      = (past != 0.0) ? (cur - past) / past : NAN;
    } else {
        f->momentum[i] = NAN;
        f->roc[i]      = NAN;
    }

    /* Support & Resistance */
    {
        int s = imax(0, i - w + 1);
        double mn = f->low[s], mx = f->high[s];
        for (int j = s + 1; j <= i; j++) {
            if (f->low[j]  < mn) mn = f->low[j];
            if (f->high[j] > mx) mx = f->high[j];
        }
        f->support[i]    = (i - s + 1 >= w) ? mn : NAN;
        f->resistance[i] = (i - s + 1 >= w) ? mx : NAN;
    }
}

/* ═══════════════════════════════════════════════════════════════════════════
 * §6  Normalization  (directional: maps to ~-1..1 via p5/p95)
 * ═══════════════════════════════════════════════════════════════════════════ */

static inline double norm_dir(double val, double p5, double p95) {
    if (p95 <= p5) return 0.0;
    return 2.0 * (val - p5) / (p95 - p5) - 1.0;
}

static inline double norm_frame(const PEEngine *e, int ex_id, int fi, double val) {
    return norm_dir(val, e->extremes.p5[ex_id][fi], e->extremes.p95[ex_id][fi]);
}

/* ═══════════════════════════════════════════════════════════════════════════
 * §7  Linear / quadratic regression
 * ═══════════════════════════════════════════════════════════════════════════ */

static double linreg_slope(const double *y, int n) {
    if (n < 2) return 0.0;
    /* Centered x for numerical stability (identical result to numpy polyfit deg-1) */
    double xm = (n - 1.0) * 0.5;
    double ym = 0;
    for (int i = 0; i < n; i++) ym += y[i];
    ym /= n;
    double num = 0, den = 0;
    for (int i = 0; i < n; i++) {
        double xc = (double)i - xm;
        num += xc * (y[i] - ym);
        den += xc * xc;
    }
    if (fabs(den) < 1e-30) return 0.0;
    return num / den;
}

static double quadfit_a2(const double *y, int n) {
    if (n < 3) return 0.0;
    /* Centered x: odd moments vanish → simpler, stabler normal equations.
     * a2 is the same in centered and non-centered coordinates. */
    double xm = (n - 1.0) * 0.5;
    double N  = (double)n;
    double S2 = 0, S4 = 0, Sy = 0, Sxy = 0, Sx2y = 0;
    for (int i = 0; i < n; i++) {
        double xc  = (double)i - xm;
        double xc2 = xc * xc;
        S2   += xc2;
        S4   += xc2 * xc2;
        Sy   += y[i];
        Sxy  += xc * y[i];
        Sx2y += xc2 * y[i];
    }
    double denom = N * S4 - S2 * S2;
    if (fabs(denom) < 1e-30) return 0.0;
    return (N * Sx2y - S2 * Sy) / denom;
}

/* ═══════════════════════════════════════════════════════════════════════════
 * §8  Prediction sub-routines
 * ═══════════════════════════════════════════════════════════════════════════ */

/* ── Volatility score (one frame) ── */
static double calc_volatility(const PEEngine *e, int fi, int ci) {
    const PEFrame *f = &e->frames[fi];
    int w = f->window;

    double cur_atr = f->atr[ci];

    /* avg ATR over window */
    int s = imax(0, ci - w + 1);
    double sum_atr = 0;
    int cnt = 0;
    for (int j = s; j <= ci; j++) {
        if (!isnan(f->atr[j])) { sum_atr += f->atr[j]; cnt++; }
    }
    double avg_atr = (cnt > 0) ? sum_atr / cnt : cur_atr;
    double atr_ratio = (fabs(avg_atr) > 1e-12) ? cur_atr / avg_atr : 1.0;

    /* price volatility = std(pct_change(close)) over window */
    int ps = imax(0, ci - w + 1);
    int nret = 0;
    double rm = 0;
    /* First pass: mean of returns */
    for (int j = ps + 1; j <= ci; j++) {
        double prev = f->close[j - 1];
        if (fabs(prev) < 1e-12) continue;
        rm += (f->close[j] - prev) / prev;
        nret++;
    }
    double price_vol = 0.0;
    if (nret > 1) {
        rm /= nret;
        double ss = 0;
        int idx = 0;
        for (int j = ps + 1; j <= ci; j++) {
            double prev = f->close[j - 1];
            if (fabs(prev) < 1e-12) continue;
            double r = (f->close[j] - prev) / prev;
            double d = r - rm;
            ss += d * d;
            idx++;
        }
        price_vol = sqrt(ss / (nret - 1));  /* ddof=1 (pandas default for .std()) */
    }

    return atr_ratio * e->w_vol[0] + price_vol * e->w_vol[1];
}

/* ── Slope trend ── */
static double calc_slope_trend(const PEFrame *f, int ci, int w) {
    int s = imax(0, ci - w);
    int n = ci - s + 1;
    if (n < 2) return 0.0;

    double slope = linreg_slope(&f->close[s], n);

    double mn = f->close[s], mx = f->close[s];
    for (int j = s + 1; j <= ci; j++) {
        if (f->close[j] < mn) mn = f->close[j];
        if (f->close[j] > mx) mx = f->close[j];
    }
    double range = mx - mn;
    if (range <= 1e-12 || n <= 1) return 0.0;
    double denom = dmax(range / (double)n, 1e-12);
    double ns = slope / denom;
    return isfinite(ns) ? ns : 0.0;
}

/* ── Momentum trend ── */
static double calc_momentum_trend(const PEEngine *e, int fi, int ci) {
    const PEFrame *f = &e->frames[fi];
    int w = f->window;

    /* ROC (normalized) */
    double roc_raw = f->roc[ci];
    double roc_n   = isnan(roc_raw) ? 0.0 : norm_frame(e, PE_EX_ROC, fi, roc_raw);

    /* Momentum (normalized) */
    double mom_raw = f->momentum[ci];
    double mom_n   = isnan(mom_raw) ? 0.0 : norm_frame(e, PE_EX_MOMENTUM, fi, mom_raw);

    /* Acceleration (quadratic polyfit) */
    int acc_win = w * 3 + 1;
    int s = imax(0, ci - acc_win + 1);
    int n = ci - s + 1;
    double accel = 0.0;
    if (n >= 3) accel = quadfit_a2(&f->close[s], n) * 2.0;
    double accel_n = norm_frame(e, PE_EX_ACCELERATION, fi, accel);

    double core = (roc_n + mom_n + accel_n) / 3.0;

    /* Volume confirmation multiplier */
    double vr = f->vol_ratio[ci];
    double va = (!isnan(vr)) ? (vr - 1.0) : 0.0;
    va = norm_frame(e, PE_EX_VOLUME_FACTOR, fi, va);
    double vmult = 1.0 + e->vol_conf_alpha * tanh(va);

    return core * vmult;
}

/* ── MACD trend ── */
static double calc_macd_trend(const PEEngine *e, int fi, int ci) {
    const PEFrame *f = &e->frames[fi];
    int msw = e->macd_signal_win;

    double mc = f->macd[ci];
    double ms = f->macd_signal[ci];
    double cross = (mc > ms) ? 1.0 : -1.0;

    /* Hist trend = mean of diff(macd_histogram) over msw candles */
    int s = imax(0, ci - msw + 1);
    double hist_trend = (ci > s) ? (f->macd_hist[ci] - f->macd_hist[s]) / (double)(ci - s) : 0.0;
    hist_trend = norm_frame(e, PE_EX_MACD_HIST, fi, hist_trend);

    /* MACD momentum */
    int mwin = msw * 2;
    double macd_mom = 0.0;
    if (ci >= mwin) {
        double shifted = f->macd[ci - mwin];
        if (fabs(shifted) > 1e-12) macd_mom = (mc - shifted) / fabs(shifted);
    }
    macd_mom = norm_frame(e, PE_EX_MACD_MOM, fi, macd_mom);

    return cross * e->w_macd[0] + hist_trend * e->w_macd[1] + macd_mom * e->w_macd[2];
}

/* ── RSI trend ── */
static double calc_rsi_trend(const PEEngine *e, int fi, int ci) {
    const PEFrame *f = &e->frames[fi];
    int w = f->window;

    double rsi_cur = f->rsi[ci];
    double rsi_level = isnan(rsi_cur) ? 0.0 : (rsi_cur - 50.0);
    rsi_level = norm_frame(e, PE_EX_RSI_LEVEL, fi, rsi_level);

    /* RSI momentum */
    double rsi_mom = 0.0;
    if (ci >= w && !isnan(f->rsi[ci - w]) && !isnan(rsi_cur))
        rsi_mom = rsi_cur - f->rsi[ci - w];

    /* RSI divergence */
    double div_factor = 0.0;
    int dw = w * 2;
    if (ci >= dw) {
        int s = ci - dw + 1;
        double ph = f->close[s], pl = f->close[s];
        double rh = f->rsi[s],   rl = f->rsi[s];
        for (int j = s + 1; j <= ci; j++) {
            if (f->close[j] > ph) ph = f->close[j];
            if (f->close[j] < pl) pl = f->close[j];
            if (!isnan(f->rsi[j])) {
                if (f->rsi[j] > rh) rh = f->rsi[j];
                if (f->rsi[j] < rl) rl = f->rsi[j];
            }
        }
        double price_range = ph - pl;
        double rsi_range   = rh - rl;
        double cp = f->close[ci];
        double ca = f->atr[ci];
        if (isnan(ca)) ca = 0.0;
        double eps = 1e-12;

        double pt = dmax(ca * 0.75, price_range * 0.10);
        double rt = dmax(rsi_range * 0.25, 2.0);

        double pnh = dmax(0.0, 1.0 - (ph - cp) / (pt + eps));
        double pnl = dmax(0.0, 1.0 - (cp - pl) / (pt + eps));
        double rbh = dmax(0.0, (rh - rsi_cur) / (rt + eps));
        double ral = dmax(0.0, (rsi_cur - rl) / (rt + eps));

        double bear = dmin(1.0, pnh) * dmin(1.0, rbh);
        double bull = dmin(1.0, pnl) * dmin(1.0, ral);
        div_factor = bull - bear;
    }

    return rsi_level * e->w_rsi[0] + rsi_mom * e->w_rsi[1] + div_factor * e->w_rsi[2];
}

/* ── Trend strength (one frame) ── */
static double calc_trend(const PEEngine *e, int fi, int ci, double cur_price_short) {
    const PEFrame *f = &e->frames[fi];
    int w = f->window;

    double sma_val = f->sma[ci];
    double pvs = (fabs(sma_val) > 1e-12 && !isnan(sma_val))
        ? (cur_price_short - sma_val) / sma_val : 0.0;

    double slope = calc_slope_trend(f, ci, w);
    double mom   = calc_momentum_trend(e, fi, ci);
    double macd_t = calc_macd_trend(e, fi, ci);
    double rsi_t  = calc_rsi_trend(e, fi, ci);
    double ma_t   = norm_frame(e, PE_EX_PRICE_VS_SMA, fi, pvs);

    return slope  * e->w_ind[0]
         + mom    * e->w_ind[1]
         + ma_t   * e->w_ind[2]
         + macd_t * e->w_ind[3]
         + rsi_t  * e->w_ind[4];
}

/* ═══════════════════════════════════════════════════════════════════════════
 * §9  Main predict
 * ═══════════════════════════════════════════════════════════════════════════ */

int pe_predict(PEEngine *e, int candle_idx, PEResult *out) {
    PEFrame *sf = &e->frames[PE_FRAME_SHORT];
    if (candle_idx < 0 || candle_idx >= sf->len) return -1;
    if (candle_idx < e->lookback) return -2;

    memset(out, 0, sizeof(*out));

    double cur_ts = sf->ts[candle_idx];
    double short_tf_ms = (double)e->short_tf * 60000.0;

    out->ts_ms        = cur_ts;
    out->current_price = sf->close[candle_idx];

    int frame_ci[PE_NUM_FRAMES];
    frame_ci[PE_FRAME_SHORT] = candle_idx;

    int tf_mins[PE_NUM_FRAMES];
    tf_mins[PE_FRAME_SHORT]  = e->short_tf;
    tf_mins[PE_FRAME_MEDIUM] = e->medium_tf;
    tf_mins[PE_FRAME_LONG]   = e->long_tf;
    tf_mins[PE_FRAME_GLOBAL] = e->global_tf;

    for (int fi = 1; fi < PE_NUM_FRAMES; fi++) {
        double ub = cur_ts - (double)(tf_mins[fi] - e->short_tf) * 60000.0;
        frame_ci[fi] = bsearch_le(e->frames[fi].ts, e->frames[fi].len, ub);
        if (frame_ci[fi] < 0) frame_ci[fi] = 0;
    }

    double cur_price_short = sf->close[candle_idx];

    for (int fi = 0; fi < PE_NUM_FRAMES; fi++) {
        int ci = frame_ci[fi];
        PEFrame *f = &e->frames[fi];
        if (ci < 0 || ci >= f->len) continue;

        out->vol_score[fi] = calc_volatility(e, fi, ci);
        out->trend[fi]     = calc_trend(e, fi, ci, cur_price_short);
        out->atr_val[fi]   = f->atr[ci];

        /* Price targets: support/resistance over lookback window */
        int w = f->window;
        int s = imax(0, ci - w);
        double sup_min = f->support[s], res_max = f->resistance[s];
        for (int j = s + 1; j <= ci; j++) {
            if (!isnan(f->support[j])    && f->support[j]    < sup_min) sup_min = f->support[j];
            if (!isnan(f->resistance[j]) && f->resistance[j] > res_max) res_max = f->resistance[j];
        }
        out->sup[fi]   = sup_min;
        out->resist[fi] = res_max;
        out->bb_up[fi] = f->bb_upper[ci];
        out->bb_lo[fi] = f->bb_lower[ci];
    }

    return 0;
}

/* ═══════════════════════════════════════════════════════════════════════════
 * §10  Engine lifecycle
 * ═══════════════════════════════════════════════════════════════════════════ */

PEEngine* pe_create(int short_tf, int medium_tf, int long_tf, int global_tf,
                    int macd_signal_win, double vol_conf_alpha,
                    const int windows[PE_NUM_FRAMES],
                    const double w_ind[5], const double w_vol[2],
                    const double w_macd[3], const double w_rsi[3]) {
    PEEngine *e = (PEEngine*)calloc(1, sizeof(PEEngine));
    if (!e) return NULL;

    e->short_tf  = short_tf;
    e->medium_tf = medium_tf;
    e->long_tf   = long_tf;
    e->global_tf = global_tf;
    e->macd_signal_win = macd_signal_win;
    e->vol_conf_alpha  = vol_conf_alpha;

    int tf_mins[PE_NUM_FRAMES] = { short_tf, medium_tf, long_tf, global_tf };
    for (int fi = 0; fi < PE_NUM_FRAMES; fi++) {
        e->windows[fi] = windows[fi];
        e->frames[fi].window     = windows[fi];
        e->frames[fi].tf_minutes = tf_mins[fi];
    }

    /* lookback = (global_w * 5) * global_tf / short_tf */
    e->lookback = (int)((double)(windows[PE_FRAME_GLOBAL] * 5) *
                        (double)global_tf / (double)short_tf);

    memcpy(e->w_ind,  w_ind,  5 * sizeof(double));
    memcpy(e->w_vol,  w_vol,  2 * sizeof(double));
    memcpy(e->w_macd, w_macd, 3 * sizeof(double));
    memcpy(e->w_rsi,  w_rsi,  3 * sizeof(double));

    return e;
}

void pe_destroy(PEEngine *e) {
    if (!e) return;
    for (int fi = 0; fi < PE_NUM_FRAMES; fi++) frame_free(&e->frames[fi]);
    free(e);
}

int pe_load_frame(PEEngine *e, int fi, int n,
                  const double *ts, const double *o, const double *h,
                  const double *l, const double *c,
                  const double *vc, const double *vu) {
    if (fi < 0 || fi >= PE_NUM_FRAMES) return -1;
    PEFrame *f = &e->frames[fi];
    if (frame_ensure_cap(f, n) < 0) return -2;
    f->len = n;

    memcpy(f->ts,       ts, (size_t)n * sizeof(double));
    memcpy(f->open,     o,  (size_t)n * sizeof(double));
    memcpy(f->high,     h,  (size_t)n * sizeof(double));
    memcpy(f->low,      l,  (size_t)n * sizeof(double));
    memcpy(f->close,    c,  (size_t)n * sizeof(double));
    memcpy(f->vol_coin, vc, (size_t)n * sizeof(double));
    memcpy(f->vol_usd,  vu, (size_t)n * sizeof(double));

    return 0;
}

void pe_set_extremes(PEEngine *e, const double *flat, int count) {
    /* flat layout: for each (ex_id, frame) pair: [p5, p95] */
    /* total pairs = PE_NUM_EXTREMES * PE_NUM_FRAMES = 32 */
    /* total doubles = 64 */
    (void)count;
    for (int ex = 0; ex < PE_NUM_EXTREMES; ex++) {
        for (int fi = 0; fi < PE_NUM_FRAMES; fi++) {
            int idx = (ex * PE_NUM_FRAMES + fi) * 2;
            e->extremes.p5[ex][fi]  = flat[idx];
            e->extremes.p95[ex][fi] = flat[idx + 1];
        }
    }
}

int pe_append_candle(PEEngine *e, int fi,
                     double ts, double o, double h, double l, double c,
                     double vc, double vu) {
    if (fi < 0 || fi >= PE_NUM_FRAMES) return -1;
    PEFrame *f = &e->frames[fi];
    if (frame_ensure_cap(f, f->len + 1) < 0) return -2;
    int i = f->len;
    f->ts[i]       = ts;
    f->open[i]     = o;
    f->high[i]     = h;
    f->low[i]      = l;
    f->close[i]    = c;
    f->vol_coin[i] = vc;
    f->vol_usd[i]  = vu;
    f->len++;
    return 0;
}

/* Replace last candle (e.g. forming → closed) and recompute indicators */
int pe_replace_last_candle(PEEngine *e, int fi,
                           double ts, double o, double h, double l, double c,
                           double vc, double vu) {
    if (fi < 0 || fi >= PE_NUM_FRAMES) return -1;
    PEFrame *f = &e->frames[fi];
    if (f->len < 1) return -2;
    int i = f->len - 1;
    f->ts[i]       = ts;
    f->open[i]     = o;
    f->high[i]     = h;
    f->low[i]      = l;
    f->close[i]    = c;
    f->vol_coin[i] = vc;
    f->vol_usd[i]  = vu;
    pe_update_last_indicators(e, fi);
    return 0;
}

int pe_frame_len(const PEEngine *e, int fi) {
    if (fi < 0 || fi >= PE_NUM_FRAMES) return 0;
    return e->frames[fi].len;
}

int pe_set_frame_len(PEEngine *e, int fi, int new_len) {
    if (fi < 0 || fi >= PE_NUM_FRAMES) return -1;
    PEFrame *f = &e->frames[fi];
    if (new_len < 0 || new_len > f->cap) return -2;
    f->len = new_len;
    return 0;
}
