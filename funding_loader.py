"""
Funding rate loader: reads historical funding CSV and provides O(log n) lookup
by timestamp. Used by simulator (backtest) and can be used in live mode as a cache.

CSV expected columns: timestamp, funding_time_ms, funding_rate, symbol
"""
import numpy as np
import pandas as pd
from bisect import bisect_right


class FundingLoader:

    def __init__(self, csv_path: str, neutral_rate: float = 0.0001, extreme_deviation: float = 0.0005):
        self.neutral_rate = neutral_rate
        self.extreme_deviation = extreme_deviation
        self._timestamps_ms: np.ndarray = np.array([], dtype=np.int64)
        self._rates: np.ndarray = np.array([], dtype=np.float64)

        if csv_path:
            self._load(csv_path)

    def _load(self, csv_path: str):
        df = pd.read_csv(csv_path)
        if 'funding_time_ms' not in df.columns or 'funding_rate' not in df.columns:
            raise ValueError(f"CSV must have 'funding_time_ms' and 'funding_rate' columns")
        df = df.sort_values('funding_time_ms').reset_index(drop=True)
        self._timestamps_ms = df['funding_time_ms'].values.astype(np.int64)
        self._rates = df['funding_rate'].values.astype(np.float64)
        print(f"FundingLoader: loaded {len(self._timestamps_ms)} records "
              f"({self._timestamps_ms[0]} .. {self._timestamps_ms[-1]})")

    def get_rate_at(self, timestamp_ms: int) -> float | None:
        """Return the last known funding rate at or before `timestamp_ms`."""
        if len(self._timestamps_ms) == 0:
            return None
        idx = bisect_right(self._timestamps_ms, timestamp_ms) - 1
        if idx < 0:
            return None
        return float(self._rates[idx])

    def get_score_at(self, timestamp_ms: int) -> float | None:
        """Normalized funding score in [-1, 1]. Positive = longs overheated."""
        rate = self.get_rate_at(timestamp_ms)
        if rate is None:
            return None
        return self.rate_to_score(rate)

    def rate_to_score(self, rate: float) -> float:
        deviation = rate - self.neutral_rate
        if self.extreme_deviation <= 0:
            return 0.0
        return float(np.clip(deviation / self.extreme_deviation, -1.0, 1.0))

    def inject_into_prediction(self, prediction, timestamp_ms: int):
        """Set funding_rate and funding_score on a PredictionResult in-place."""
        rate = self.get_rate_at(timestamp_ms)
        if rate is not None:
            prediction.funding_rate = rate
            prediction.funding_score = self.rate_to_score(rate)

    def set_live_rate(self, rate: float, timestamp_ms: int):
        """Append a single live funding rate (for real-time mode)."""
        self._timestamps_ms = np.append(self._timestamps_ms, timestamp_ms)
        self._rates = np.append(self._rates, rate)
