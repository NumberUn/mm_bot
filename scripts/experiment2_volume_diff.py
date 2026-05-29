#!/usr/bin/env python3
"""Experiment 2: where is the volume_coin drift coming from?

After experiment 1 (`scripts/compare_4h_vs_resampled.py`) confirmed that
OKX-native 4H bars are bit-identical to resample(REST-1m → 240m), POC_global
still differs between prod and local compliance sim by hundreds of USD.

Mechanism candidates (require data to choose):
  #1 prod's `compute_data_df['global']` is built incrementally via
     `extend_dataframe_with_candle` from WS-streamed bars; local sim builds
     it via `build_timeframe_ohlcv_dataframes_from_short_timeframe` on a
     full 1m CSV. Incremental path could double-count or drop a tick on a
     boundary. Provable by diff: prod-CSV 1m bars vs REST 1m bars for the
     same timestamps.
  #2 prod and compliance read different 1m sources. Prod writes its own
     rolling `historical_candles_BTC_1m.csv` from WS data; compliance uses
     `historical_1m/1m_BTC_150d_okx.csv` (separate fetch). Provable by diff:
     prod-CSV vs master CSV.
  #3 `volume_coin` formula differs (e.g. WS path does `sz / contract_value`
     in clients/okx.py:_update_public_trades; REST returns raw row[5]).
     Provable by REST vs both CSVs.

This script does all three pairwise diffs on a shared timestamp window and
prints a verdict + per-bar diffs and end-of-window POC/VAH/VAL using the
PRODUCTION volume-profile code on each source's last-30 4H bars.

Hard rules:
- No code changes to trade_simulator / prediction_module / clients.
- No API keys; uses the same public history-candles REST endpoint as
  scripts/fetch_okx_1h_top_swaps.py.
- All outputs under --out-dir; nothing else touched.

Usage:
    python scripts/experiment2_volume_diff.py \\
        --prod-csv    experiment_2_volume_diff/inputs/prod_historical_candles_BTC_1m.csv \\
        --master-csv  historical_1m/1m_BTC_150d_okx.csv \\
        --start       2026-04-27T10:46:18 \\
        --end         2026-05-23T22:58:36 \\
        --symbol      BTC \\
        --out-dir     experiment_2_volume_diff
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from core.timeframe_candles import build_timeframe_ohlcv_dataframes_from_short_timeframe  # noqa: E402


OKX_BASE = "https://www.okx.com"
HISTORY_CANDLES_PATH = "/api/v5/market/history-candles"
REQ_INTERVAL_SEC = 0.12
MAX_RETRIES = 5


# ---------------------------------------------------------------------------
# CSV loaders (lossy/dedup just like the production loaders) ----------------
# ---------------------------------------------------------------------------

OHLCV_COLS = ["open", "high", "low", "close", "volume_coin", "volume_usd"]


def _load_csv(path: Path, source_label: str) -> pd.DataFrame:
    """Load a 1m OHLCV CSV into a tz-naive DatetimeIndex'd DataFrame.

    Ignores any extra columns (prod CSV has a duplicate 'volume' col which
    main.py:131 sets equal to volume_coin — we want only the canonical
    volume_coin).
    """
    if not path.exists():
        raise FileNotFoundError(f"{source_label} CSV not found: {path}")
    print(f"  load {source_label:>7s}: {path}")
    df = pd.read_csv(path, usecols=["timestamp"] + OHLCV_COLS)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df = df.set_index("timestamp").sort_index()
    if df.index.duplicated().any():
        n_dup = int(df.index.duplicated().sum())
        df = df[~df.index.duplicated(keep="last")]
        print(f"    deduped {n_dup} rows on timestamp")
    print(f"    rows={len(df):,}  range=[{df.index[0]} .. {df.index[-1]}]")
    return df


# ---------------------------------------------------------------------------
# REST fetch (third source) -------------------------------------------------
# ---------------------------------------------------------------------------


def _fetch_rest_1m(inst_id: str, start_ms: int, end_ms: int) -> pd.DataFrame:
    """Page backwards from end_ms to start_ms via OKX history-candles bar=1m.

    Returns tz-naive DataFrame with the same column layout as the CSV loaders.
    """
    after = end_ms
    out: dict[int, dict] = {}
    batches = 0
    print(f"  rest fetch 1m: window=[{pd.to_datetime(start_ms, unit='ms')} .. {pd.to_datetime(end_ms, unit='ms')}]")
    while True:
        params = {"instId": inst_id, "bar": "1m", "after": str(after), "limit": "300"}
        ok = False
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                r = requests.get(OKX_BASE + HISTORY_CANDLES_PATH, params=params, timeout=20)
            except requests.RequestException as e:
                print(f"    net error attempt {attempt}: {e}", flush=True)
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
                break
            ok = True
            break
        if not ok:
            break
        rows = body.get("data") or []
        time.sleep(REQ_INTERVAL_SEC)
        if not rows:
            break
        oldest = None
        for row in rows:
            ts = int(row[0])
            if ts < start_ms:
                continue
            if ts in out:
                continue
            # OKX row: [ts, o, h, l, c, vol_coin, vol_quote_coin, vol_quote_ccy, confirmed]
            out[ts] = {
                "timestamp":   pd.to_datetime(ts, unit="ms"),
                "open":        float(row[1]),
                "high":        float(row[2]),
                "low":         float(row[3]),
                "close":       float(row[4]),
                "volume_coin": float(row[5]),
                "volume_usd":  float(row[7]),
            }
            oldest = ts if oldest is None else min(oldest, ts)
        batches += 1
        if batches % 20 == 0:
            print(f"    batches={batches}  collected={len(out):,}  oldest={pd.to_datetime(oldest, unit='ms') if oldest else '?'}", flush=True)
        if oldest is None or oldest <= start_ms:
            break
        after = oldest
    df = pd.DataFrame(list(out.values())).set_index("timestamp").sort_index()
    print(f"    rest done: rows={len(df):,}  batches={batches}  range=[{df.index[0]} .. {df.index[-1]}]")
    return df


# ---------------------------------------------------------------------------
# Pairwise diff -------------------------------------------------------------
# ---------------------------------------------------------------------------


def _pairwise(a: pd.DataFrame, b: pd.DataFrame, label_a: str, label_b: str) -> dict:
    """Inner-join on index, diff all OHLCV columns. Returns summary dict and writes details."""
    join_idx = a.index.intersection(b.index)
    only_a = len(a.index.difference(b.index))
    only_b = len(b.index.difference(a.index))
    if len(join_idx) == 0:
        return {
            "label": f"{label_a} vs {label_b}",
            "shared": 0,
            f"only_{label_a}": only_a,
            f"only_{label_b}": only_b,
            "error": "no shared timestamps",
        }
    aa = a.loc[join_idx].sort_index()
    bb = b.loc[join_idx].sort_index()
    summary = {
        "label": f"{label_a} vs {label_b}",
        "shared": int(len(join_idx)),
        f"only_{label_a}": int(only_a),
        f"only_{label_b}": int(only_b),
    }
    for col in OHLCV_COLS:
        diff_vals = aa[col].values - bb[col].values
        denom = np.where(np.abs(aa[col].values) > 1e-12, aa[col].values, np.nan)
        rel = diff_vals / denom
        eq_strict = int(np.isclose(aa[col].values, bb[col].values, rtol=1e-9, atol=1e-9).sum())
        eq_loose  = int(np.isclose(aa[col].values, bb[col].values, rtol=1e-6, atol=1e-6).sum())
        summary[col] = {
            "identical_strict": eq_strict,
            "identical_strict_pct": eq_strict / len(join_idx),
            "identical_loose_1e-6": eq_loose,
            "max_abs_diff": float(np.nanmax(np.abs(diff_vals))) if len(diff_vals) else None,
            "max_rel_diff": float(np.nanmax(np.abs(rel))) if len(rel) else None,
        }
    return summary, aa, bb, join_idx


def _worst_n(a: pd.DataFrame, b: pd.DataFrame, label_a: str, label_b: str, col: str, n: int = 10) -> pd.DataFrame:
    """Return top-N rows where the column diverges most."""
    diff = (a[col] - b[col]).abs()
    worst_idx = diff.sort_values(ascending=False).head(n).index
    out = pd.DataFrame({
        "ts": worst_idx,
        f"{label_a}_{col}": a.loc[worst_idx, col].values,
        f"{label_b}_{col}": b.loc[worst_idx, col].values,
        "diff_abs": (a.loc[worst_idx, col] - b.loc[worst_idx, col]).values,
        "diff_rel": ((a.loc[worst_idx, col] - b.loc[worst_idx, col]) / a.loc[worst_idx, col].replace(0, np.nan)).values,
    })
    return out


# ---------------------------------------------------------------------------
# POC/VAH/VAL on last 30 4H bars (production algorithm) ---------------------
# ---------------------------------------------------------------------------


def _resample_1m_to_240m(df_1m: pd.DataFrame) -> pd.DataFrame:
    out = build_timeframe_ohlcv_dataframes_from_short_timeframe(
        short_timeframe_ohlcv=df_1m,
        short_timeframe_minutes=1,
        timeframe_minutes_by_group_name={"global": 240},
        drop_incomplete_aggregations=True,
    )
    return out["global"]


def _compute_vp(df_window: pd.DataFrame, num_bins: int = 50, value_area_pct: float = 0.70) -> dict:
    if df_window.empty:
        return {"poc": None, "vah": None, "val": None, "n_bars": 0}
    price_min = float(df_window["low"].min())
    price_max = float(df_window["high"].max())
    n = len(df_window)
    if price_min >= price_max:
        return {"poc": (price_min + price_max) / 2.0, "vah": price_max, "val": price_min,
                "total_vol": float(df_window["volume_coin"].sum()), "n_bars": n}
    bin_edges = np.linspace(price_min, price_max, num_bins + 1)
    typical = (df_window["high"].values + df_window["low"].values + df_window["close"].values) / 3.0
    vols = df_window["volume_coin"].values.astype(float)
    bin_idx = np.clip(np.digitize(typical, bin_edges) - 1, 0, num_bins - 1)
    profile = np.zeros(num_bins)
    np.add.at(profile, bin_idx, vols)
    total_vol = float(profile.sum())
    if total_vol == 0:
        return {"poc": (price_min + price_max) / 2.0, "vah": price_max, "val": price_min,
                "total_vol": 0.0, "n_bars": n}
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
    return {
        "poc": poc, "vah": float(bin_edges[upper_i + 1]), "val": float(bin_edges[lower_i]),
        "total_vol": total_vol, "n_bars": n,
        "price_min": price_min, "price_max": price_max,
        "poc_bin": poc_bin, "upper_i": upper_i, "lower_i": lower_i,
        "first_ts": str(df_window.index[0]), "last_ts": str(df_window.index[-1]),
    }


# ---------------------------------------------------------------------------
# Main ----------------------------------------------------------------------
# ---------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description="Three-way 1m volume diff (prod CSV / master CSV / REST) + POC compute per source.")
    ap.add_argument("--prod-csv",   required=True, help="Path to prod's historical_candles_BTC_1m.csv (scp'd locally).")
    ap.add_argument("--master-csv", required=True, help="Path to compliance master CSV (from runtime_sim_config.ini COMPUTE_CANDLES).")
    ap.add_argument("--start",      required=True, help="UTC start of diff window, ISO (e.g. 2026-04-27T10:46:18).")
    ap.add_argument("--end",        required=True, help="UTC end of diff window, ISO.")
    ap.add_argument("--symbol",     default="BTC")
    ap.add_argument("--out-dir",    default="experiment_2_volume_diff")
    args = ap.parse_args()

    inst_id = f"{args.symbol}-USDT-SWAP"
    start_ts = pd.Timestamp(args.start)
    end_ts   = pd.Timestamp(args.end)
    start_ms = int(start_ts.value // 1_000_000)
    end_ms   = int(end_ts.value // 1_000_000)

    ts_run = dt.datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out_dir) / f"run_{ts_run}"
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"=== experiment 2: 1m volume diff ===")
    print(f"=== window: {start_ts} .. {end_ts} ===")
    print(f"=== outputs: {out_dir} ===\n")

    # --- 1) Load three sources -------------------------------------------
    print("[1/4] Loading sources")
    prod   = _load_csv(Path(args.prod_csv),   "prod")
    master = _load_csv(Path(args.master_csv), "master")
    rest   = _fetch_rest_1m(inst_id, start_ms, end_ms)

    # Trim all three to the comparison window
    prod   = prod.loc[  (prod.index   >= start_ts) & (prod.index   <= end_ts)]
    master = master.loc[(master.index >= start_ts) & (master.index <= end_ts)]
    rest   = rest.loc[  (rest.index   >= start_ts) & (rest.index   <= end_ts)]
    print(f"\n  after window-trim: prod={len(prod):,}  master={len(master):,}  rest={len(rest):,}")

    # --- 2) Pairwise diffs ------------------------------------------------
    print("\n[2/4] Pairwise diffs")
    pairs = [
        ("prod",   prod,   "rest",   rest),
        ("master", master, "rest",   rest),
        ("prod",   prod,   "master", master),
    ]
    all_summaries: list[dict] = []
    for la, a, lb, b in pairs:
        result = _pairwise(a, b, la, lb)
        if isinstance(result, tuple):
            summ, aa, bb, _join = result
            # Write worst-N CSV for volume_coin
            worst_vol  = _worst_n(aa, bb, la, lb, "volume_coin", n=20)
            worst_close = _worst_n(aa, bb, la, lb, "close", n=20)
            worst_vol.to_csv(out_dir / f"worst20_volume_{la}_vs_{lb}.csv", index=False)
            worst_close.to_csv(out_dir / f"worst20_close_{la}_vs_{lb}.csv", index=False)
        else:
            summ = result
        all_summaries.append(summ)

    # --- 3) POC/VAH/VAL per source (last 30 4H bars in the window) -------
    print("\n[3/4] POC/VAH/VAL per source (last 30 4H bars)")
    poc_compare = {}
    for label, df_1m in (("prod", prod), ("master", master), ("rest", rest)):
        if df_1m.empty:
            poc_compare[label] = {"error": "empty source"}
            continue
        df_4h = _resample_1m_to_240m(df_1m)
        df_4h = df_4h.loc[df_4h.index <= end_ts]
        last30 = df_4h.tail(30)
        vp = _compute_vp(last30)
        poc_compare[label] = vp
        print(f"  {label:>6s}: n_4h={len(df_4h)}  last30=[{last30.index[0]} .. {last30.index[-1]}]"
              f"  POC={vp.get('poc')}  VAH={vp.get('vah')}  VAL={vp.get('val')}")

    # --- 4) Write outputs + verdict --------------------------------------
    print("\n[4/4] Writing outputs")
    with open(out_dir / "diff_summary.json", "w") as f:
        json.dump({"pairs": all_summaries, "poc": poc_compare}, f, indent=2, default=str)

    # Build verdict
    verdict_lines = ["=== SUMMARY ===\n"]
    for s in all_summaries:
        if "error" in s:
            verdict_lines.append(f"{s['label']}: {s['error']}")
            continue
        # Extract the two labels from "label_a vs label_b" — used both for the
        # banner and to pull the only_<label> counts. Backslashes inside an
        # f-string expression aren't allowed, so split outside.
        label_parts = s["label"].split(" vs ")
        la, lb = (label_parts + [""])[:2]
        only_a = s.get(f"only_{la}")
        only_b = s.get(f"only_{lb}")
        verdict_lines.append(f"--- {s['label']} ---")
        verdict_lines.append(f"  shared_minutes: {s['shared']:,}   only_{la}={only_a}   only_{lb}={only_b}")
        for col in OHLCV_COLS:
            c = s[col]
            verdict_lines.append(
                f"  {col:>12s}: identical={c['identical_strict']:,}/{s['shared']:,} "
                f"({c['identical_strict_pct']:.1%}) "
                f"max_abs={c['max_abs_diff']:.6g}  max_rel={c['max_rel_diff']:.2e}"
            )
        verdict_lines.append("")
    verdict_lines.append("--- POC / VAH / VAL on last 30 4H bars per source ---")
    for label, vp in poc_compare.items():
        if "error" in vp:
            verdict_lines.append(f"  {label}: {vp['error']}")
            continue
        verdict_lines.append(
            f"  {label:>6s}: POC={vp.get('poc')}  VAH={vp.get('vah')}  VAL={vp.get('val')}"
            f"  (n_bars={vp.get('n_bars')}, window=[{vp.get('first_ts')} .. {vp.get('last_ts')}])"
        )
    # Compute POC pairwise diffs
    if all("poc" in v for v in poc_compare.values() if "error" not in v):
        ps = {k: v["poc"] for k, v in poc_compare.items() if "poc" in v}
        verdict_lines.append("")
        verdict_lines.append("  POC diffs (USD):")
        verdict_lines.append(f"    prod   - rest   = {(ps.get('prod', 0) - ps.get('rest', 0)) if 'prod' in ps and 'rest' in ps else 'n/a'}")
        verdict_lines.append(f"    master - rest   = {(ps.get('master', 0) - ps.get('rest', 0)) if 'master' in ps and 'rest' in ps else 'n/a'}")
        verdict_lines.append(f"    prod   - master = {(ps.get('prod', 0) - ps.get('master', 0)) if 'prod' in ps and 'master' in ps else 'n/a'}")

    verdict_lines.append("")
    # Diagnostic guidance based on which pair drifts
    verdict_lines.append("--- Mechanism guidance ---")
    verdict_lines.append("  If prod ≡ rest ≡ master (volume identical across all three) → POC drift is")
    verdict_lines.append("    NOT in the 1m data. Look at how compute_data_df['global'] is built/maintained")
    verdict_lines.append("    (incremental vs resample, WS append path).")
    verdict_lines.append("  If prod ≠ rest but master ≡ rest → WS path on prod writes different volume than")
    verdict_lines.append("    REST returns. Check clients/okx.py _update_public_trades volume aggregation.")
    verdict_lines.append("  If master ≠ rest but prod ≡ rest → master CSV (1m_BTC_150d_okx.csv) was")
    verdict_lines.append("    fetched/processed differently. Re-fetch master from same endpoint with same")
    verdict_lines.append("    semantics OR have compliance use a freshly-fetched window.")
    verdict_lines.append("  If both prod and master diverge from rest in different ways → cumulative —")
    verdict_lines.append("    inspect each pair's worst20_volume_*.csv to localize the row patterns.")
    verdict = "\n".join(verdict_lines)

    with open(out_dir / "summary.txt", "w") as f:
        f.write(verdict + "\n")
    print()
    print(verdict)
    print()
    print(f"Artifacts: {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
