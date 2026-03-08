#!/usr/bin/env python3
"""
Monte Carlo analysis for market-making strategy evaluation.

Two modes:
  python monte_carlo.py config_btc.ini --json path/to/monthly_returns.json
  python monte_carlo.py config_btc.ini --log btc_log.txt [--sims 10000]
"""

import sys
import re
import os
import json
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Tuple
import configparser
import argparse

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']

FMT_K = lambda v: f'${v / 1e3:.1f}K' if abs(v) >= 1e3 else f'${v:.2f}'
FMT_M = lambda v: f'${v / 1e6:.2f}M' if abs(v) >= 1e6 else FMT_K(v)


# ═══════════════════════════════════════════════════════════════════════════
# Data loading
# ═══════════════════════════════════════════════════════════════════════════

def load_from_json(path: str) -> Dict:
    """Load equity curve and monthly returns from JSON produced by the simulator."""
    print(f'Loading {path} …')
    with open(path) as f:
        raw = json.load(f)

    equity = np.array(raw['equity_curve'], dtype=np.float64)
    indices = np.array(raw['equity_curve_indices'], dtype=np.int64)
    monthly_ret = np.array(raw['returns'], dtype=np.float64)
    months = raw['months']
    start_bal = float(raw['start_balance'])
    final_bal = float(raw.get('final_balance', equity[-1]))

    # Per-trade percentage returns
    prev = np.empty(len(equity))
    prev[0] = start_bal
    prev[1:] = equity[:-1]
    trade_pct = (equity - prev) / prev

    # Aggregate into daily percentage returns
    day_nums = indices // 86400
    unique_days = np.unique(day_nums)
    daily_pct = np.empty(len(unique_days))
    prev_bal = start_bal
    for i, d in enumerate(unique_days):
        mask = day_nums == d
        end_bal = equity[mask][-1]
        daily_pct[i] = (end_bal - prev_bal) / prev_bal
        prev_bal = end_bal

    n_trades = len(equity)
    n_days = len(unique_days)
    total_return = (final_bal / start_bal - 1) * 100

    print(f'  Trades:          {n_trades:,}')
    print(f'  Trading days:    {n_days}')
    print(f'  Months:          {len(months)}')
    print(f'  Start balance:   ${start_bal:,.0f}')
    print(f'  Final balance:   ${final_bal:,.0f}')
    print(f'  Total return:    {total_return:,.1f} %')

    return dict(
        equity=equity, indices=indices,
        trade_pct=trade_pct,
        daily_pct=daily_pct, unique_days=unique_days,
        monthly_ret=monthly_ret, months=months,
        start_bal=start_bal, final_bal=final_bal,
        n_trades=n_trades, n_days=n_days,
        total_return_pct=total_return,
    )


def load_from_log(log_path: str) -> Dict:
    """Parse trades from btc_log.txt (small backtests)."""
    trades: list[dict] = []
    with open(log_path) as f:
        lines = f.readlines()

    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        m = re.search(
            r'Dt (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) CurPx ([\d.]+) '
            r'sz ([-\d.]+) Pos ([-\d.]+) AvPx ([\d.]+) '
            r'Bal ([\d.]+) (limit|trigger_limit|trigger_close|trigger_open) '
            r'pnl: ([-\d.]+)', line)
        if m:
            size = float(m.group(3))
            trades.append(dict(
                timestamp=datetime.strptime(m.group(1) + ':00', '%Y-%m-%d %H:%M:%S'),
                price=float(m.group(2)), size=abs(size),
                side='sell' if size < 0 else 'buy',
                balance=float(m.group(6)), pnl=float(m.group(8)),
                volume=abs(size) * float(m.group(2))))
            i += 1; continue

        sl_tp = re.search(
            r'trade_simulator \d+ (stop_loss|take_profit|timeout)\s*$', line)
        if sl_tp:
            reason = sl_tp.group(1)
            if i + 7 < len(lines):
                dt_match = re.search(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})', lines[i + 1])
                if dt_match:
                    dt = datetime.strptime(dt_match.group(1), '%Y-%m-%d %H:%M:%S')
                    vals: dict = {}
                    for j in range(i + 1, min(i + 9, len(lines))):
                        for tag in ('sz', 'pnl', 'fee', 'bal', 'px', 'vol'):
                            rm = re.search(rf'^\s*{tag}\s+([-\d.]+)', lines[j])
                            if rm and tag not in vals:
                                vals[tag] = float(rm.group(1))
                    sz = vals.get('sz', 0); px = vals.get('px', 0)
                    trades.append(dict(
                        timestamp=dt, price=px, size=abs(sz),
                        side='buy' if sz < 0 else 'sell',
                        balance=vals.get('bal', 0), pnl=vals.get('pnl', 0),
                        volume=abs(sz) * px))
            i += 1; continue
        i += 1

    if not trades:
        raise ValueError(f'No trades found in {log_path}')

    start_bal = trades[0]['balance'] - trades[0].get('pnl', 0)
    balances = np.array([start_bal] + [t['balance'] for t in trades])
    trade_dollar = np.diff(balances)
    trade_pct = trade_dollar / balances[:-1]

    duration_h = (trades[-1]['timestamp'] - trades[0]['timestamp']).total_seconds() / 3600
    daily_groups: dict = {}
    for t in trades:
        d = t['timestamp'].date()
        daily_groups.setdefault(d, []).append(t)

    prev_bal = start_bal
    daily_pct = []
    for d in sorted(daily_groups):
        end_bal = daily_groups[d][-1]['balance']
        daily_pct.append((end_bal - prev_bal) / prev_bal)
        prev_bal = end_bal
    daily_pct = np.array(daily_pct)

    return dict(
        trades=trades, trade_dollar=trade_dollar, trade_pct=trade_pct,
        daily_pct=daily_pct, start_bal=start_bal,
        final_bal=trades[-1]['balance'],
        n_trades=len(trades), n_days=len(daily_pct),
        duration_h=duration_h,
        total_return_pct=(trades[-1]['balance'] / start_bal - 1) * 100,
    )


