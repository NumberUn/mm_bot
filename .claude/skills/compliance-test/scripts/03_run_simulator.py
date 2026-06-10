#!/usr/bin/env python3
"""
Step 03: run trade_simulator.simulate_market_making() via a wrapper.

This script DOES NOT modify trade_simulator.py. It composes a synthetic
runtime config inside the run-dir (live_config_snapshot.ini + secrets +
SEC_CANDLES + COMPUTE_CANDLES paths), then runs trade_simulator in a
subprocess with three wrapper-only safety/correctness patches injected
BEFORE the import:

  1. SAFETY: sys.modules['clients.okx'] is replaced with a fake module
     exposing a benign OKXClient stub. The real OKXClient constructor
     unconditionally calls cancel_all_orders() against the configured
     account — on this machine the same account the live bot is running.
     The stub never touches any private API; instrument metadata
     (tick_size, step_size, etc.) is fetched from the OKX public REST
     endpoint /api/v5/public/instruments.

  2. CORRECTNESS: trade_simulator.plot_performance is replaced with a
     no-op. There is a pre-existing ZeroDivisionError in plot_performance
     (line ~1412) that crashes the run after the simulation completes.
     The compliance report doesn't need the plot — deal-by-deal capture
     happens via the execute_order monkey-patch below.

  3. CAPTURE: MarketMakingSimulator.execute_order is wrapped to also
     write each fill to <run_dir>/outputs/local_sim_deals.csv with
     ms-precision timestamps (the regular print loses sub-minute
     resolution).

stdout/stderr of the simulator are tee'd to <run_dir>/outputs/simulator.log
via subprocess.

Standalone usage:
  python .claude/skills/compliance-test/scripts/03_run_simulator.py \
      --run-dir runs/compliance_20260521_114611_BTC
"""
from __future__ import annotations
import argparse
import configparser
import os
import subprocess
import sys
import textwrap
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[4]


def gate(passed: bool, msg: str) -> None:
    label = "[GATE] step 03 " + ("passed: " if passed else "FAILED: ")
    print(label + msg, flush=True)
    if not passed:
        sys.exit(2)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run trade_simulator for compliance test")
    p.add_argument("--run-dir", required=True, type=Path)
    p.add_argument("--force", action="store_true")
    return p.parse_args()


ADDED_SETTINGS_KEYS = {"sec_candles", "compute_candles"}  # the only legal additions


