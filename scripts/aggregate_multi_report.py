#!/usr/bin/env python3
"""
Aggregate results from a multi-coin backtest run into:
  - aggregate_table.csv
  - aggregate_summary.json
  - aggregate_report.pdf

Usage:
    python scripts/aggregate_multi_report.py \
        --multi-run-dir multi_run_1777960000/ \
        [--perf-root trading_performances] \
        [--out-dir <multi-run-dir>/aggregate/] \
        [--top-n 30] \
        [--equally-weighted-cap-per-coin 1.0]
"""

import argparse
import glob
import json
import os
import sys
import warnings
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages

# ── helpers from combine_performances (re-implemented without modifying that file) ──

def equity_curve_from_monthly_returns(returns: list[float], start: float = 100_000.0) -> list[float]:
    curve = [start]
    for r in returns:
        curve.append(curve[-1] * (1 + r / 100.0))
    return curve


def drawdown_series(equity: list[float]) -> list[float]:
    peak = equity[0]
    out = []
    for v in equity:
        if v > peak:
            peak = v
        out.append((peak - v) / peak * 100.0 if peak > 0 else 0.0)
    return out


# ── data loading ────────────────────────────────────────────────────────────────

def load_summary(multi_run_dir: Path) -> dict:
    p = multi_run_dir / "summary.json"
    if not p.exists():
        sys.exit(f"ERROR: summary.json not found at {p}")
    with open(p) as f:
        return json.load(f)


def find_monthly_returns(coin: str, perf_root: Path) -> list[dict] | None:
    """
    Try to locate monthly_returns.json for a coin.
    First tries exact match perf_root/<coin>/monthly_returns.json,
    then falls back to glob perf_root/*<coin>*/monthly_returns.json.
    Returns list of dicts or None.
    """
    exact = perf_root / coin / "monthly_returns.json"
    if exact.exists():
        with open(exact) as f:
            return json.load(f)

    matches = sorted(glob.glob(str(perf_root / f"*{coin}*" / "monthly_returns.json")))
    if matches:
        with open(matches[0]) as f:
            return json.load(f)

    return None


def parse_monthly_returns(raw: list[dict]) -> dict[str, float]:
    """
    Accept either:
      [{"month": "2024-01", "return_pct": 5.3, ...}, ...]   ← preferred
      {"months": [...], "returns": [...]}                    ← combine_performances format
    Returns {month_str: return_pct}.
    """
    if isinstance(raw, list):
        result = {}
        for entry in raw:
            month = entry.get("month") or entry.get("month_str")
            ret = entry.get("return_pct") or entry.get("return") or entry.get("monthly_return_pct")
            if month and ret is not None:
                result[str(month)] = float(ret)
        return result
    if isinstance(raw, dict) and "months" in raw and "returns" in raw:
        return {m: float(r) for m, r in zip(raw["months"], raw["returns"])}
    return {}


# ── metrics extraction ───────────────────────────────────────────────────────────

def extract_metrics(result: dict) -> dict:
    """
    Pull standardised metrics out of a single result entry from summary.json.
    Handles both nested {"metrics": {...}} and flat keys.
    """
    m = result.get("metrics") or result
    sb = float(str(m.get("starting_balance", 0)).replace(",", "") or 0)
    fb = float(str(m.get("final_balance", 0)).replace(",", "") or 0)
    total_pnl = float(str(m.get("total_pnl", m.get("total_pnl_usd", 0))).replace(",", "") or 0)
    if total_pnl == 0 and sb and fb:
        total_pnl = fb - sb
    total_return_pct = (fb - sb) / sb * 100.0 if sb else None
    if total_return_pct is None and m.get("total_return_pct") is not None:
        total_return_pct = float(m["total_return_pct"])
    return {
        "total_return_pct": total_return_pct,
        "total_pnl_usd": total_pnl,
        "max_drawdown_pct": _f(m.get("max_drawdown_pct", m.get("max_drawdown"))),
        "win_rate_pct": _f(m.get("win_rate_pct", m.get("win_rate"))),
        "total_trades": _i(m.get("total_trades")),
        "fees_usd": _f(m.get("fees_usd", m.get("fees"))),
        "sharpe": _f(m.get("sharpe", m.get("sharpe_ratio"))),
        "profit_factor": _f(m.get("profit_factor")),
    }


def _f(v) -> float | None:
    if v is None:
        return None
    try:
        return float(str(v).replace(",", ""))
    except (ValueError, TypeError):
        return None


