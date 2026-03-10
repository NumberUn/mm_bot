from __future__ import annotations
from typing import Dict
import pandas as pd


REQUIRED_OHLCV_COLUMNS = ("open", "high", "low", "close", "volume_coin")
OPTIONAL_VOLUME_USD_COLUMN = "volume_usd"


def build_timeframe_ohlcv_dataframes_from_short_timeframe(
    short_timeframe_ohlcv: pd.DataFrame,
    short_timeframe_minutes: int,
    timeframe_minutes_by_group_name: Dict[str, int],
    *,
    drop_incomplete_aggregations: bool = True,
) -> Dict[str, pd.DataFrame]:
    """
    Build OHLCV dataframes for multiple timeframe groups by aggregating the smallest timeframe.

    Assumptions:
    - `short_timeframe_ohlcv` is an OHLCV dataframe indexed by candle **OPEN** timestamp.
    - Higher timeframes are integer multiples of `short_timeframe_minutes`.
    - Only OHLCV columns are aggregated (open/first, high/max, low/min, close/last, volume/sum).
    - If `volume_usd` is missing, it is approximated as `close * volume` on the short timeframe
      and then summed into higher timeframes (this matches "quote volume" behavior approximately).

    Returns a dict with keys like: 'short', 'medium', 'long', 'global'.
    """
    if not isinstance(short_timeframe_ohlcv, pd.DataFrame):
        raise TypeError("short_timeframe_ohlcv must be a pandas DataFrame")
    if not isinstance(short_timeframe_ohlcv.index, pd.DatetimeIndex):
        raise TypeError("short_timeframe_ohlcv must be indexed by a pandas DatetimeIndex")
    if short_timeframe_minutes <= 0:
        raise ValueError("short_timeframe_minutes must be > 0")
    if not isinstance(timeframe_minutes_by_group_name, dict) or len(timeframe_minutes_by_group_name) == 0:
        raise ValueError("timeframe_minutes_by_group_name must be a non-empty dict")

    missing_columns = [c for c in REQUIRED_OHLCV_COLUMNS if c not in short_timeframe_ohlcv.columns]
    if missing_columns:
        raise KeyError(f"short_timeframe_ohlcv missing required columns: {missing_columns}")

    short_timeframe_ohlcv = short_timeframe_ohlcv.sort_index()
    # Deduplicate by timestamp (keep last) - safety net for upstream data with duplicates
    dup_count = short_timeframe_ohlcv.index.duplicated(keep='last').sum()
    if dup_count > 0:
        short_timeframe_ohlcv = short_timeframe_ohlcv[~short_timeframe_ohlcv.index.duplicated(keep='last')]

    # Ensure volume_usd exists (needed downstream). If not provided by the exchange,
    # compute a reasonable approximation on the base timeframe.
    if OPTIONAL_VOLUME_USD_COLUMN not in short_timeframe_ohlcv.columns:
        short_timeframe_ohlcv = short_timeframe_ohlcv.copy()
        short_timeframe_ohlcv[OPTIONAL_VOLUME_USD_COLUMN] = (
            short_timeframe_ohlcv["close"] * short_timeframe_ohlcv["volume_coin"]
        )

    short_timeframe_ohlcv = short_timeframe_ohlcv.loc[:, list(REQUIRED_OHLCV_COLUMNS) + [OPTIONAL_VOLUME_USD_COLUMN]]

    aggregated_by_group: Dict[str, pd.DataFrame] = {}

    for group_name, target_minutes in timeframe_minutes_by_group_name.items():
        if target_minutes <= 0:
            raise ValueError(f"Timeframe for group '{group_name}' must be > 0 minutes")

        if target_minutes == short_timeframe_minutes:
            aggregated_by_group[group_name] = short_timeframe_ohlcv.copy()
            continue

        if target_minutes % short_timeframe_minutes != 0:
            raise ValueError(
                f"Timeframe '{target_minutes}m' for group '{group_name}' is not a multiple of short timeframe "
                f"'{short_timeframe_minutes}m'. Cannot aggregate safely."
            )

        candles_per_target_bar = int(target_minutes // short_timeframe_minutes)
        resample_rule = f"{int(target_minutes)}min"

        # label='left', closed='left' => the resulting index is the OPEN timestamp of the aggregated candle.
        ohlcv_agg = short_timeframe_ohlcv.resample(resample_rule, label="left", closed="left").agg(
            {
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
                "volume_coin": "sum",
                OPTIONAL_VOLUME_USD_COLUMN: "sum",
            }
        )

        if drop_incomplete_aggregations:
            candle_counts = short_timeframe_ohlcv["close"].resample(resample_rule, label="left", closed="left").count()
            ohlcv_agg = ohlcv_agg.loc[candle_counts >= candles_per_target_bar]

        ohlcv_agg = ohlcv_agg.dropna(subset=["open", "high", "low", "close"])
        aggregated_by_group[group_name] = ohlcv_agg

    return aggregated_by_group


