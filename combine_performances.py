#!/usr/bin/env python3
"""
Combine trading performances from all subfolders in trading_performances/ into a single
4-year result, assuming all bots ran on the same stake (equal allocation per coin).

Each subfolder (e.g. 1s_BTC_2021-2023) has best.pdf - the best result for that period/coin.
Data can come from:
  - monthly_returns.json (preferred, generated when running trade_simulator)
  - best.pdf (parsed with PyMuPDF if monthly_returns.json not found)

Output: combined 4-year PDF with monthly returns and drawdown.
"""

import json
import os
import re
from pathlib import Path

import numpy as np
import matplotlib.pyplot as plt
from matplotlib.gridspec import GridSpec
from matplotlib.backends.backend_pdf import PdfPages


TRADING_PERF_DIR = Path(__file__).resolve().parent / "trading_performances"
BEST_PDF = "best.pdf"
MONTHLY_JSON = "monthly_returns.json"
START_BALANCE = 100_000  # Reference start balance for combined result


def parse_folder_name(name: str) -> tuple[str | None, int | None, int | None]:
    """Parse e.g. '1s_BTC_2021-2023' -> ('BTC', 2021, 2023)."""
    m = re.match(r"1s_([A-Z]+)_(\d{4})-(\d{4})", name, re.I)
    if m:
        return m.group(1).upper(), int(m.group(2)), int(m.group(3))
    return None, None, None


def load_from_json(folder: Path) -> dict | None:
    p = folder / MONTHLY_JSON
    if not p.exists():
        return None
    with open(p) as f:
        return json.load(f)


def load_from_pdf(folder: Path) -> dict | None:
    """Extract monthly returns from best.pdf using PyMuPDF (page 2 = monthly returns)."""
    try:
        import fitz  # PyMuPDF
    except ImportError:
        print("PyMuPDF not installed. Install with: pip install PyMuPDF")
        print("Or re-run simulations to generate monthly_returns.json in each folder.")
        return None
    p = folder / BEST_PDF
    if not p.exists():
        return None
    doc = fitz.open(str(p))
    if len(doc) < 2:
        doc.close()
        return None
    page = doc[1]
    # Use blocks with position to preserve order: x-axis labels (months) then bar annotations (pcts)
    blocks = page.get_text("dict")["blocks"]
    month_labels = []
    bar_pcts = []
    for block in blocks:
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                t = span.get("text", "").strip()
                # Month: 2021-01
                mm = re.match(r"^(20\d{2})-(\d{2})$", t)
                if mm:
                    month_labels.append(f"{mm.group(1)}-{mm.group(2)}")
                    continue
                # Percentage: 2.3% or -1.5%
                pp = re.match(r"^(-?\d+\.?\d*)%$", t)
                if pp:
                    try:
                        v = float(pp.group(1))
                        if -100 <= v <= 100:  # Bar values in reasonable range
                            bar_pcts.append(v)
                    except ValueError:
                        pass
    doc.close()
    if len(month_labels) == 0 or len(bar_pcts) == 0:
        return None
    # Align counts: use same length (trim to minimum); bar labels and months should match
    n = min(len(month_labels), len(bar_pcts))
    if len(bar_pcts) > n:
        bar_pcts = bar_pcts[:n]  # First n are bar values (stats box pcts often appear later)
    return {
        "months": month_labels[:n],
        "returns": [round(r, 4) for r in bar_pcts],
    }


def load_performance(folder: Path) -> dict | None:
    data = load_from_json(folder)
    if data and "months" in data and "returns" in data:
        return data
    data = load_from_pdf(folder)
    return data


def collect_all_performances() -> dict[str, list[dict]]:
    """Collect per-coin performance data. Returns {coin: [data1, data2, ...]} ordered by period."""
    by_coin: dict[str, list[tuple[int, int, dict]]] = {}
    for sub in sorted(TRADING_PERF_DIR.iterdir()):
        if not sub.is_dir():
            continue
        coin, y1, y2 = parse_folder_name(sub.name)
        if coin is None:
            continue
        data = load_performance(sub)
        if not data or "months" not in data or "returns" not in data:
            print(f"  Skip {sub.name}: no data")
            continue
        if coin not in by_coin:
            by_coin[coin] = []
        by_coin[coin].append((y1, y2, data))
    # Sort by period start
    for coin in by_coin:
        by_coin[coin].sort(key=lambda x: (x[0], x[1]))
    return {c: [d for _, _, d in by_coin[c]] for c in by_coin}




