"""Validation download: OKX BTC-USDT-SWAP 1s gap -> historical_1s/_okx_gap.csv
Uses the repo OKXClient (public history-candles; fake keys are fine for candles).
Output columns match existing files: timestamp,open,high,low,close,volume_coin,volume_usd (UTC naive).
"""
import os, sys, csv, datetime, configparser

REPO = "/Users/botnet/Documents/HFTLab/code/mm_position_bot"
os.chdir(REPO); sys.path.insert(0, REPO)
from clients.okx import OKXClient

BASE = "tuning_state_b2_refine_c/configs/iter_12_coarse_TAKE_PROFIT_MULTIPLIER_m.ini"
START = "2026-05-18 20:18:45"   # last OKX ts (2026-05-18 20:18:44) + 1s
OUT = "historical_1s/_okx_gap.csv"

cfg = configparser.ConfigParser(); cfg.read(BASE, "utf-8")
client = OKXClient(cfg["OKX"], cfg["SETTINGS"])

start_dt = datetime.datetime.strptime(START, "%Y-%m-%d %H:%M:%S")
now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
days = (now - start_dt).total_seconds() / 86400 + 0.5
print(f"OKX download: start={START} days={days:.3f} (to ~{now})", flush=True)

candles = client.get_candles(timeframe=0, days=days, symbol=None, start_date=START)

rows = []
for c in candles:
    ts = datetime.datetime.fromtimestamp(int(c.timestamp) / 1000, datetime.UTC).strftime("%Y-%m-%d %H:%M:%S")
    rows.append((ts, c.open, c.high, c.low, c.close, c.volume_coin, c.volume_usd))
# dedupe by ts, keep only >= START, sort
seen = {}
for r in rows:
    if r[0] >= START:
        seen[r[0]] = r
rows = sorted(seen.values(), key=lambda r: r[0])

with open(OUT, "w", newline="") as f:
    w = csv.writer(f)
    w.writerow(["timestamp", "open", "high", "low", "close", "volume_coin", "volume_usd"])
    w.writerows(rows)

print(f"OKX_GAP_DONE rows={len(rows)} first={rows[0][0] if rows else None} last={rows[-1][0] if rows else None}", flush=True)