def compose_runtime_config(run_dir: Path, init_cfg: configparser.ConfigParser) -> Path:
    """
    Build runtime_sim_config.ini from FROZEN live_config_snapshot.ini
    plus secrets, plus the two candle paths. COMPUTE_CANDLES points at
    the master (long history), not at the run-dir window slice — the
    simulator needs lookback for indicator warm-up.
    """
    snapshot_path = run_dir / "live_config_snapshot.ini"
    if not snapshot_path.exists():
        gate(False, f"snapshot missing: {snapshot_path} — re-run step 00")
    secrets_path = REPO_ROOT / "live_configs" / "secrets.ini"

    snapshot = configparser.ConfigParser()
    snapshot.read(snapshot_path)
    if not snapshot.has_section("SETTINGS"):
        gate(False, f"snapshot has no [SETTINGS]: {snapshot_path}")

    secrets = configparser.ConfigParser()
    secrets.read(secrets_path)

    out = configparser.ConfigParser()
    out["SETTINGS"] = dict(snapshot["SETTINGS"])

    sec_csv = str((run_dir / init_cfg["CANDLES"]["SEC_CANDLES_CSV"]).resolve())
    # COMPUTE_CANDLES preference order:
    #   1. CANDLES.COMPUTE_CANDLES_CSV (per-run trimmed slice, written by
    #      step 02c when window is short — see 02c_trim_compute_csv_to_window.py).
    #   2. CANDLES.MASTER_SHORT_CSV (long history at repo root) — fallback.
    # The trimmed slice is sized to `[window_start - lookback_days, window_end]`
    # where lookback_days is derived from active TFs via core/enums.data_timespan
    # (no hardcode). For short windows it makes the predict-cache rebuild
    # multiples faster; for long windows step 02c skips and we fall back here.
    compute_rel = init_cfg["CANDLES"].get("COMPUTE_CANDLES_CSV", "").strip()
    if compute_rel:
        compute_path = (run_dir / compute_rel).resolve()
        if not compute_path.exists():
            gate(False, f"COMPUTE_CANDLES_CSV configured but missing: {compute_path}")
        master_csv = str(compute_path)
        print(f"[wrapper] COMPUTE_CANDLES = per-run slice {compute_rel} "
              f"(from CANDLES.COMPUTE_CANDLES_CSV)", flush=True)
    else:
        master_csv = str((REPO_ROOT / init_cfg["CANDLES"]["MASTER_SHORT_CSV"]).resolve())
        print(f"[wrapper] COMPUTE_CANDLES = master {init_cfg['CANDLES']['MASTER_SHORT_CSV']} "
              f"(no per-run slice configured — step 02c was skipped or absent)", flush=True)

    for k in ("SEC_CANDLES", "COMPUTE_CANDLES"):
        if k.lower() in (kk.lower() for kk in snapshot["SETTINGS"].keys()):
            gate(False, f"snapshot already contains [{k}] — refusing to overwrite.")
    out["SETTINGS"]["SEC_CANDLES"] = sec_csv
    out["SETTINGS"]["COMPUTE_CANDLES"] = master_csv

    for section in ("TELEGRAM", "OKX"):
        if secrets.has_section(section):
            out[section] = dict(secrets[section])

    runtime_path = run_dir / "runtime_sim_config.ini"
    with runtime_path.open("w") as f:
        out.write(f)

    print("==RUNTIME SETTINGS (sourced from live_config_snapshot.ini)==", flush=True)
    for k in sorted(out["SETTINGS"].keys()):
        marker = " [added]" if k.lower() in ADDED_SETTINGS_KEYS else ""
        print(f"  {k} = {out['SETTINGS'][k]}{marker}", flush=True)

    snap_keys = {k.lower() for k in snapshot["SETTINGS"].keys()}
    run_keys = {k.lower() for k in out["SETTINGS"].keys()}
    diff_added = run_keys - snap_keys - ADDED_SETTINGS_KEYS
    diff_dropped = snap_keys - run_keys
    if diff_added or diff_dropped:
        gate(False, f"settings drift: added={sorted(diff_added)} dropped={sorted(diff_dropped)}")
    return runtime_path