def build_combined_monthly_returns(by_coin: dict[str, list[dict]]) -> tuple[list[str], list[float]]:
    """
    Combine all coins: for each calendar month, average returns of active coins.
    Assumes equal allocation (25% each when 4 coins active).
    """
    # Per-coin: chain periods -> (month -> return)
    coin_series: dict[str, dict[str, float]] = {}
    for coin, datas in by_coin.items():
        chained = {}
        for d in datas:
            for m, r in zip(d["months"], d["returns"]):
                chained[m] = r
        coin_series[coin] = dict(sorted(chained.items()))
    all_months = set()
    for s in coin_series.values():
        all_months.update(s.keys())
    sorted_months = sorted(all_months)
    combined_returns = []
    for m in sorted_months:
        active = [coin_series[c][m] for c in coin_series if m in coin_series[c]]
        if active:
            avg = sum(active) / len(active)
            combined_returns.append(round(avg, 4))
        else:
            combined_returns.append(0.0)
    return sorted_months, combined_returns


def equity_curve_from_monthly_returns(months: list[str], returns: list[float], start: float) -> list[float]:
    curve = [start]
    for r in returns:
        curve.append(curve[-1] * (1 + r / 100))
    return curve


def drawdown_series(equity: list[float]) -> list[float]:
    peak = equity[0]
    out = []
    for v in equity:
        if v > peak:
            peak = v
        dd = (peak - v) / peak * 100 if peak > 0 else 0
        out.append(dd)
    return out


