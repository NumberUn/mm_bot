import math
import sys
import unittest
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = PROJECT_ROOT / "config.ini"

# Ensure the original Python module picks up the correct config
sys.argv = [sys.argv[0], str(CONFIG_PATH)]

from core.enums import Candle, indicators_params  # noqa: E402
from prediction_module import PredictionModule  # noqa: E402
from c_prediction.native import NativePredictionModule, _load_settings  # noqa: E402


def load_sample_candles(limit: int) -> list[Candle]:
    csv_path = PROJECT_ROOT / "historical_1s_BTC_3d.csv"
    df = pd.read_csv(csv_path, nrows=limit)
    candles: list[Candle] = []
    for row in df.itertuples(index=False):
        ts = pd.to_datetime(row.timestamp)
        candles.append(
            Candle(
                [
                    ts,
                    float(row.open),
                    float(row.high),
                    float(row.low),
                    float(row.close),
                    float(row.volume),
                    float(row.volume_coin),
                    float(row.volume_usd),
                ]
            )
        )
    return candles


class NativePredictionParityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        lib_path = PROJECT_ROOT / "c_prediction"
        has_shared = any(
            lib_path.joinpath(name).exists()
            for name in ("libprediction_module.dylib", "libprediction_module.so", "prediction_module.dll")
        )
        if not has_shared:
            raise RuntimeError(
                "Native library is missing. Run `make` inside c_prediction/ before executing tests."
            )

        cls.settings = _load_settings(CONFIG_PATH)

    def test_parity_against_python_module(self):
        params = indicators_params.copy()
        timeframe = int(self.settings.get("TIMEFRAME", 0))
        sec_multiplier = int(self.settings.get("SEC_CANDLE_MULTIPLIER", 1))
        if timeframe == 0:
            params["short"] *= sec_multiplier
            params["medium"] *= sec_multiplier
            params["long"] *= sec_multiplier
            params["macd_signal"] *= sec_multiplier
        lookback = max(
            max(params.values()),
            params["long"] * 3,
            params["medium"] * 2,
            params["macd_signal"] * 2,
        )

        candles = load_sample_candles(lookback + 40)

        init_candles = candles[: lookback + 1]
        native_module = NativePredictionModule(init_candles)
        python_module = PredictionModule(init_candles)

        rel_tolerance = 1e-4  # 0.01%
        abs_tolerance = 1e-8
        for candle in candles[lookback + 1 :]:
            native_result = native_module.predict(candle)
            python_result = python_module.predict(candle)

            self.assertIsNotNone(native_result.timestamp)
            self.assertIsNotNone(python_result.timestamp)
            self.assertEqual(native_result.timestamp, python_result.timestamp)

            fields = [
                "volatility_score",
                "trend_strength",
                "resistance",
                "support",
                "bb_upper",
                "bb_lower",
                "atr_upper",
                "atr_lower",
            ]
            for field in fields:
                a = getattr(native_result, field)
                b = getattr(python_result, field)
                if math.isnan(a) and math.isnan(b):
                    continue
                diff = abs(a - b)
                limit = max(abs_tolerance, abs(b) * rel_tolerance)
                self.assertLessEqual(
                    diff,
                    limit,
                    msg=f"Mismatch on {field}: native={a}, python={b}, diff={diff}, limit={limit}",
                )


if __name__ == "__main__":
    unittest.main()