# ═══════════════════════════════════════════════════════════════════════════
# Monte Carlo engines  (compounding % returns)
# ═══════════════════════════════════════════════════════════════════════════

def compound_bootstrap_mc(returns_pct: np.ndarray,
                          n_periods: int,
                          n_sims: int = 10_000,
                          seed: int = 42) -> Dict:
    """
    Bootstrap resampling with compounding.
    returns_pct: fractional returns (0.01 = 1 %).
    Returns compound growth curves, total return %, max drawdown %.
    """
    rng = np.random.RandomState(seed)
    curves = np.empty((n_sims, n_periods))
    total_ret = np.empty(n_sims)
    max_dd_pct = np.empty(n_sims)
    sharpe = np.empty(n_sims)

    ann_factor = np.sqrt(365.0 / max(1, n_periods) * len(returns_pct))

    for i in range(n_sims):
        sampled = rng.choice(returns_pct, size=n_periods, replace=True)
        growth = np.cumprod(1.0 + sampled)
        curves[i] = growth
        total_ret[i] = (growth[-1] - 1.0) * 100.0
        peak = np.maximum.accumulate(growth)
        dd = (peak - growth) / peak
        max_dd_pct[i] = np.max(dd) * 100.0
        std = np.std(sampled)
        sharpe[i] = (np.mean(sampled) / std * ann_factor) if std > 0 else 0.0

    return dict(curves=curves, total_ret=total_ret,
                max_dd_pct=max_dd_pct, sharpe=sharpe)