def write_wrapper(run_dir: Path, runtime_cfg: Path, init_cfg: configparser.ConfigParser) -> Path:
    start_balance = float(init_cfg["INIT"]["START_BALANCE"])
    start_position = float(init_cfg["INIT"]["START_POSITION"])
    start_pos_price = float(init_cfg["INIT"]["START_POS_PRICE"])
    deals_csv = run_dir / "outputs" / "local_sim_deals.csv"
    coin = init_cfg["META"]["COIN"]

    wrapper_src = textwrap.dedent(f"""\
        # AUTO-GENERATED by compliance-test/03_run_simulator.py
        # Do not edit. Re-run the skill to regenerate.

        import csv
        import json
        import sys
        import types
        import urllib.request

        sys.argv = [sys.argv[0], {str(runtime_cfg.resolve())!r}]
        sys.path.insert(0, {str(REPO_ROOT)!r})

        # ====================================================================
        # SAFETY PATCH: replace clients.okx with a benign stub BEFORE
        # trade_simulator imports OKXClient. The real ctor calls
        # cancel_all_orders/cancel_all_algo_orders against the configured
        # account. Stub never touches any private API.
        # ====================================================================
        _COIN = {coin!r}

        def _fetch_instrument_public(symbol):
            inst_id = f"{{symbol}}-USDT-SWAP"
            url = (
                "https://www.okx.com/api/v5/public/instruments"
                f"?instType=SWAP&instId={{inst_id}}"
            )
            req = urllib.request.Request(url, headers={{"User-Agent": "compliance-test/0.1"}})
            with urllib.request.urlopen(req, timeout=10) as r:
                payload = json.loads(r.read())
            if payload.get("code") != "0" or not payload.get("data"):
                raise RuntimeError(f"OKX /public/instruments error: {{payload}}")
            inst = payload["data"][0]
            ct_val = float(inst["ctVal"])
            if inst["ctType"] == "linear":
                contract_value = 1 / ct_val
            else:
                contract_value = ct_val
            step_size = float(inst["lotSz"]) / contract_value
            min_size = float(inst["minSz"]) / contract_value
            tick_str = str(inst["tickSz"])
            if "." in tick_str:
                price_precision = len(tick_str.split(".")[1])
            elif "-" in tick_str:
                price_precision = int(tick_str.split("-")[1])
            else:
                price_precision = 0
            qty_precision = len(str(step_size).split(".")[1]) if "." in str(step_size) else 1
            return {{
                "instrument_id": inst["instId"],
                "instrument_id_code": inst.get("instIdCode", 0),
                "coin": inst["ctValCcy"],
                "state": inst["state"],
                "settleCcy": inst["settleCcy"],
                "tick_size": float(inst["tickSz"]),
                "step_size": step_size,
                "contract_value": contract_value,
                "quantity_precision": qty_precision,
                "min_size": min_size,
                "price_precision": price_precision,
            }}

        class _SafeOKXClient:
            \"\"\"Stub OKXClient — public-API instrument lookup only, no destructive ops.\"\"\"
            def __init__(self, config=None, settings=None, bot=None, candles=None, lite_mode=False):
                self.symbol = (settings or {{}}).get("COIN", _COIN)
                self.database = None
                # Best-effort populate api_key/secret/passphrase so attr access
                # doesn't crash deep in code that reads them.
                self.api_key = ""
                self.api_secret = ""
                self.api_passphrase = ""
                self.bot = bot
                self.position = {{"pnl": 0.0, "amount": 0.0, "side": "FLAT"}}
                try:
                    self.instrument = _fetch_instrument_public(self.symbol)
                except Exception as e:
                    print(f"[stub-OKXClient] WARNING: instrument fetch failed: {{e}}; using BTC defaults")
                    self.instrument = {{
                        "instrument_id": f"{{self.symbol}}-USDT-SWAP",
                        "instrument_id_code": 0,
                        "coin": self.symbol,
                        "state": "live",
                        "settleCcy": "USDT",
                        "tick_size": 0.1,
                        "step_size": 0.0001,
                        "contract_value": 100,
                        "quantity_precision": 4,
                        "min_size": 0.0001,
                        "price_precision": 1,
                    }}
                print(f"[stub-OKXClient] init OK symbol={{self.symbol}} "
                      f"tick={{self.instrument['tick_size']}} "
                      f"step={{self.instrument['step_size']}} "
                      f"min={{self.instrument['min_size']}}")

            def get_min_size(self):
                return self.instrument["min_size"]

            def get_tick_size(self):
                return self.instrument["tick_size"]

            def fit_price(self, price):
                tick = self.instrument["tick_size"]
                pp = self.instrument["price_precision"]
                return round(round(price / tick) * tick, pp)

            def fit_size(self, size):
                # MUST match clients/okx.py OKXClient.fit_size: Decimal-exact
                # FLOOR to lot step. Live floors; round-to-nearest here caused
                # systematic 1-lot live-vs-sim size divergence.
                from decimal import Decimal, ROUND_DOWN
                step_d = Decimal(str(self.instrument["step_size"]))
                qp = self.instrument["quantity_precision"]
                floored = float((Decimal(str(float(size))) / step_d).to_integral_value(rounding=ROUND_DOWN) * step_d)
                return round(floored, qp)

            def get_balance(self):
                return 0.0

            def get_position(self):
                return self.position

            def get_orderbook(self):
                return {{"bid_price": 0, "ask_price": 0}}

            def close(self):
                pass

            # Catch-all so any private method that downstream code calls
            # never explodes — it just no-ops loudly to the log.
            def __getattr__(self, name):
                def _noop(*a, **kw):
                    print(f"[stub-OKXClient] WARN: method {{name!r}} called and no-op'd "
                          f"(args={{a}}, kwargs={{kw}})")
                    return None
                return _noop

        _fake_okx_module = types.ModuleType("clients.okx")
        _fake_okx_module.OKXClient = _SafeOKXClient
        sys.modules["clients.okx"] = _fake_okx_module

        # ====================================================================
        # Now safe to import trade_simulator.
        # ====================================================================
        import trade_simulator as ts

        # CORRECTNESS PATCH: skip plot_performance (pre-existing ZeroDivisionError)
        if hasattr(ts, "plot_performance"):
            ts.plot_performance = lambda *a, **k: None
            print("[wrapper] plot_performance no-op'd")

        # CAPTURE PATCH: log every fill into local_sim_deals.csv
        DEALS_CSV = {str(deals_csv.resolve())!r}
        _csv_file = open(DEALS_CSV, "w", newline="")
        _csv_writer = csv.writer(_csv_file)
        _csv_writer.writerow([
            "ts_ms", "side", "price", "size", "order_subtype",
            "position_after", "balance_after", "avg_entry_price", "fees",
        ])

        _orig_execute = ts.MarketMakingSimulator.execute_order
        def _traced_execute(self, order, execution_price, execution_time, candle_index, live_mode=False):
            if order.executed:
                return _orig_execute(self, order, execution_price, execution_time, candle_index, live_mode)
            result = _orig_execute(self, order, execution_price, execution_time, candle_index, live_mode)
            side = "buy" if order.order_side == ts.OrderType.BID else "sell"
            ts_ms = int(execution_time.timestamp() * 1000)
            _csv_writer.writerow([
                ts_ms, side, execution_price, order.size, order.order_subtype,
                self.position.total_size, self.balance, self.position.avg_entry_price,
                self.fees,
            ])
            _csv_file.flush()
            return result
        ts.MarketMakingSimulator.execute_order = _traced_execute

        # ====================================================================
        # GRID TRACE: monkey-patch OrderWebCounter.create_order_web so each
        # rebuild emits a JSONL line into compliance_trace_local.jsonl with
        # the same schema as the live bot's compliance_trace_live.jsonl
        # (minus 'prediction' field — local can be reconstructed from
        # pred_cache by ts_ms in step 3 / 08_compare_traces.py).
        #
        # Capture a ref to the MarketMakingSimulator instance so the grid
        # hook can dump df tails from simulator.prediction_module.compute_data_df.
        # ====================================================================
        import importlib
        import pandas as _pd
        _sim_ref = [None]
        _orig_sim_init = ts.MarketMakingSimulator.__init__
        def _traced_sim_init(self, *a, **kw):
            _orig_sim_init(self, *a, **kw)
            _sim_ref[0] = self
        ts.MarketMakingSimulator.__init__ = _traced_sim_init

        _owc_mod = importlib.import_module("order_web_counter")
        TRACE_LOCAL = {str((run_dir / "outputs" / "compliance_trace_local.jsonl").resolve())!r}
        _trace_file = open(TRACE_LOCAL, "w", buffering=1)
        _trace_disabled = [False]

        _orig_create = _owc_mod.OrderWebCounter.create_order_web
        def _traced_create(self, candle_index, current_price, current_time, last_executed_order,
                           position, balance, prediction, bid_orders, ask_orders, trend_regime,
                           last_price=None):
            result = _orig_create(self, candle_index, current_price, current_time, last_executed_order,
                                  position, balance, prediction, bid_orders, ask_orders, trend_regime,
                                  last_price)
            if _trace_disabled[0]:
                return result
            try:
                new_bids, new_asks = result[0], result[1]
                pos_total = getattr(position, "total_size", float(position) if isinstance(position, (int, float)) else 0.0)
                avg_entry = getattr(position, "avg_entry_price", 0.0)
                ts_ms = int(current_time.timestamp() * 1000) if hasattr(current_time, "timestamp") else int(current_time)
                rec = {{
                    "ts_ms": ts_ms,
                    "candle_index": int(candle_index) if candle_index is not None else None,
                    "source": "local",
                    "position": float(pos_total),
                    "avg_entry_price": float(avg_entry),
                    "balance": float(balance) if balance is not None else None,
                    "trend_regime": bool(trend_regime),
                    "current_price": float(current_price) if current_price is not None else None,
                    "first_bid_price": float(getattr(self, "first_bid_price", 0) or 0),
                    "first_ask_price": float(getattr(self, "first_ask_price", 0) or 0),
                    "prediction_cache_key_ms": ts_ms,
                    "bid_orders": [
                        {{"i": int(getattr(o, "index", -1)) if getattr(o, "index", None) is not None else -1,
                          "price": float(getattr(o, "price", 0) or 0),
                          "size": float(getattr(o, "size", 0) or 0),
                          "subtype": str(getattr(o, "order_subtype", "")),
                          "side": "BID",
                          "client_id": str(getattr(o, "client_id", ""))}}
                        for o in (new_bids or [])[:24]
                    ],
                    "ask_orders": [
                        {{"i": int(getattr(o, "index", -1)) if getattr(o, "index", None) is not None else -1,
                          "price": float(getattr(o, "price", 0) or 0),
                          "size": float(getattr(o, "size", 0) or 0),
                          "subtype": str(getattr(o, "order_subtype", "")),
                          "side": "ASK",
                          "client_id": str(getattr(o, "client_id", ""))}}
                        for o in (new_asks or [])[:24]
                    ],
                    "last_executed_client_id": str(getattr(self, "last_executed_client_id", "")),
                }}
                # Dump df tails from the simulator's prediction_module.
                # Schema matches live's rec['df_tails'] so step 08 can diff.
                try:
                    _sim = _sim_ref[0]
                    _tails = {{}}
                    if _sim is not None and hasattr(_sim, "prediction_module"):
                        _pm = _sim.prediction_module
                        _cdf = getattr(_pm, "compute_data_df", None)
                        if isinstance(_cdf, dict):
                            for _tf in ("short", "medium", "long", "global"):
                                _df = _cdf.get(_tf)
                                if _df is None or len(_df) == 0:
                                    continue
                                _tail = _df.iloc[-5:]
                                _tails[_tf] = [
                                    {{
                                        "ts_ms": int(_pd.Timestamp(_idx).value // 1_000_000),
                                        "o": float(_row.get("open", 0) or 0),
                                        "h": float(_row.get("high", 0) or 0),
                                        "l": float(_row.get("low", 0) or 0),
                                        "c": float(_row.get("close", 0) or 0),
                                        "v": float(_row.get("volume_coin", 0) or 0),
                                        "vah": (float(_row.get("vah", 0) or 0) if "vah" in _df.columns else None),
                                        "poc": (float(_row.get("poc", 0) or 0) if "poc" in _df.columns else None),
                                        "val": (float(_row.get("val", 0) or 0) if "val" in _df.columns else None),
                                    }}
                                    for _idx, _row in _tail.iterrows()
                                ]
                    rec["df_tails"] = _tails
                except Exception as _de:
                    rec["df_tails_error"] = repr(_de)[:200]
                import json as _json
                _trace_file.write(_json.dumps(rec, default=str) + "\\n")
            except Exception as _e:
                if not _trace_disabled[0]:
                    print(f"[trace] WARN: grid trace failed: {{_e!r}}; disabling")
                    _trace_disabled[0] = True
            return result
        _owc_mod.OrderWebCounter.create_order_web = _traced_create
        print(f"[wrapper] grid trace enabled → {{TRACE_LOCAL}}")

        compute_data = ts.build_dataframe_from_csv_source(ts.config["SETTINGS"]["COMPUTE_CANDLES"])
        compute_data = ts.build_timeframe_ohlcv_dataframes_from_short_timeframe(
            short_timeframe_ohlcv=compute_data,
            short_timeframe_minutes=int(ts.config["SETTINGS"]["SHORT_TIMEFRAME"]),
            timeframe_minutes_by_group_name={{
                "short":  int(ts.config["SETTINGS"]["SHORT_TIMEFRAME"]),
                "medium": int(ts.config["SETTINGS"]["MEDIUM_TIMEFRAME"]),
                "long":   int(ts.config["SETTINGS"]["LONG_TIMEFRAME"]),
                "global": int(ts.config["SETTINGS"]["GLOBAL_TIMEFRAME"]),
            }},
        )
        historical_data = ts.build_dataframe_from_csv_source(ts.config["SETTINGS"]["SEC_CANDLES"])

        print("==COMPLIANCE INIT==")
        print("  start_balance={start_balance}")
        print("  start_position={start_position}")
        print("  start_pos_price={start_pos_price}")
        print("  last_executed_order=None (clean-DB workflow)")

        try:
            results = ts.simulate_market_making(
                historical_data=historical_data,
                compute_data=compute_data,
                start_balance={start_balance},
                lite_mode=False,
                start_position={start_position},
                start_pos_price={start_pos_price},
                last_executed_order=None,
                source_name=ts.config["SETTINGS"]["SEC_CANDLES"],
            )
        finally:
            _csv_file.close()
            try:
                _trace_file.close()
            except Exception:
                pass

        print("=== SIMULATION RESULTS ===")
        print(f"final_balance={{results.final_balance}}")
        print(f"total_pnl={{results.total_pnl}}")
        print(f"total_trades={{results.total_trades}}")
        print(f"win_rate={{results.win_rate}}")
        print(f"max_drawdown={{results.max_drawdown}}")
    """)
    wrapper_path = run_dir / "_sim_driver.py"
    wrapper_path.write_text(wrapper_src)
    return wrapper_path


