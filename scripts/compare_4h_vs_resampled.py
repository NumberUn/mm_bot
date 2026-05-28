#!/usr/bin/env python3
"""Experiment: are OKX-native 4H candles bar-for-bar identical to
4H candles built by resampling 1m candles fetched from the same OKX endpoint?

Why we need this
================
Compliance-test found POC_global / VAH_global diverge between prod and local
sim while all other 66 prediction fields match to 4 decimals. The only
remaining mechanism candidate is that the GLOBAL (240m) bars themselves are
not identical between the two paths:

    prod live:        resample 1m -> 240m (at bootstrap) + WS-streamed 240m
                      candles (during runtime) appended into compute_data_df['global']
    local compliance: resample 1m -> 240m over the entire historical 1m CSV

If the OKX exchange aggregation of a 240m candle differs from a simple
resample of its constituent 1m bars (different volume, different OHLC because
of intra-minute trade ordering, etc.), the 30-bar window used for POC/VAH/VAL
on the global frame will contain different numbers in the two paths — and
that propagates into different POC bins and different VAH levels.

This script collects the DATA to confirm or refute that mechanism, BEFORE
proposing any fix.

What it does
============
1. Fetch 4H candles directly from OKX for a [start, end] window via
   /api/v5/market/history-candles bar=4H.
2. Fetch 1m candles for a slightly wider window from the same endpoint
   bar=1m.
3. Resample the 1m candles to 240m using the SAME function the production
   code uses (core.timeframe_candles.build_timeframe_ohlcv_dataframes_from_short_timeframe).
4. Inner-join the two 4H sets on timestamp. Compute per-bar diffs in open,
   high, low, close, volume_coin, volume_usd.
5. Apply the production POC/VAH/VAL volume-profile algorithm
   (prediction_module._add_technical_indicators copy) to both the native 4H
   set and the resampled-from-1m set over the LAST 30 bars (the window the
   strategy actually uses).
6. Print a one-screen verdict + write per-bar diffs and POC comparison to
   CSVs for inspection.

Hard rules
==========
- No changes to trade_simulator.py, prediction_module.py, clients/okx.py.
- Pure REST fetcher; no OKXClient instantiation; no API keys.
- Network: only the OKX public history-candles endpoint, behind the same
  rate-limit (~8 req/s) as scripts/fetch_okx_1h_top_swaps.py.

Usage
=====
    python scripts/compare_4h_vs_resampled.py \\
        --symbol BTC \\
        --days 10 \\
        --pre-buffer-days 6 \\
        --out-dir compare_4h_runs/

Defaults: BTC, 10 days, 6 days pre-buffer (enough for 30 trailing 4H bars).

Output (under --out-dir):
    per_bar_diff.csv     - one row per shared 4H timestamp
    poc_compare.json     - POC/VAH/VAL from both paths
    summary.txt          - human verdict
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests

# Production resample logic — keep imports minimal so this script doesn't
# trip on heavy transitive deps (no aiohttp/telegram needed).
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from core.timeframe_candles import build_timeframe_ohlcv_dataframes_from_short_timeframe  # noqa: E402


OKX_BASE = "https://www.okx.com"
HISTORY_CANDLES_PATH = "/api/v5/market/history-candles"
REQ_INTERVAL_SEC = 0.12  # ~8 req/s, comfortably below OKX 20/2s limit
MAX_RETRIES = 5


def _fetch_candles(inst_id: str, bar: str, start_ms: int, end_ms: int) -> list[dict]:
    """Page backwards from end_ms to start_ms, return list of dicts in ts-ASC order.

    Each dict: ts (ms epoch), open, high, low, close, volume_coin, volume_usd.
    Uses OKX history-candles endpoint — same as scripts/fetch_okx_1h_top_swaps.py.
    """
    after = end_ms
    out: dict[int, dict] = {}
    print(f"  fetch {bar:>4s} for {inst_id}  window=[{pd.to_datetime(start_ms, unit='ms')} .. {pd.to_datetime(end_ms, unit='ms')}]")
    while True:
        params = {"instId": inst_id, "bar": bar, "after": str(after), "limit": "300"}
        ok = False
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                r = requests.get(OKX_BASE + HISTORY_CANDLES_PATH, params=params, timeout=20)
            except requests.RequestException as e:
                print(f"    net error (attempt {attempt}): {e}", flush=True)
                time.sleep(min(2 ** attempt, 10))
                continue
            if r.status_code == 429:
                time.sleep(2 ** attempt)
                continue
            if r.status_code != 200:
                print(f"    HTTP {r.status_code}: {r.text[:200]}", flush=True)
                time.sleep(2 ** attempt)
                continue
            body = r.json()
            if body.get("code") == "50011":
                time.sleep(2 ** attempt)
                continue
            if body.get("code") != "0":
                print(f"    API error {body.get('code')}: {body.get('msg')}", flush=True)
                return sorted(out.values(), key=lambda r: r["ts"])
            ok = True
            break
        if not ok:
            break
        rows = body.get("data") or []
        time.sleep(REQ_INTERVAL_SEC)
        if not rows:
            break
        # Each row: [ts, o, h, l, c, vol_coin, vol_quote_coin, vol_quote_ccy, confirmed]
        oldest = None
        for row in rows:
            ts = int(row[0])
            if ts < start_ms:
                continue
            if ts in out:
                continue
            out[ts] = {
                "ts": ts,
                "open": float(row[1]),
                "high": float(row[2]),
                "low":  float(row[3]),
                "close": float(row[4]),
                "volume_coin": float(row[5]),
                "volume_usd":  float(row[7]),
            }
            oldest = ts if oldest is None else min(oldest, ts)
        if oldest is None or oldest <= start_ms:
            break
        after = oldest  # paginate further into the past
    res = sorted(out.values(), key=lambda r: r["ts"])
    print(f"    got {len(res)} {bar} bars  first={pd.to_datetime(res[0]['ts'], unit='ms') if res else 'n/a'}  last={pd.to_datetime(res[-1]['ts'], unit='ms') if res else 'n/a'}")
    return res


def _candles_to_df(candles: list[dict]) -> pd.DataFrame:
    """Convert to indexed DataFrame matching production OHLCV layout."""
    if not candles:
        return pd.DataFrame()
    df = pd.DataFrame(candles)
    df["timestamp"] = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.tz_localize(None)
    df = df.drop(columns=["ts"]).set_index("timestamp").sort_index()
    df = df[~df.index.duplicated(keep="last")]
    return df


def _resample_1m_to_240m(df_1m: pd.DataFrame) -> pd.DataFrame:
    """Use the EXACT production function so semantics match line-for-line."""
    out = build_timeframe_ohlcv_dataframes_from_short_timeframe(
        short_timeframe_ohlcv=df_1m,
        short_timeframe_minutes=1,
        timeframe_minutes_by_group_name={"global": 240},
        drop_incomplete_aggregations=True,
    )
    return out["global"]


def _compute_vp(df_window: pd.DataFrame, num_bins: int = 50, value_area_pct: float = 0.70) -> dict:
    """Volume-profile POC/VAH/VAL on a contiguous window of N bars.

    Direct copy of the production volume-profile algorithm in
    prediction_module._add_technical_indicators (after B1 fix, 2026-05-21).
    Inputs: df with columns 'high', 'low', 'close', 'volume_coin'.
    """
    if df_window.empty:
        return {"poc": None, "vah": None, "val": None, "total_vol": 0.0, "n_bars": 0}
    price_min = float(df_window["low"].min())
    price_max = float(df_window["high"].max())
    n_bars = len(df_window)
    if price_min >= price_max:
        return {
            "poc": (price_min + price_max) / 2.0,
            "vah": price_max,
            "val": price_min,
            "total_vol": float(df_window["volume_coin"].sum()),
            "n_bars": n_bars,
            "degenerate": True,
        }
    bin_edges = np.linspace(price_min, price_max, num_bins + 1)
    typical = (df_window["high"].values + df_window["low"].values + df_window["close"].values) / 3.0
    vols = df_window["volume_coin"].values.astype(float)
    bin_idx = np.clip(np.digitize(typical, bin_edges) - 1, 0, num_bins - 1)
    profile = np.zeros(num_bins)
    np.add.at(profile, bin_idx, vols)
    total_vol = float(profile.sum())
    if total_vol == 0:
        return {
            "poc": (price_min + price_max) / 2.0,
            "vah": price_max,
            "val": price_min,
            "total_vol": 0.0,
            "n_bars": n_bars,
            "zero_volume": True,
        }
    poc_bin = int(np.argmax(profile))
    poc = float((bin_edges[poc_bin] + bin_edges[poc_bin + 1]) / 2.0)
    target_vol = total_vol * value_area_pct
    va_vol = profile[poc_bin]
    upper_i, lower_i = poc_bin, poc_bin
    while va_vol < target_vol:
        up_avail = profile[upper_i + 1] if upper_i + 1 < num_bins else 0.0
        lo_avail = profile[lower_i - 1] if lower_i - 1 >= 0 else 0.0
        if up_avail >= lo_avail and upper_i + 1 < num_bins:
            upper_i += 1
            va_vol += profile[upper_i]
        elif lower_i - 1 >= 0:
            lower_i -= 1
            va_vol += profile[lower_i]
        else:
            break
    vah = float(bin_edges[upper_i + 1])
    val = float(bin_edges[lower_i])
    return {
        "poc": poc, "vah": vah, "val": val,
        "total_vol": total_vol, "n_bars": n_bars,
        "price_min": price_min, "price_max": price_max,
        "poc_bin": poc_bin, "upper_i": upper_i, "lower_i": lower_i,
    }


def _per_bar_diff(native_4h: pd.DataFrame, resampled_4h: pd.DataFrame) -> pd.DataFrame:
    """Inner-join the two 4H sets on timestamp, compute per-column abs and rel diffs."""
    join_idx = native_4h.index.intersection(resampled_4h.index)
    n_native_only = len(native_4h.index.difference(resampled_4h.index))
    n_resample_only = len(resampled_4h.index.difference(native_4h.index))
    print(f"  alignment: {len(join_idx)} shared bars  |  native-only={n_native_only}  resample-only={n_resample_only}")
    if n_native_only > 0:
        sample = native_4h.index.difference(resampled_4h.index)[:5]
        print(f"    native-only sample timestamps: {list(sample)}")
    if n_resample_only > 0:
        sample = resampled_4h.index.difference(native_4h.index)[:5]
        print(f"    resample-only sample timestamps: {list(sample)}")
    if len(join_idx) == 0:
        return pd.DataFrame()
    a = native_4h.loc[join_idx].sort_index()
    b = resampled_4h.loc[join_idx].sort_index()
    out = pd.DataFrame(index=join_idx)
    for col in ("open", "high", "low", "close", "volume_coin", "volume_usd"):
        out[f"{col}_native"]   = a[col].values
        out[f"{col}_resample"] = b[col].values
        diff = a[col].values - b[col].values
        out[f"{col}_diff"]    = diff
        denom = np.where(np.abs(a[col].values) > 1e-12, a[col].values, np.nan)
        out[f"{col}_rel"]     = diff / denom
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Compare OKX native 4H vs resampled-from-1m 4H bars (POC/VAH cause hunt).")
    ap.add_argument("--symbol", default="BTC")
    ap.add_argument("--days", type=int, default=10, help="size of the comparison window")
    ap.add_argument("--pre-buffer-days", type=int, default=6,
                    help="extra older days to fetch so the last 30 4H bars all have full neighbours (default 6 = 36 4H bars)")
    ap.add_argument("--out-dir", default="compare_4h_runs")
    args = ap.parse_args()

    inst_id = f"{args.symbol}-USDT-SWAP"
    now_ms = int(time.time() * 1000)
    # 4H bars open at UTC 00/04/08/12/16/20 — round end_ms down to last completed 4h boundary
    end_ms = (now_ms // (240 * 60 * 1000)) * (240 * 60 * 1000)
    start_ms = end_ms - args.days * 24 * 60 * 60 * 1000
    # For the 1m fetch, include pre-buffer so we can resample without truncating
    # the first 4H bar of the comparison window.
    fetch_start_ms = start_ms - args.pre_buffer_days * 24 * 60 * 60 * 1000

    ts_run = dt.datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out_dir) / f"{args.symbol}_{args.days}d_{ts_run}"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"=== experiment: {inst_id} | window {args.days}d (+{args.pre_buffer_days}d pre-buffer) ===")
    print(f"=== outputs:    {out_dir} ===")

    # 1) Native 4H from REST
    native_candles = _fetch_candles(inst_id, "4H", start_ms, end_ms)
    native_4h = _candles_to_df(native_candles)

    # 2) 1m from REST (wider window)
    one_min_candles = _fetch_candles(inst_id, "1m", fetch_start_ms, end_ms)
    one_min_df = _candles_to_df(one_min_candles)

    if native_4h.empty or one_min_df.empty:
        print("ERROR: empty fetch result — cannot compare")
        return 2

    # 3) Resample 1m -> 240m using the production function
    resampled_4h = _resample_1m_to_240m(one_min_df)
    # Trim resampled to comparison window
    resampled_4h = resampled_4h.loc[(resampled_4h.index >= pd.Timestamp(start_ms, unit="ms")) &
                                     (resampled_4h.index <= pd.Timestamp(end_ms, unit="ms"))]

    print(f"  native_4h rows = {len(native_4h)}    resampled_4h rows = {len(resampled_4h)}")
    print(f"  native_4h first/last  : {native_4h.index[0]}  ..  {native_4h.index[-1]}")
    print(f"  resampled first/last  : {resampled_4h.index[0]}  ..  {resampled_4h.index[-1]}")

    # 4) Per-bar diff
    diff = _per_bar_diff(native_4h, resampled_4h)
    diff_path = out_dir / "per_bar_diff.csv"
    diff.to_csv(diff_path)
    print(f"  per_bar_diff written:  {diff_path}  ({len(diff)} rows)")

    # 5) POC/VAH/VAL on the LAST 30 bars (the production window for the global frame)
    window_n = 30
    last_native = native_4h.tail(window_n)
    last_resampled = resampled_4h.tail(window_n)
    vp_native    = _compute_vp(last_native)
    vp_resampled = _compute_vp(last_resampled)
    poc_compare = {
        "window_size_bars": window_n,
        "window_native_first":    str(last_native.index[0])    if len(last_native)    else None,
        "window_native_last":     str(last_native.index[-1])   if len(last_native)    else None,
        "window_resampled_first": str(last_resampled.index[0]) if len(last_resampled) else None,
        "window_resampled_last":  str(last_resampled.index[-1])if len(last_resampled) else None,
        "native":    vp_native,
        "resampled": vp_resampled,
        "poc_diff_usd":  None,
        "vah_diff_usd":  None,
        "val_diff_usd":  None,
    }
    if vp_native["poc"] is not None and vp_resampled["poc"] is not None:
        poc_compare["poc_diff_usd"] = vp_native["poc"] - vp_resampled["poc"]
        poc_compare["vah_diff_usd"] = vp_native["vah"] - vp_resampled["vah"]
        poc_compare["val_diff_usd"] = vp_native["val"] - vp_resampled["val"]
    poc_path = out_dir / "poc_compare.json"
    with open(poc_path, "w") as f:
        json.dump(poc_compare, f, indent=2, default=str)
    print(f"  poc_compare written:   {poc_path}")

    # 6) Human verdict
    if diff.empty:
        verdict = "NO SHARED TIMESTAMPS — alignment mismatch. Check the 'native-only' / 'resample-only' samples above."
    else:
        max_abs_vol_diff = diff["volume_coin_diff"].abs().max()
        max_rel_vol_diff = diff["volume_coin_rel"].abs().max()
        max_abs_close_diff = diff["close_diff"].abs().max()
        max_rel_close_diff = diff["close_rel"].abs().max()
        max_abs_high_diff  = diff["high_diff"].abs().max()
        max_abs_low_diff   = diff["low_diff"].abs().max()
        # Identical bars to N significant digits?
        n_close_equal     = int(np.isclose(diff["close_native"], diff["close_resample"], rtol=1e-9, atol=1e-9).sum())
        n_vol_equal       = int(np.isclose(diff["volume_coin_native"], diff["volume_coin_resample"], rtol=1e-9, atol=1e-9).sum())
        n_total = len(diff)
        verdict = [
            f"bars compared:        {n_total}",
            f"close identical:      {n_close_equal}/{n_total}  ({n_close_equal/n_total:.1%})",
            f"volume identical:     {n_vol_equal}/{n_total}  ({n_vol_equal/n_total:.1%})",
            f"max |close_diff|:     {max_abs_close_diff:.6f}  ({max_rel_close_diff:.2e} rel)",
            f"max |high_diff|:      {max_abs_high_diff:.6f}",
            f"max |low_diff|:       {max_abs_low_diff:.6f}",
            f"max |volume_diff|:    {max_abs_vol_diff:.6f}  ({max_rel_vol_diff:.2e} rel)",
            "",
            f"POC native       = {vp_native['poc']}",
            f"POC resampled    = {vp_resampled['poc']}",
            f"POC diff (USD)   = {poc_compare['poc_diff_usd']}",
            f"VAH native       = {vp_native['vah']}",
            f"VAH resampled    = {vp_resampled['vah']}",
            f"VAH diff (USD)   = {poc_compare['vah_diff_usd']}",
            f"VAL diff (USD)   = {poc_compare['val_diff_usd']}",
            "",
        ]
        # Worst per-column rows for inspection
        for col in ("close", "volume_coin"):
            worst = diff.reindex(diff[f"{col}_diff"].abs().sort_values(ascending=False).index).head(5)
            verdict.append(f"-- worst-5 by |{col}_diff| --")
            for ts, row in worst.iterrows():
                verdict.append(f"  {ts}  native={row[f'{col}_native']:>16.6f}  "
                               f"resample={row[f'{col}_resample']:>16.6f}  "
                               f"diff={row[f'{col}_diff']:>14.6f}  rel={row[f'{col}_rel']:.2e}")
        verdict.append("")
        # Diagnosis hint
        if n_close_equal == n_total and n_vol_equal == n_total:
            verdict.append("VERDICT: OKX-native 4H ≡ resample(1m). The POC drift between prod and local")
            verdict.append("         is NOT caused by 4H aggregation. Investigate elsewhere (binning logic,")
            verdict.append("         different source for 1m on prod vs local CSV, etc.)")
        else:
            verdict.append("VERDICT: 4H bars differ between native and resampled.  Mechanism is")
            verdict.append("         confirmed: the GLOBAL TF frame can hold different bars depending on")
            verdict.append("         construction path. Next step: confirm prod actually uses one path")
            verdict.append("         and local uses the other (search clients/okx.py for global TF WS")
            verdict.append("         subscription vs main.py for the resample-on-init code path).")
        verdict = "\n".join(verdict)

    summary_path = out_dir / "summary.txt"
    with open(summary_path, "w") as f:
        f.write(verdict + "\n")
    print()
    print("=== SUMMARY ===")
    print(verdict)
    print()
    print(f"Artifacts: {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
