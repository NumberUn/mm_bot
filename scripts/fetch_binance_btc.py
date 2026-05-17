#!/usr/bin/env python3
"""Fetch Binance klines into OKX-format CSV.

Wraps clients/binance.py BinanceClient.fetch_and_save_historical_candles which
already handles resume-from-last-ts, incremental flush, retries, and pagination.
Drops the extra 'volume' column so the CSV matches historical_1m/1m_*_4y.csv
(timestamp, open, high, low, close, volume_coin, volume_usd) and lite_simulator
can read it.

Usage:
    python scripts/fetch_binance_btc.py --bar 1m --years 3 \
        --symbol BTCUSDT --out historical_1m/1m_BTC_3y_binance.csv
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clients.binance import BinanceClient


def _convert_candle_okx(self, candle):
    # Binance kline: [openTime_ms, open, high, low, close, volume(base),
    #                 closeTime_ms, quoteAssetVolume, ...]
    # OKX-compat columns (no extra 'volume' field):
    return {
        'timestamp':   datetime.fromtimestamp(candle[0] / 1000, tz=timezone.utc)
                              .strftime('%Y-%m-%d %H:%M:%S'),
        'open':        float(candle[1]),
        'high':        float(candle[2]),
        'low':         float(candle[3]),
        'close':       float(candle[4]),
        'volume_coin': float(candle[5]),
        'volume_usd':  float(candle[7]),
    }


BinanceClient.convert_candle_to_csv_format = _convert_candle_okx


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--bar', required=True,
                    help="Binance interval (1s, 1m, 3m, 5m, 15m, 30m, 1h, ...)")
    ap.add_argument('--years', type=float, required=True,
                    help="History depth in years")
    ap.add_argument('--symbol', default='BTCUSDT')
    ap.add_argument('--out', required=True, help="Output CSV path")
    ap.add_argument('--batch-size', type=int, default=1000)
    args = ap.parse_args()

    end_dt = datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(days=args.years * 365.25)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    client = BinanceClient()
    total = client.fetch_and_save_historical_candles(
        pair=args.symbol,
        interval=args.bar,
        start_date=start_dt.strftime('%Y-%m-%d %H:%M:%S'),
        end_date=end_dt.strftime('%Y-%m-%d %H:%M:%S'),
        output_file=str(out_path),
        batch_size=args.batch_size,
    )
    print(f"\nDone: {total:,} candles -> {out_path}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