def main() -> int:
    args = parse_args()
    run_dir: Path = args.run_dir
    init_path = run_dir / "compliance_init.ini"
    if not init_path.exists():
        gate(False, f"{init_path} not found")
    cfg = configparser.ConfigParser()
    cfg.read(init_path)

    log_path = run_dir / "outputs" / "simulator.log"
    deals_path = run_dir / "outputs" / "local_sim_deals.csv"
    if (log_path.exists() or deals_path.exists()) and not args.force:
        gate(False, f"existing outputs in {run_dir}/outputs/. Use --force to rerun.")
    log_path.parent.mkdir(parents=True, exist_ok=True)

    runtime_cfg = compose_runtime_config(run_dir, cfg)
    wrapper = write_wrapper(run_dir, runtime_cfg, cfg)
    print(f"runtime config: {runtime_cfg.resolve()}", flush=True)
    print(f"driver:         {wrapper.resolve()}", flush=True)
    print(f"log:            {log_path.resolve()}", flush=True)

    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("MPLBACKEND", "Agg")
    # Allow caller to force a separate pred-cache file via env-var.
    # trade_simulator.get_cache_db_path() reads PREDICTION_CACHE_SUFFIX directly
    # from os.environ — we forward it here so subprocess inherits the value
    # set on the orchestrator/skill command line.
    if "PREDICTION_CACHE_SUFFIX" in os.environ:
        env["PREDICTION_CACHE_SUFFIX"] = os.environ["PREDICTION_CACHE_SUFFIX"]
        print(f"[wrapper] forwarding PREDICTION_CACHE_SUFFIX={env['PREDICTION_CACHE_SUFFIX']!r}", flush=True)

    with log_path.open("wb") as logf:
        proc = subprocess.Popen(
            [sys.executable, str(wrapper)],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert proc.stdout is not None
        for chunk in iter(lambda: proc.stdout.read(4096), b""):
            logf.write(chunk)
            logf.flush()
        proc.wait()

    if proc.returncode != 0:
        tail = subprocess.check_output(["tail", "-n", "60", str(log_path)]).decode()
        print(tail, flush=True)
        gate(False, f"simulator exit={proc.returncode} — see {log_path}")

    if not deals_path.exists():
        gate(False, f"{deals_path} not produced — monkey-patch may have failed silently")

    with deals_path.open() as f:
        n_rows = max(0, sum(1 for _ in f) - 1)
    gate(True, f"simulator OK, {n_rows} deals → {deals_path.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