def block_compound_bootstrap_mc(returns_pct: np.ndarray,
                                block_size: int,
                                n_periods: int,
                                n_sims: int = 10_000,
                                seed: int = 42) -> Dict:
    """Block bootstrap with compounding (preserves autocorrelation)."""
    rng = np.random.RandomState(seed)
    n = len(returns_pct)
    n_blocks = max(1, n_periods // block_size)
    out_len = n_blocks * block_size

    total_ret = np.empty(n_sims)
    max_dd_pct = np.empty(n_sims)

    for i in range(n_sims):
        parts = []
        for _ in range(n_blocks):
            start = rng.randint(0, max(1, n - block_size))
            parts.append(returns_pct[start:start + block_size])
        sampled = np.concatenate(parts)[:out_len]
        growth = np.cumprod(1.0 + sampled)
        total_ret[i] = (growth[-1] - 1.0) * 100.0
        peak = np.maximum.accumulate(growth)
        dd = (peak - growth) / peak
        max_dd_pct[i] = np.max(dd) * 100.0

    return dict(total_ret=total_ret, max_dd_pct=max_dd_pct)


def projection_mc(returns_pct: np.ndarray,
                  horizons: Dict[str, int],
                  n_sims: int = 10_000,
                  seed: int = 42) -> Dict[str, Dict]:
    """Project compounding returns to different horizons.
    horizons: {label: n_periods}
    """
    rng = np.random.RandomState(seed)
    results = {}
    for label, n_p in horizons.items():
        total_ret = np.empty(n_sims)
        max_dd_pct = np.empty(n_sims)
        for i in range(n_sims):
            sampled = rng.choice(returns_pct, size=n_p, replace=True)
            growth = np.cumprod(1.0 + sampled)
            total_ret[i] = (growth[-1] - 1.0) * 100.0
            peak = np.maximum.accumulate(growth)
            dd = (peak - growth) / peak
            max_dd_pct[i] = np.max(dd) * 100.0
        results[label] = dict(
            total_ret=total_ret, max_dd_pct=max_dd_pct,
            prob_profit=float(np.mean(total_ret > 0)),
            mean_ret=float(np.mean(total_ret)),
            median_ret=float(np.median(total_ret)),
            ret_ci95=(float(np.percentile(total_ret, 2.5)),
                      float(np.percentile(total_ret, 97.5))),
            mean_dd=float(np.mean(max_dd_pct)),
            dd_95=float(np.percentile(max_dd_pct, 95)),
        )
    return results


# ═══════════════════════════════════════════════════════════════════════════
# Risk metrics
# ═══════════════════════════════════════════════════════════════════════════

def var_cvar(pnl_array: np.ndarray, confidence: float = 0.95):
    """VaR and CVaR (Expected Shortfall) on return distribution."""
    sorted_v = np.sort(pnl_array)
    idx = int((1 - confidence) * len(sorted_v))
    var = -sorted_v[idx]
    cvar = -np.mean(sorted_v[:max(idx, 1)])
    return var, cvar


def compute_actual_metrics(equity: np.ndarray, start_bal: float) -> Dict:
    """Compute actual backtest metrics from the equity curve."""
    growth = equity / start_bal
    peak = np.maximum.accumulate(growth)
    dd = (peak - growth) / peak
    max_dd = np.max(dd) * 100

    daily_rets = np.diff(equity) / equity[:-1]
    sharpe_ann = np.mean(daily_rets) / np.std(daily_rets) * np.sqrt(365) if np.std(daily_rets) > 0 else 0
    sortino_denom = np.std(daily_rets[daily_rets < 0]) if np.any(daily_rets < 0) else 1e-10
    sortino = np.mean(daily_rets) / sortino_denom * np.sqrt(365)

    total_ret = (equity[-1] / start_bal - 1) * 100
    n_years = len(equity) / 365.0
    cagr = ((equity[-1] / start_bal) ** (1 / max(n_years, 0.01)) - 1) * 100
    calmar = cagr / max(max_dd, 0.01)

    return dict(max_dd=max_dd, sharpe=sharpe_ann, sortino=sortino,
                cagr=cagr, calmar=calmar, total_ret=total_ret)


# ═══════════════════════════════════════════════════════════════════════════
# Plotting helpers
# ═══════════════════════════════════════════════════════════════════════════

BAND_SPECS = [
    (1, 99, 0.08, '1–99 %'),
    (5, 95, 0.13, '5–95 %'),
    (10, 90, 0.18, '10–90 %'),
    (25, 75, 0.28, '25–75 %'),
]


def _plot_growth_fan(ax, curves, actual_growth, xlabel, title,
                     color='#1f77b4'):
    """Fan chart of compound growth factor (1.0 = breakeven)."""
    n = curves.shape[1]
    x = np.arange(n)
    for lo, hi, alpha, label in BAND_SPECS:
        p_lo = np.percentile(curves, lo, axis=0)
        p_hi = np.percentile(curves, hi, axis=0)
        ax.fill_between(x, (p_lo - 1) * 100, (p_hi - 1) * 100,
                        alpha=alpha, color=color, label=label)
    med = np.percentile(curves, 50, axis=0)
    ax.plot(x, (med - 1) * 100, color=color, lw=2, label='Median')
    if actual_growth is not None and len(actual_growth) == n:
        ax.plot(x, (actual_growth - 1) * 100, color='red', lw=1.5,
                ls='--', label='Actual')
    ax.axhline(0, color='black', lw=0.5)
    ax.set_xlabel(xlabel)
    ax.set_ylabel('Cumulative Return (%)')
    ax.set_title(title)
    ax.legend(loc='upper left', fontsize=7)
    ax.grid(True, alpha=0.3)


def _plot_hist(ax, data, title, xlabel, unit='%',
               mean_color='green', pct_line=None, zero_line=True):
    ax.hist(data, bins=100, density=True, alpha=0.7, color='steelblue',
            edgecolor='white', linewidth=0.3)
    if zero_line:
        ax.axvline(0, color='red', lw=1.2, ls='--')
    m, md = np.mean(data), np.median(data)
    ax.axvline(m, color=mean_color, lw=1.3,
               label=f'Mean: {m:.2f}{unit}')
    ax.axvline(md, color='orange', lw=1.3,
               label=f'Median: {md:.2f}{unit}')
    if pct_line:
        v = np.percentile(data, pct_line)
        ax.axvline(v, color='darkred', lw=1.2, ls='--',
                   label=f'{pct_line}th pct: {v:.2f}{unit}')
    ax.set_title(title)
    ax.set_xlabel(xlabel)
    ax.set_ylabel('Density')
    ax.legend(fontsize=7)
    ax.grid(True, alpha=0.3)


# ═══════════════════════════════════════════════════════════════════════════
# Report for JSON mode (large backtest)
# ═══════════════════════════════════════════════════════════════════════════

def generate_json_report(data: Dict, daily_res: Dict, daily_block: Dict,
                         monthly_res: Dict, proj_daily: Dict,
                         proj_monthly: Dict, actual_m: Dict,
                         save_path: str, n_sims: int):
    with PdfPages(save_path) as pdf:
        # ════════════════  PAGE 1: Daily MC  ════════════════
        fig, axes = plt.subplots(3, 2, figsize=(16, 20))
        fig.suptitle(
            f'Monte Carlo — Daily Level  |  {data["n_trades"]:,} trades, '
            f'{data["n_days"]} days, {n_sims:,} sims',
            fontsize=14, fontweight='bold', y=0.995)
        fig.subplots_adjust(hspace=0.35, wspace=0.30)

        # Actual daily growth
        actual_daily_growth = np.cumprod(1.0 + data['daily_pct'])

        _plot_growth_fan(axes[0, 0], daily_res['curves'], actual_daily_growth,
                         'Day', 'Bootstrap Equity Curves (daily)')

        prob = np.mean(daily_res['total_ret'] > 0) * 100
        _plot_hist(axes[0, 1], daily_res['total_ret'],
                   f'Total Return Distribution  (P(profit) = {prob:.1f} %)',
                   'Total Return (%)')

        _plot_hist(axes[1, 0], daily_res['max_dd_pct'],
                   'Max Drawdown Distribution',
                   'Max Drawdown (%)', mean_color='red',
                   pct_line=95, zero_line=False)

        s = daily_res['sharpe']
        s_clean = s[np.isfinite(s)]
        _plot_hist(axes[1, 1], s_clean,
                   'Sharpe Ratio Distribution (annualised)',
                   'Sharpe Ratio', unit='')

        # Simple vs Block bootstrap
        ax5 = axes[2, 0]
        ax5.hist(daily_res['total_ret'], bins=80, density=True, alpha=0.5,
                 color='steelblue', label='Simple', edgecolor='white', lw=0.3)
        ax5.hist(daily_block['total_ret'], bins=80, density=True, alpha=0.5,
                 color='coral', label='Block', edgecolor='white', lw=0.3)
        ax5.axvline(0, color='black', lw=0.8)
        ax5.set_title('Simple vs Block Bootstrap — Total Return')
        ax5.set_xlabel('Total Return (%)')
        ax5.set_ylabel('Density')
        ax5.legend(fontsize=8)
        ax5.grid(True, alpha=0.3)

        # Per-day return distribution
        ax6 = axes[2, 1]
        dr = data['daily_pct'] * 100
        ax6.hist(dr, bins=80, density=True, alpha=0.7,
                 color='mediumpurple', edgecolor='white', lw=0.3)
        ax6.axvline(0, color='red', lw=1, ls='--')
        win_rate = np.mean(dr > 0) * 100
        ax6.axvline(np.mean(dr), color='green', lw=1.2,
                    label=f'Mean: {np.mean(dr):.3f} %')
        ax6.set_title(f'Daily Return Distribution  (Win days {win_rate:.1f} %)')
        ax6.set_xlabel('Daily Return (%)')
        ax6.set_ylabel('Density')
        ax6.legend(fontsize=8)
        ax6.grid(True, alpha=0.3)

        pdf.savefig(fig, bbox_inches='tight')
        plt.close(fig)

        # ════════════════  PAGE 2: Monthly MC  ════════════════
        fig2, axes2 = plt.subplots(2, 2, figsize=(16, 14))
        fig2.suptitle(
            f'Monte Carlo — Monthly Level  |  {len(data["months"])} months',
            fontsize=14, fontweight='bold', y=0.995)
        fig2.subplots_adjust(hspace=0.40, wspace=0.30)

        # Monthly returns bar chart
        ax_mb = axes2[0, 0]
        mr = data['monthly_ret']
        colors = ['#2ca02c' if v >= 0 else '#d62728' for v in mr]
        ax_mb.bar(range(len(mr)), mr, color=colors, alpha=0.85,
                  edgecolor='white', lw=0.5)
        ax_mb.set_xticks(range(len(mr)))
        ax_mb.set_xticklabels(data['months'], rotation=60, fontsize=6, ha='right')
        ax_mb.axhline(0, color='black', lw=0.5)
        pos_months = np.sum(mr > 0)
        ax_mb.set_title(f'Monthly Returns  (positive {pos_months}/{len(mr)}, '
                        f'avg {np.mean(mr):.1f} %)')
        ax_mb.set_ylabel('Return (%)')
        ax_mb.grid(True, alpha=0.3, axis='y')

        # Monthly MC total return distribution
        m_prob = np.mean(monthly_res['total_ret'] > 0) * 100
        _plot_hist(axes2[0, 1], monthly_res['total_ret'],
                   f'Monthly MC Total Return  (P(profit) = {m_prob:.1f} %)',
                   'Total Return (%)')

        # Monthly MC max drawdown
        _plot_hist(axes2[1, 0], monthly_res['max_dd_pct'],
                   'Monthly MC Max Drawdown',
                   'Max Drawdown (%)', mean_color='red',
                   pct_line=95, zero_line=False)

        # Monthly return distribution (histogram of 26 values)
        ax_mh = axes2[1, 1]
        ax_mh.hist(mr, bins=max(8, len(mr) // 2), density=True, alpha=0.7,
                   color='#ff7f0e', edgecolor='white', lw=0.5)
        ax_mh.axvline(0, color='red', lw=1, ls='--')
        ax_mh.axvline(np.mean(mr), color='green', lw=1.3,
                      label=f'Mean: {np.mean(mr):.2f} %')
        ax_mh.axvline(np.median(mr), color='orange', lw=1.3,
                      label=f'Median: {np.median(mr):.2f} %')
        ax_mh.set_title('Monthly Return Distribution')
        ax_mh.set_xlabel('Monthly Return (%)')
        ax_mh.set_ylabel('Density')
        ax_mh.legend(fontsize=8)
        ax_mh.grid(True, alpha=0.3)

        pdf.savefig(fig2, bbox_inches='tight')
        plt.close(fig2)

        # ════════════════  PAGE 3: Projections  ════════════════
        fig3, axes3 = plt.subplots(2, 2, figsize=(16, 14))
        fig3.suptitle('Projections & Risk Metrics', fontsize=14,
                      fontweight='bold', y=0.995)
        fig3.subplots_adjust(hspace=0.40, wspace=0.30)

        # Daily projection: mean return & CI
        ax_dp = axes3[0, 0]
        labels_d = list(proj_daily.keys())
        means_d = [proj_daily[k]['mean_ret'] for k in labels_d]
        lo_d = [proj_daily[k]['ret_ci95'][0] for k in labels_d]
        hi_d = [proj_daily[k]['ret_ci95'][1] for k in labels_d]
        x_d = range(len(labels_d))
        ax_dp.bar(x_d, means_d, color='#1f77b4', alpha=0.7,
                  edgecolor='white', lw=0.5)
        ax_dp.errorbar(x_d, means_d,
                       yerr=[np.array(means_d) - np.array(lo_d),
                             np.array(hi_d) - np.array(means_d)],
                       fmt='none', color='black', capsize=5, lw=1.5)
        ax_dp.set_xticks(x_d)
        ax_dp.set_xticklabels(labels_d, fontsize=8)
        ax_dp.set_ylabel('Total Return (%)')
        ax_dp.set_title('Daily MC — Projected Return by Horizon')
        ax_dp.grid(True, alpha=0.3, axis='y')
        for xi, m in zip(x_d, means_d):
            ax_dp.text(xi, m + (max(means_d) * 0.02), f'{m:.0f}%',
                       ha='center', va='bottom', fontsize=8, fontweight='bold')

        # Daily projection: P(profit)
        ax_pp = axes3[0, 1]
        probs_d = [proj_daily[k]['prob_profit'] * 100 for k in labels_d]
        bars = ax_pp.bar(x_d, probs_d, color='#2ca02c', alpha=0.8,
                         edgecolor='white', lw=0.5)
        ax_pp.set_xticks(x_d)
        ax_pp.set_xticklabels(labels_d, fontsize=8)
        ax_pp.set_ylabel('P(Profit) %')
        ax_pp.set_title('Probability of Profit by Horizon')
        ax_pp.axhline(50, color='red', lw=0.8, ls='--')
        for bar, p in zip(bars, probs_d):
            ax_pp.text(bar.get_x() + bar.get_width() / 2,
                       bar.get_height() + 0.5,
                       f'{p:.1f}%', ha='center', va='bottom', fontsize=8)
        ax_pp.grid(True, alpha=0.3, axis='y')

        # Daily projection: DD 95th percentile
        ax_dd = axes3[1, 0]
        dds_d = [proj_daily[k]['dd_95'] for k in labels_d]
        ax_dd.bar(x_d, dds_d, color='salmon', alpha=0.8,
                  edgecolor='white', lw=0.5)
        ax_dd.set_xticks(x_d)
        ax_dd.set_xticklabels(labels_d, fontsize=8)
        ax_dd.set_ylabel('Max Drawdown (%)')
        ax_dd.set_title('95th Percentile Max Drawdown by Horizon')
        for xi, dd_v in zip(x_d, dds_d):
            ax_dd.text(xi, dd_v + 0.2, f'{dd_v:.1f}%',
                       ha='center', va='bottom', fontsize=8)
        ax_dd.grid(True, alpha=0.3, axis='y')

        # Summary table
        ax_tbl = axes3[1, 1]
        ax_tbl.axis('off')

        var95_d, cvar95_d = var_cvar(daily_res['total_ret'])
        var95_m, cvar95_m = var_cvar(monthly_res['total_ret'])

        rows = [
            ['Total Return (actual)',  f'{data["total_return_pct"]:,.1f} %'],
            ['CAGR',                   f'{actual_m["cagr"]:.1f} %'],
            ['Max Drawdown (actual)',   f'{actual_m["max_dd"]:.2f} %'],
            ['Sharpe (actual)',         f'{actual_m["sharpe"]:.2f}'],
            ['Sortino (actual)',        f'{actual_m["sortino"]:.2f}'],
            ['Calmar (actual)',         f'{actual_m["calmar"]:.2f}'],
            ['', ''],
            ['Daily MC Mean Return',   f'{np.mean(daily_res["total_ret"]):.1f} %'],
            ['Daily MC 95% CI',        f'[{np.percentile(daily_res["total_ret"], 2.5):.0f}%, '
                                       f'{np.percentile(daily_res["total_ret"], 97.5):.0f}%]'],
            ['Daily MC VaR 95%',       f'{var95_d:.1f} %'],
            ['Daily MC CVaR 95%',      f'{cvar95_d:.1f} %'],
            ['', ''],
            ['Monthly MC Mean Return', f'{np.mean(monthly_res["total_ret"]):.1f} %'],
            ['Win Rate (daily)',       f'{np.mean(data["daily_pct"] > 0) * 100:.1f} %'],
            ['Win Rate (monthly)',     f'{np.sum(data["monthly_ret"] > 0)}/{len(data["monthly_ret"])}'],
            ['# Trades',              f'{data["n_trades"]:,}'],
            ['# Days',                f'{data["n_days"]}'],
            ['Start Balance',         FMT_M(data["start_bal"])],
            ['Final Balance',         FMT_M(data["final_bal"])],
        ]

        tbl = ax_tbl.table(
            cellText=[[r[1]] for r in rows],
            rowLabels=[r[0] for r in rows],
            colLabels=['Value'],
            loc='center', cellLoc='center')
        tbl.auto_set_font_size(False)
        tbl.set_fontsize(9)
        tbl.scale(1.15, 1.4)
        for key, cell in tbl.get_celld().items():
            if key[0] == 0:
                cell.set_facecolor('#4472C4')
                cell.set_text_props(color='white', fontweight='bold')
            if key[1] == -1:
                cell.set_text_props(fontweight='bold', ha='right')
        ax_tbl.set_title('Summary', fontsize=13, fontweight='bold', pad=15)

        pdf.savefig(fig3, bbox_inches='tight')
        plt.close(fig3)

        # ════════════════  PAGE 4: Actual backtest analysis  ════════════════
        fig4, axes4 = plt.subplots(2, 2, figsize=(16, 14))
        fig4.suptitle('Backtest Analysis', fontsize=14,
                      fontweight='bold', y=0.995)
        fig4.subplots_adjust(hspace=0.35, wspace=0.30)

        # Actual equity curve
        ax_eq = axes4[0, 0]
        eq = data['equity']
        x_eq = np.arange(len(eq))
        ax_eq.plot(x_eq, eq, color='#1f77b4', lw=0.8)
        ax_eq.set_xlabel('Trade #')
        ax_eq.set_ylabel('Balance ($)')
        ax_eq.set_title('Equity Curve')
        ax_eq.grid(True, alpha=0.3)

        # Actual drawdown curve
        ax_ddc = axes4[0, 1]
        growth = eq / data['start_bal']
        peak = np.maximum.accumulate(growth)
        dd_series = (peak - growth) / peak * 100
        ax_ddc.fill_between(x_eq, 0, dd_series, color='red', alpha=0.4)
        ax_ddc.set_xlabel('Trade #')
        ax_ddc.set_ylabel('Drawdown (%)')
        ax_ddc.set_title(f'Drawdown  (max {np.max(dd_series):.2f} %)')
        ax_ddc.invert_yaxis()
        ax_ddc.grid(True, alpha=0.3)

        # Rolling 30-day Sharpe
        ax_rs = axes4[1, 0]
        dp = data['daily_pct']
        window = min(30, len(dp) // 3)
        if window >= 5:
            rolling_mean = pd.Series(dp).rolling(window).mean()
            rolling_std = pd.Series(dp).rolling(window).std()
            rolling_sharpe = (rolling_mean / rolling_std * np.sqrt(365)).dropna()
            ax_rs.plot(rolling_sharpe.values, color='mediumpurple', lw=0.8)
            ax_rs.axhline(0, color='red', lw=0.8, ls='--')
            ax_rs.axhline(np.mean(rolling_sharpe.dropna()), color='green', lw=1,
                          label=f'Mean: {np.mean(rolling_sharpe.dropna()):.2f}')
            ax_rs.set_title(f'Rolling {window}-day Sharpe Ratio')
            ax_rs.set_xlabel('Day')
            ax_rs.set_ylabel('Sharpe')
            ax_rs.legend(fontsize=8)
            ax_rs.grid(True, alpha=0.3)

        # Risk of ruin: P(DD > X%)
        ax_rr = axes4[1, 1]
        dd_thresholds = np.linspace(0, np.percentile(daily_res['max_dd_pct'], 99.5), 50)
        pruin = [np.mean(daily_res['max_dd_pct'] > t) * 100 for t in dd_thresholds]
        ax_rr.plot(dd_thresholds, pruin, color='#d62728', lw=2)
        ax_rr.set_xlabel('Drawdown Threshold (%)')
        ax_rr.set_ylabel('P(DD > threshold) %')
        ax_rr.set_title('Risk of Ruin Curve (MC)')
        ax_rr.grid(True, alpha=0.3)
        actual_dd_val = actual_m['max_dd']
        ax_rr.axvline(actual_dd_val, color='blue', lw=1.2, ls='--',
                      label=f'Actual DD: {actual_dd_val:.2f}%')
        ax_rr.legend(fontsize=8)

        pdf.savefig(fig4, bbox_inches='tight')
        plt.close(fig4)

    print(f'Report saved to: {save_path}')


# ═══════════════════════════════════════════════════════════════════════════
# Main entry points
# ═══════════════════════════════════════════════════════════════════════════

def run_json(json_path: str, n_sims: int = 10_000):
    print('=' * 65)
    print('MONTE CARLO ANALYSIS  (JSON mode — large backtest)')
    print('=' * 65)

    data = load_from_json(json_path)
    daily_pct = data['daily_pct']
    monthly_pct = data['monthly_ret'] / 100.0   # convert % → fraction

    # Actual metrics from daily equity
    actual_daily_growth = np.cumprod(1.0 + daily_pct)
    actual_equity_daily = actual_daily_growth * data['start_bal']
    actual_m = compute_actual_metrics(actual_equity_daily, data['start_bal'])

    # ── Daily MC ──
    n_days = data['n_days']
    print(f'\n[1/5] Daily bootstrap ({n_sims:,} sims, {n_days} days) …')
    daily_res = compound_bootstrap_mc(daily_pct, n_days, n_sims)

    block_sz = max(5, min(30, n_days // 10))
    print(f'[2/5] Daily block bootstrap (block={block_sz}) …')
    daily_block = block_compound_bootstrap_mc(daily_pct, block_sz, n_days, n_sims)

    # ── Monthly MC ──
    n_months = len(monthly_pct)
    print(f'[3/5] Monthly bootstrap ({n_months} months) …')
    monthly_res = compound_bootstrap_mc(monthly_pct, n_months, n_sims)

    # ── Projections (daily) ──
    horizons_daily = {
        f'{n_days}d (actual)': n_days,
        '1 year': 365,
        '2 years': 730,
        '3 years': 1095,
        '5 years': 1825,
    }
    print(f'[4/5] Daily projections …')
    proj_daily = projection_mc(daily_pct, horizons_daily, n_sims)

    # ── Projections (monthly) ──
    horizons_monthly = {
        f'{n_months}m (actual)': n_months,
        '1 year': 12,
        '2 years': 24,
        '3 years': 36,
        '5 years': 60,
    }
    print(f'[5/5] Monthly projections …')
    proj_monthly = projection_mc(monthly_pct, horizons_monthly, n_sims)

    # ── Print results ──
    pnl_d = daily_res['total_ret']
    dd_d = daily_res['max_dd_pct']
    s_d = daily_res['sharpe']
    s_clean = s_d[np.isfinite(s_d)]
    var95, cvar95 = var_cvar(pnl_d)

    print('\n' + '=' * 65)
    print('RESULTS — DAILY LEVEL')
    print('=' * 65)
    print(f'Actual total return:  {data["total_return_pct"]:,.1f} %')
    print(f'Actual max drawdown:  {actual_m["max_dd"]:.2f} %')
    print(f'Actual CAGR:          {actual_m["cagr"]:.1f} %')
    print(f'Actual Sharpe:        {actual_m["sharpe"]:.2f}')
    print(f'Actual Sortino:       {actual_m["sortino"]:.2f}')
    print(f'Actual Calmar:        {actual_m["calmar"]:.2f}')
    print()
    print(f'MC P(Profit):         {np.mean(pnl_d > 0) * 100:.1f} %')
    print(f'MC Mean Return:       {np.mean(pnl_d):.1f} %')
    print(f'MC Median Return:     {np.median(pnl_d):.1f} %')
    print(f'MC 95% CI:            [{np.percentile(pnl_d, 2.5):.0f} %, '
          f'{np.percentile(pnl_d, 97.5):.0f} %]')
    print(f'MC Mean Max DD:       {np.mean(dd_d):.2f} %')
    print(f'MC 95th pct DD:       {np.percentile(dd_d, 95):.2f} %')
    print(f'MC VaR 95%:           {var95:.1f} %')
    print(f'MC CVaR 95%:          {cvar95:.1f} %')
    print(f'MC Mean Sharpe:       {np.mean(s_clean):.2f}')

    print('\n--- Daily Projections ---')
    for label in horizons_daily:
        p = proj_daily[label]
        print(f'  {label:>16s}: '
              f'mean={p["mean_ret"]:>8.0f}%  '
              f'P(profit)={p["prob_profit"] * 100:5.1f}%  '
              f'DD95={p["dd_95"]:>6.1f}%  '
              f'CI95=[{p["ret_ci95"][0]:.0f}%, {p["ret_ci95"][1]:.0f}%]')

    print('\n--- Monthly Projections ---')
    for label in horizons_monthly:
        p = proj_monthly[label]
        print(f'  {label:>16s}: '
              f'mean={p["mean_ret"]:>8.0f}%  '
              f'P(profit)={p["prob_profit"] * 100:5.1f}%  '
              f'DD95={p["dd_95"]:>6.1f}%  '
              f'CI95=[{p["ret_ci95"][0]:.0f}%, {p["ret_ci95"][1]:.0f}%]')

    # Save PDF
    parent_dir = os.path.dirname(json_path) or '.'
    ts = int(datetime.now().timestamp())
    report_path = os.path.join(parent_dir, f'monte_carlo_{ts}.pdf')
    generate_json_report(data, daily_res, daily_block, monthly_res,
                         proj_daily, proj_monthly, actual_m,
                         report_path, n_sims)

    return data, daily_res, monthly_res, proj_daily, proj_monthly


def run_log(log_path: str, n_sims: int = 10_000):
    """Run MC from log file (small backtest — additive $ returns)."""
    print('=' * 65)
    print('MONTE CARLO ANALYSIS  (log-file mode)')
    print('=' * 65)

    data = load_from_log(log_path)
    returns = data['trade_dollar']
    start_bal = data['start_bal']

    print(f'Parsed {data["n_trades"]} trades, {data["n_days"]} days')
    print(f'Start: ${start_bal:,.2f}  Final: ${data["final_bal"]:,.2f}')
    print(f'Per-trade:  mean=${np.mean(returns):.4f}  std=${np.std(returns):.4f}')
    print(f'Actual P&L: ${np.sum(returns):.2f}')

    from monte_carlo import bootstrap_mc as _bmc  # noqa: reuse existing additive logic
    # Inline additive bootstrap for log mode
    rng = np.random.RandomState(42)
    n_t = len(returns)
    total_pnl = np.empty(n_sims)
    max_dd = np.empty(n_sims)
    for i in range(n_sims):
        sampled = rng.choice(returns, size=n_t, replace=True)
        cum = np.cumsum(sampled)
        total_pnl[i] = cum[-1]
        peak = np.maximum.accumulate(cum)
        max_dd[i] = np.max(peak - cum)

    pnl = total_pnl
    print(f'\nP(Profit): {np.mean(pnl > 0) * 100:.1f}%')
    print(f'Mean P&L:  ${np.mean(pnl):.2f}')
    print(f'95% CI:    [${np.percentile(pnl, 2.5):.2f}, ${np.percentile(pnl, 97.5):.2f}]')

    out_dir = os.path.join('trading_performances',
                           settings.get('SEC_CANDLES', 'unknown').replace('.csv', ''))
    os.makedirs(out_dir, exist_ok=True)
    ts = int(datetime.now().timestamp())
    print(f'Results printed above — use --json for full PDF report')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Monte Carlo analysis')
    parser.add_argument('config', help='Config file (e.g. config_btc.ini)')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--json', default=None,
                       help='Path to monthly_returns.json (large backtests)')
    group.add_argument('--log', default=None,
                       help='Path to btc_log.txt (small backtests)')
    parser.add_argument('--sims', type=int, default=10_000,
                        help='Number of MC simulations (default 10000)')
    args = parser.parse_args()

    if args.json:
        run_json(args.json, n_sims=args.sims)
    else:
        run_log(args.log, n_sims=args.sims)
