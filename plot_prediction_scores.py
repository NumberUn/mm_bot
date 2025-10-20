import argparse
import os
import sqlite3
from typing import Optional

import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import numpy as np
import pandas as pd


def load_predictions_dataframe(db_path: str) -> pd.DataFrame:
    """Load predictions table from SQLite DB into a pandas DataFrame.

    Columns returned: ts (ms), timestamp (iso, may be null), volatility_score, trend_strength
    The function prefers `ts` for time-axis and falls back to `timestamp` if needed.
    """
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"DB not found: {db_path}")

    with sqlite3.connect(db_path) as conn:
        df = pd.read_sql(
            """
            SELECT ts, timestamp, volatility_score, trend_strength
            FROM predictions
            ORDER BY ts ASC
            """,
            conn,
        )

    # Build datetime index
    dt_series: Optional[pd.Series]
    if "ts" in df.columns and df["ts"].notna().any():
        dt_series = pd.to_datetime(df["ts"], unit="ms", errors="coerce")
    else:
        dt_series = None

    if (dt_series is None) or (dt_series.isna().all()):
        # Fallback to ISO timestamp text column if `ts` is absent/invalid
        dt_series = pd.to_datetime(df["timestamp"], errors="coerce")

    df["dt"] = dt_series
    df = df.dropna(subset=["dt"]).copy()
    df = df.set_index("dt").sort_index()

    # Ensure numeric types
    for col in ("volatility_score", "trend_strength"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").clip(lower=-1, upper=1)

    # Drop rows where both scores are missing
    if {"volatility_score", "trend_strength"}.issubset(df.columns):
        df = df.dropna(subset=["volatility_score", "trend_strength"], how="all")

    return df


def plot_scores_over_time(
    df: pd.DataFrame,
    out_path: Optional[str] = None,
    smooth_window: Optional[int] = 60,
    show: bool = False,
):
    """Plot volatility score and trend strength over time.

    - If `smooth_window` is provided (>1), overlays a rolling-mean curve.
    - When `out_path` is provided, the figure is saved there.
    """
    if df.empty:
        raise ValueError("No data to plot")

    fig, (ax_vol, ax_trend) = plt.subplots(2, 1, figsize=(16, 9), sharex=True)

    # Volatility Score
    ax_vol.plot(df.index, df["volatility_score"], color="tab:orange", alpha=0.6, label="Volatility Score")
    if smooth_window and smooth_window > 1:
        vol_smooth = df["volatility_score"].rolling(window=smooth_window, min_periods=max(2, smooth_window // 4)).mean()
        ax_vol.plot(df.index, vol_smooth, color="tab:red", linewidth=1.5, label=f"Volatility (roll {smooth_window})")
    ax_vol.set_title("Volatility Score over Time")
    ax_vol.set_ylabel("Volatility Score")
    ax_vol.grid(True, alpha=0.3)
    ax_vol.legend(loc="upper left")

    # Trend Strength
    ax_trend.plot(df.index, df["trend_strength"], color="tab:blue", alpha=0.6, label="Trend Strength")
    if smooth_window and smooth_window > 1:
        trend_smooth = df["trend_strength"].rolling(window=smooth_window, min_periods=max(2, smooth_window // 4)).mean()
        ax_trend.plot(df.index, trend_smooth, color="tab:purple", linewidth=1.5, label=f"Trend (roll {smooth_window})")
    ax_trend.set_title("Trend Strength over Time")
    ax_trend.set_ylabel("Trend Strength")
    ax_trend.grid(True, alpha=0.3)
    ax_trend.legend(loc="upper left")

    # Time formatting
    ax_trend.set_xlabel("Time")
    locator = mdates.AutoDateLocator(minticks=5, maxticks=12)
    formatter = mdates.ConciseDateFormatter(locator)
    ax_trend.xaxis.set_major_locator(locator)
    ax_trend.xaxis.set_major_formatter(formatter)

    fig.suptitle("Prediction Scores (from cache)", fontsize=14, fontweight="bold")
    fig.tight_layout()

    if out_path:
        plt.savefig(out_path, dpi=150)
    # if show:
    #     plt.show()
    plt.close(fig)


def _infer_default_db_path() -> Optional[str]:
    # Prefer 1s x SEC multiplier cache used in this project
    candidates = [
        "pred_cache_BTC_1s_secx40.db",
        "pred_cache_1s_secx40.db",
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    # Fallback: first file that matches typical prefix
    for name in os.listdir("."):
        if name.startswith("pred_cache_") and name.endswith(".db"):
            return name
    return None


def main():
    parser = argparse.ArgumentParser(description="Plot volatility and trend strength from prediction cache DB")
    parser.add_argument("--db", dest="db_path", type=str, default=None, help="Path to SQLite DB (pred_cache_*.db)")
    parser.add_argument("--out", dest="out_path", type=str, default="prediction_scores.png", help="Output image path")
    parser.add_argument("--smooth", dest="smooth", type=int, default=60, help="Rolling window for smoothing (0/1 to disable)")
    parser.add_argument("--show", dest="show", action="store_true", help="Show the plot window")
    parser.add_argument("--start", dest="start", type=str, default=None, help="Start time (e.g., 2025-10-16 00:00:00)")
    parser.add_argument("--end", dest="end", type=str, default=None, help="End time (e.g., 2025-10-16 12:00:00)")
    args = parser.parse_args()

    db_path = args.db_path or _infer_default_db_path()
    if db_path is None:
        raise FileNotFoundError("Could not infer DB path. Provide --db path to pred_cache_*.db")

    df = load_predictions_dataframe(db_path)

    # Optional slicing by time
    if args.start:
        start_dt = pd.to_datetime(args.start)
        df = df[df.index >= start_dt]
    if args.end:
        end_dt = pd.to_datetime(args.end)
        df = df[df.index <= end_dt]

    plot_scores_over_time(df, out_path=args.out_path, smooth_window=args.smooth, show=args.show)


if __name__ == "__main__":
    main()