def plot_combined_report(months: list[str], returns: list[float], equity: list[float], output_path: Path):
    """Generate combined PDF with summary page, monthly returns, and drawdown."""
    dd = drawdown_series(equity)
    num_months = len(months)
    total_ret = (equity[-1] - equity[0]) / equity[0] * 100
    max_dd = max(dd)
    pos_months = sum(1 for r in returns if r > 0)

    fig_width = max(14, num_months * 0.5)
    fig = plt.figure(figsize=(fig_width, 12), constrained_layout=True)
    gs = GridSpec(2, 2, figure=fig, height_ratios=[1.0, 1.0])

    # 1. Monthly Returns Bar Chart
    ax_monthly = fig.add_subplot(gs[0, :])
    colors = ["#2ecc71" if r >= 0 else "#e74c3c" for r in returns]
    bars = ax_monthly.bar(range(num_months), returns, color=colors, alpha=0.8, edgecolor="black", linewidth=0.5)
    for bar, val in zip(bars, returns):
        h = bar.get_height()
        ax_monthly.annotate(
            f"{val:.1f}%",
            xy=(bar.get_x() + bar.get_width() / 2, h),
            xytext=(0, 3 if h >= 0 else -12),
            textcoords="offset points",
            ha="center",
            va="bottom" if h >= 0 else "top",
            fontsize=9,
            fontweight="bold",
        )
    ax_monthly.set_xticks(range(num_months))
    ax_monthly.set_xticklabels(months, rotation=45, ha="right", fontsize=10)
    ax_monthly.axhline(y=0, color="black", linestyle="-", linewidth=1)
    ax_monthly.set_title(
        "Combined Monthly Returns (% profit from 1st to 1st of each month) - All Coins, Equal Allocation",
        fontsize=14,
        fontweight="bold",
        pad=20,
    )
    ax_monthly.set_ylabel("Return (%)", fontsize=12)
    ax_monthly.set_xlabel("Month", fontsize=12)
    ax_monthly.grid(True, alpha=0.3, axis="y")

    total_ret = (equity[-1] - equity[0]) / equity[0] * 100
    stats = (
        f"Avg Monthly Return: {np.mean(returns):.2f}%\n"
        f"Positive Months: {sum(1 for r in returns if r > 0)}/{num_months}\n"
        f"Best Month: {max(returns):.2f}%\n"
        f"Worst Month: {min(returns):.2f}%\n"
        f"Total Return: {total_ret:.2f}%"
    )
    ax_monthly.text(
        0.02, 0.98, stats, transform=ax_monthly.transAxes, va="top", fontsize=11,
        bbox=dict(boxstyle="round", facecolor="white", alpha=0.9, edgecolor="gray"),
    )

    # 2. Drawdown
    ax_dd = fig.add_subplot(gs[1, 0])
    x = np.arange(len(dd))
    ax_dd.fill_between(x, dd, 0, alpha=0.3, color="red")
    ax_dd.plot(x, dd, "r-", linewidth=1)
    ax_dd.set_title("Drawdown (%)", fontsize=14, fontweight="bold")
    ax_dd.set_ylabel("Drawdown (%)", fontsize=12)
    ax_dd.set_xlabel("Month Index", fontsize=12)
    ax_dd.grid(True, alpha=0.3)

    # 3. Equity Curve
    ax_eq = fig.add_subplot(gs[1, 1])
    ax_eq.plot(x, equity, "b-", linewidth=1.5, label="Account Balance")
    ax_eq.axhline(y=START_BALANCE, color="r", linestyle="--", alpha=0.7, label="Starting Balance")
    ax_eq.set_title("Combined Equity Curve", fontsize=14, fontweight="bold")
    ax_eq.set_ylabel("Balance ($)", fontsize=12)
    ax_eq.set_xlabel("Month Index", fontsize=12)
    ax_eq.legend()
    ax_eq.grid(True, alpha=0.3)

    with PdfPages(output_path) as pdf:
        # Page 1: Summary
        fig0 = plt.figure(figsize=(10, 8))
        fig0.suptitle("Combined 4-Year Performance - All Coins, Equal Allocation", fontsize=16, fontweight="bold")
        ax0 = fig0.add_subplot(111)
        ax0.axis("off")
        summary = (
            f"PERFORMANCE SUMMARY (Combined from BTC, ETH, SOL, XRP)\n\n"
            f"Period: {months[0]} to {months[-1]} ({num_months} months)\n\n"
            f"Starting Balance: ${equity[0]:,.2f}\n"
            f"Final Balance: ${equity[-1]:,.2f}\n"
            f"Total Return: {total_ret:.2f}%\n"
            f"Max Drawdown: {max_dd:.2f}%\n\n"
            f"Monthly Stats:\n"
            f"  Avg Monthly Return: {np.mean(returns):.2f}%\n"
            f"  Positive Months: {pos_months}/{num_months} ({pos_months/num_months*100:.1f}%)\n"
            f"  Best Month: {max(returns):.2f}%\n"
            f"  Worst Month: {min(returns):.2f}%\n"
        )
        ax0.text(0.1, 0.5, summary, transform=ax0.transAxes, fontsize=14, verticalalignment="center",
                 fontfamily="monospace", bbox=dict(boxstyle="round", facecolor="lightgray", alpha=0.8))
        pdf.savefig(fig0, dpi=150, bbox_inches="tight")
        plt.close(fig0)
        # Page 2: Monthly returns + drawdown + equity
        pdf.savefig(fig, dpi=150, bbox_inches="tight")
    plt.close(fig)
    print(f"Combined report saved to: {output_path}")


def main():
    print("Scanning trading_performances/...")
    by_coin = collect_all_performances()
    if not by_coin:
        print("No performance data found.")
        return
    print(f"Loaded data for coins: {list(by_coin.keys())}")
    months, returns = build_combined_monthly_returns(by_coin)
    equity = equity_curve_from_monthly_returns(months, returns, START_BALANCE)
    out_path = TRADING_PERF_DIR / "combined_4y_best.pdf"
    plot_combined_report(months, returns, equity, out_path)
    print(f"Combined {len(months)} months, start ${START_BALANCE:,.0f} -> end ${equity[-1]:,.0f}")


if __name__ == "__main__":
    main()