def _i(v) -> int | None:
    f = _f(v)
    return int(f) if f is not None else None


# ── build dataframe ──────────────────────────────────────────────────────────────

def build_coin_df(summary: dict) -> pd.DataFrame:
    rows = []
    for r in summary.get("results", []):
        coin = r.get("coin", "UNKNOWN")
        status = r.get("status", "unknown")
        if status == "done":
            m = extract_metrics(r)
        else:
            m = {k: None for k in ["total_return_pct", "total_pnl_usd", "max_drawdown_pct",
                                    "win_rate_pct", "total_trades", "fees_usd", "sharpe", "profit_factor"]}
        rows.append({"coin": coin, "status": status, **m})
    df = pd.DataFrame(rows)
    return df


def build_monthly_df(done_coins: list[str], perf_root: Path) -> pd.DataFrame:
    """Returns DataFrame with months as index, coins as columns, values = return_pct."""
    series = {}
    for coin in done_coins:
        raw = find_monthly_returns(coin, perf_root)
        if raw is None:
            warnings.warn(f"[WARN] No monthly_returns.json found for {coin}, skipping monthly data.")
            continue
        parsed = parse_monthly_returns(raw)
        if parsed:
            series[coin] = parsed
        else:
            warnings.warn(f"[WARN] monthly_returns.json for {coin} parsed to empty, skipping.")

    if not series:
        return pd.DataFrame()

    df = pd.DataFrame(series)
    df.index.name = "month"
    df.sort_index(inplace=True)
    return df


# ── portfolio stats ──────────────────────────────────────────────────────────────

def portfolio_stats(coin_df: pd.DataFrame, monthly_df: pd.DataFrame) -> dict:
    done = coin_df[coin_df["status"] == "done"]
    returns = done["total_return_pct"].dropna()

    stats: dict = {}
    if len(returns):
        stats["median_return_pct"] = round(float(returns.median()), 4)
        stats["mean_return_pct"] = round(float(returns.mean()), 4)
        stats["pct_profitable"] = round(float((returns > 0).mean() * 100), 2)
        dd = done["max_drawdown_pct"].dropna()
        stats["median_max_drawdown_pct"] = round(float(dd.median()), 4) if len(dd) else None
        best_idx = returns.idxmax()
        worst_idx = returns.idxmin()
        stats["best"] = {"coin": coin_df.loc[best_idx, "coin"], "return_pct": round(float(returns[best_idx]), 4)}
        stats["worst"] = {"coin": coin_df.loc[worst_idx, "coin"], "return_pct": round(float(returns[worst_idx]), 4)}

    # equally-weighted portfolio from monthly returns
    if not monthly_df.empty:
        port_monthly = monthly_df.mean(axis=1)  # equal weight = average
        port_equity = equity_curve_from_monthly_returns(port_monthly.tolist())
        port_dd = drawdown_series(port_equity)
        total_ret = (port_equity[-1] - port_equity[0]) / port_equity[0] * 100.0

        # Sharpe: annualised from monthly
        monthly_arr = np.array(port_monthly.tolist())
        if monthly_arr.std() > 0:
            sharpe_ew = float(monthly_arr.mean() / monthly_arr.std() * np.sqrt(12))
        else:
            sharpe_ew = 0.0

        stats["equal_weighted_total_return_pct"] = round(total_ret, 4)
        stats["equal_weighted_sharpe"] = round(sharpe_ew, 4)
        stats["equal_weighted_max_dd_pct"] = round(float(max(port_dd)), 4)

    return stats


# ── CSV ──────────────────────────────────────────────────────────────────────────

def save_csv(coin_df: pd.DataFrame, monthly_df: pd.DataFrame, out_path: Path):
    df = coin_df.copy()
    if not monthly_df.empty:
        df["num_months_traded"] = df["coin"].map(
            lambda c: int(monthly_df[c].notna().sum()) if c in monthly_df.columns else None
        )
    else:
        df["num_months_traded"] = None

    cols = ["coin", "status", "total_return_pct", "total_pnl_usd", "max_drawdown_pct",
            "win_rate_pct", "total_trades", "fees_usd", "sharpe", "profit_factor", "num_months_traded"]
    df = df[[c for c in cols if c in df.columns]]

    done_mask = df["status"] == "done"
    done_part = df[done_mask].sort_values("total_return_pct", ascending=False, na_position="last")
    fail_part = df[~done_mask]
    out = pd.concat([done_part, fail_part], ignore_index=True)
    out.to_csv(out_path, index=False, float_format="%.4f")
    print(f"  Saved CSV: {out_path}")


