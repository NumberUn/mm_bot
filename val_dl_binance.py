"""Validation download: Binance spot BTCUSDT 1s gap -> historical_1s/_binance_gap.csv
Uses repo BinanceClient.get_candles (klines). Does NOT touch the 2y baseline file.
Output columns match existing files: timestamp,open,high,low,close,volume_coin,volume_usd (UTC naive).
"""
import os, sys, csv, time, datetime

REPO = "/Users/botnet/Documents/HFTLab/code/mm_position_bot"
os.chdir(REPO); sys.path.insert(0, REPO)
from clients.binance import BinanceClient

PAIR = "BTCUSDT"
START = "2026-05-07 18:36:29"   # last Binance 2y ts (2026-05-07 18:36:28) + 1s
OUT = "historical_1s/_binance_gap.csv"

c = BinanceClient()
start_dt = datetime.datetime.strptime(START, "%Y-%m-%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc)
end_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
cur = int(start_dt.timestamp() * 1000)
print(f"BNC download: start={START} -> now end_ms={end_ms}", flush=True)

n = 0
with open(OUT, "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["timestamp", "open", "high", "low", "close", "volume_coin", "volume_usd"])
    while cur < end_ms:
        kl = c.get_candles(pair=PAIR, interval="1s", startTime=cur, endTime=end_ms, limit=1000)
        if not kl:
            print(f"no data / failure at cur={cur}; stopping", flush=True)
            break
        for k in kl:
            ts = datetime.datetime.fromtimestamp(k[0] / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            w.writerow([ts, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5]), float(k[7])])
            n += 1
        last = kl[-1][0]
        cur = last + 1000
        if n % 50000 < 1000:
            print(f"  ...{n} rows, at {datetime.datetime.fromtimestamp(last/1000, datetime.timezone.utc)}", flush=True)
        if len(kl) < 1000:
            break
        time.sleep(0.05)

print(f"BNC_GAP_DONE rows={n}", flush=True)