# ── JSON summary ─────────────────────────────────────────────────────────────────

def save_json(summary: dict, coin_df: pd.DataFrame, portfolio: dict, input_path: str, out_path: Path):
    total = len(coin_df)
    done = int((coin_df["status"] == "done").sum())
    failed = int((coin_df["status"] != "done").sum())
    out = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "input": input_path,
        "coins_total": total,
        "coins_done": done,
        "coins_failed": failed,
        "portfolio": portfolio,
    }
    with open(out_path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"  Saved JSON: {out_path}")


# ── PDF ──────────────────────────────────────────────────────────────────────────

def _heatmap(ax, data: np.ndarray, row_labels: list, col_labels: list, title: str,
             cmap="RdYlGn", fmt=".1f"):
    im = ax.imshow(data, aspect="auto", cmap=cmap)
    plt.colorbar(im, ax=ax, shrink=0.8)
    ax.set_xticks(range(len(col_labels)))
    ax.set_xticklabels(col_labels, rotation=45, ha="right", fontsize=7)
    ax.set_yticks(range(len(row_labels)))
    ax.set_yticklabels(row_labels, fontsize=7)
    ax.set_title(title, fontsize=11, fontweight="bold")
    for i in range(len(row_labels)):
        for j in range(len(col_labels)):
            v = data[i, j]
            if not np.isnan(v):
                ax.text(j, i, f"{v:{fmt}}", ha="center", va="center", fontsize=6,
                        color="black")


def save_pdf(coin_df: pd.DataFrame, monthly_df: pd.DataFrame, portfolio: dict,
             summary: dict, out_path: Path, top_n: int = 30):

    done = coin_df[coin_df["status"] == "done"].copy()
    returns_sorted = done.sort_values("total_return_pct", ascending=False, na_position="last")

    with PdfPages(out_path) as pdf:

        # ── Page 1: textual summary ─────────────────────────────────────────
        fig, ax = plt.subplots(figsize=(11, 8.5))
        ax.axis("off")
        started = summary.get("started_at", "N/A")
        total = len(coin_df)
        n_done = int((coin_df["status"] == "done").sum())
        n_fail = total - n_done
        p = portfolio

        lines = [
            "MULTI-COIN BACKTEST AGGREGATE REPORT",
            "=" * 60,
            f"Generated:        {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"Backtest started: {started}",
            f"Coins total:      {total}",
            f"Coins completed:  {n_done}",
            f"Coins failed:     {n_fail}",
            "",
            "PORTFOLIO METRICS (equal-weighted)",
            "-" * 40,
        ]
        for k, v in p.items():
            if isinstance(v, dict):
                lines.append(f"  {k}: {v}")
            else:
                lines.append(f"  {k}: {v}")

        ax.text(0.05, 0.95, "\n".join(lines), transform=ax.transAxes,
                fontsize=10, verticalalignment="top", fontfamily="monospace",
                bbox=dict(boxstyle="round", facecolor="lightyellow", alpha=0.9))
        pdf.savefig(fig, dpi=150, bbox_inches="tight")
        plt.close(fig)

        # ── Page 2: bar chart top-N / bottom-N ─────────────────────────────
        returns_valid = returns_sorted.dropna(subset=["total_return_pct"])
        top = returns_valid.head(top_n)
        bottom = returns_valid.tail(min(top_n, len(returns_valid) - top_n))
        # avoid double-counting when dataset is small
        combined = pd.concat([top, bottom]).drop_duplicates(subset="coin")
        combined = combined.sort_values("total_return_pct", ascending=True)

        fig, ax = plt.subplots(figsize=(max(12, len(combined) * 0.35), 7))
        colors = ["#2ecc71" if v >= 0 else "#e74c3c" for v in combined["total_return_pct"]]
        ax.barh(combined["coin"], combined["total_return_pct"], color=colors, edgecolor="black", linewidth=0.4)
        ax.axvline(0, color="black", linewidth=1)
        ax.set_xlabel("Total Return (%)")
        ax.set_title(f"Total Return by Coin (top/bottom {top_n})", fontsize=12, fontweight="bold")
        ax.grid(axis="x", alpha=0.3)
        plt.tight_layout()
        pdf.savefig(fig, dpi=150, bbox_inches="tight")
        plt.close(fig)

        # ── Page 3: histogram of returns ────────────────────────────────────
        fig, ax = plt.subplots(figsize=(10, 6))
        ret_vals = returns_valid["total_return_pct"].values
        if len(ret_vals):
            lo = np.floor(ret_vals.min() / 5) * 5
            hi = np.ceil(ret_vals.max() / 5) * 5 + 5
            bins = np.arange(lo, hi, 5)
            ax.hist(ret_vals, bins=bins, color="#3498db", edgecolor="black", alpha=0.8)
            med = float(np.median(ret_vals))
            ax.axvline(med, color="red", linestyle="--", linewidth=1.5, label=f"Median {med:.1f}%")
            ax.legend()
        ax.set_xlabel("Total Return (%)")
        ax.set_ylabel("Number of Coins")
        ax.set_title("Return Distribution (5% bins)", fontsize=12, fontweight="bold")
        ax.grid(axis="y", alpha=0.3)
        plt.tight_layout()
        pdf.savefig(fig, dpi=150, bbox_inches="tight")
        plt.close(fig)

        # ── Page 4: heatmap monthly returns ─────────────────────────────────
        if not monthly_df.empty:
            top30_coins = list(returns_sorted["coin"].head(top_n))
            cols_avail = [c for c in top30_coins if c in monthly_df.columns]
            if not cols_avail:
                cols_avail = list(monthly_df.columns[:top_n])
            heat_df = monthly_df[cols_avail].T  # rows=coins, cols=months
            fig, ax = plt.subplots(figsize=(max(12, heat_df.shape[1] * 0.5), max(6, heat_df.shape[0] * 0.35)))
            data = heat_df.values.astype(float)
            vmax = np.nanpercentile(np.abs(data[~np.isnan(data)]), 95) if not np.all(np.isnan(data)) else 10
            im = ax.imshow(data, aspect="auto", cmap="RdYlGn", vmin=-vmax, vmax=vmax)
            plt.colorbar(im, ax=ax, shrink=0.6, label="Return %")
            ax.set_xticks(range(len(heat_df.columns)))
            ax.set_xticklabels(heat_df.columns.tolist(), rotation=60, ha="right", fontsize=7)
            ax.set_yticks(range(len(heat_df.index)))
            ax.set_yticklabels(heat_df.index.tolist(), fontsize=8)
            ax.set_title("Monthly Returns Heatmap (top coins)", fontsize=12, fontweight="bold")
            plt.tight_layout()
            pdf.savefig(fig, dpi=150, bbox_inches="tight")
            plt.close(fig)
        else:
            _empty_page(pdf, "Monthly Returns Heatmap", "No monthly_returns.json data available.")

        # ── Page 5: equity curve ─────────────────────────────────────────────
        if not monthly_df.empty:
            port_monthly = monthly_df.mean(axis=1)
            months = port_monthly.index.tolist()
            port_equity = equity_curve_from_monthly_returns(port_monthly.tolist())
            equity_months = [months[0]] + months  # x-axis: start + each month-end

            fig, ax = plt.subplots(figsize=(max(12, len(months) * 0.4), 6))
            ax.plot(range(len(port_equity)), port_equity, "b-", linewidth=1.5, label="EW Portfolio NAV")
            ax.axhline(port_equity[0], color="gray", linestyle="--", alpha=0.6, label="Start")
            ax.set_xticks(range(0, len(port_equity), max(1, len(port_equity) // 20)))
            x_labels = equity_months[::max(1, len(port_equity) // 20)]
            ax.set_xticklabels(x_labels, rotation=45, ha="right", fontsize=8)
            ax.set_ylabel("Portfolio NAV ($)")
            ax.set_title("Equally-Weighted Portfolio Equity Curve", fontsize=12, fontweight="bold")
            ax.legend()
            ax.grid(alpha=0.3)
            plt.tight_layout()
            pdf.savefig(fig, dpi=150, bbox_inches="tight")
            plt.close(fig)
        else:
            _empty_page(pdf, "Equity Curve", "No monthly_returns.json data available.")

        # ── Page 6: correlation heatmap ──────────────────────────────────────
        if not monthly_df.empty and monthly_df.shape[1] >= 2:
            # Pick top-30 by trade count if available, else by column order
            trade_map = coin_df.set_index("coin")["total_trades"].dropna().to_dict()
            avail_coins = [c for c in monthly_df.columns if c in trade_map]
            avail_coins.sort(key=lambda c: -trade_map[c])
            if not avail_coins:
                avail_coins = list(monthly_df.columns)
            top30_corr = avail_coins[:top_n]
            corr_df = monthly_df[top30_corr].corr()
            n = len(corr_df)
            fig, ax = plt.subplots(figsize=(max(8, n * 0.45), max(7, n * 0.4)))
            data = corr_df.values.astype(float)
            im = ax.imshow(data, aspect="auto", cmap="coolwarm", vmin=-1, vmax=1)
            plt.colorbar(im, ax=ax, shrink=0.8)
            ax.set_xticks(range(n))
            ax.set_xticklabels(corr_df.columns.tolist(), rotation=45, ha="right", fontsize=7)
            ax.set_yticks(range(n))
            ax.set_yticklabels(corr_df.index.tolist(), fontsize=7)
            ax.set_title("Correlation of Monthly Returns", fontsize=12, fontweight="bold")
            for i in range(n):
                for j in range(n):
                    ax.text(j, i, f"{data[i, j]:.2f}", ha="center", va="center", fontsize=5)
            plt.tight_layout()
            pdf.savefig(fig, dpi=150, bbox_inches="tight")
            plt.close(fig)
        else:
            _empty_page(pdf, "Correlation Heatmap",
                        "Need >= 2 coins with monthly data for correlation.")

    print(f"  Saved PDF: {out_path}")


def _empty_page(pdf: PdfPages, title: str, msg: str):
    fig, ax = plt.subplots(figsize=(10, 4))
    ax.axis("off")
    ax.set_title(title, fontsize=12, fontweight="bold")
    ax.text(0.5, 0.5, msg, ha="center", va="center", transform=ax.transAxes, fontsize=11)
    pdf.savefig(fig, dpi=150, bbox_inches="tight")
    plt.close(fig)


# ── main ─────────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Aggregate multi-coin backtest results.")
    parser.add_argument("--multi-run-dir", required=True, type=Path,
                        help="Directory containing summary.json")
    parser.add_argument("--perf-root", type=Path, default=Path("trading_performances"),
                        help="Root of trading_performances/ folders")
    parser.add_argument("--out-dir", type=Path, default=None,
                        help="Output directory (default: <multi-run-dir>/aggregate/)")
    parser.add_argument("--top-n", type=int, default=30,
                        help="Top-N coins shown in PDF bar chart and heatmaps")
    parser.add_argument("--equally-weighted-cap-per-coin", type=float, default=1.0,
                        help="Cap per coin weight (unused for now, reserved)")
    args = parser.parse_args()

    multi_run_dir = args.multi_run_dir.resolve()
    perf_root = args.perf_root if args.perf_root.is_absolute() else (multi_run_dir.parent / args.perf_root).resolve()
    # Also try relative to cwd
    if not perf_root.exists():
        perf_root_cwd = Path(args.perf_root).resolve()
        if perf_root_cwd.exists():
            perf_root = perf_root_cwd

    out_dir = args.out_dir if args.out_dir else multi_run_dir / "aggregate"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Loading summary from: {multi_run_dir / 'summary.json'}")
    summary = load_summary(multi_run_dir)

    coin_df = build_coin_df(summary)
    done_coins = coin_df[coin_df["status"] == "done"]["coin"].tolist()
    print(f"Coins: {len(coin_df)} total, {len(done_coins)} done, "
          f"{len(coin_df) - len(done_coins)} failed/other")

    print(f"Loading monthly returns from: {perf_root}")
    monthly_df = build_monthly_df(done_coins, perf_root)
    if monthly_df.empty:
        print("  [WARN] No monthly returns data found.")
    else:
        print(f"  Monthly data: {len(monthly_df)} months x {len(monthly_df.columns)} coins")

    portfolio = portfolio_stats(coin_df, monthly_df)

    print("Writing outputs...")
    save_csv(coin_df, monthly_df, out_dir / "aggregate_table.csv")
    save_json(summary, coin_df, portfolio, str(multi_run_dir / "summary.json"),
              out_dir / "aggregate_summary.json")
    save_pdf(coin_df, monthly_df, portfolio, summary, out_dir / "aggregate_report.pdf",
             top_n=args.top_n)

    print(f"\nDone. Output in: {out_dir}")


if __name__ == "__main__":
    main()
