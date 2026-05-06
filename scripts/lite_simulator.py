#!/usr/bin/env python3
"""
Lite backtester: skips prediction-cache build, computes minimal PredictionResult
on-the-fly (timestamp + current_price), and avoids any HTTP/WS calls to OKX.

Suitable ONLY for strategies that:
  (a) compute their own indicators from prediction_module.compute_data_df
      (FFTStrategy does this; ClassicStrategy / OrderWebCounter / POC / EMA do not), AND
  (b) have STOP_LOSS_MIN_POS / TAKE_PROFIT_MIN_POS set high (≥ position size cap)
      so simulator's ATR-based check_stoploss / check_take_profit never fire
      (those rely on full PredictionResult fields we don't populate).

Usage:
    python scripts/lite_simulator.py <config.ini>

CLI matches trade_simulator.py so multi-coin runner can swap them via flag.

Architecture: this file does NOT modify trade_simulator.py or clients/okx.py.
Instead, it monkey-patches OKXClient.__init__ at import time to avoid network
calls, then constructs MarketMakingSimulator(lite_mode=True) and runs its
simulate_candle in a custom loop with stub PredictionResult per bar.
"""
from __future__ import annotations

import configparser
import json
import os
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# 1. Argument and path setup BEFORE any imports of trade_simulator
# ---------------------------------------------------------------------------

if len(sys.argv) < 2:
    print("usage: lite_simulator.py <config.ini>", file=sys.stderr)
    sys.exit(2)

CONFIG_PATH = sys.argv[1]
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# trade_simulator reads config from sys.argv[1]; ensure it sees a stable path
sys.argv = [sys.argv[0], CONFIG_PATH]
sys.path.insert(0, str(PROJECT_ROOT))
os.chdir(PROJECT_ROOT)

# ---------------------------------------------------------------------------
# 2. Monkey-patch OKXClient.__init__ to skip all network/HTTP work
# ---------------------------------------------------------------------------

import clients.okx as _okx_module  # noqa: E402

_OriginalOKXClient_init = _okx_module.OKXClient.__init__


def _coin_tick_step(first_price: float) -> tuple[float, float, int, int]:
    """Pick reasonable tick_size / step_size / precisions from current price.
    For backtest we don't need OKX-exact values; FFTStrategy only uses
    fit_price / fit_size for rounding."""
    if first_price <= 0:
        return 0.0001, 0.001, 4, 6
    # tick_size ≈ price / 1_000_000 → at least 6 sig figs of price granularity
    import math
    if first_price >= 1000:
        tick_size = 0.1
    elif first_price >= 10:
        tick_size = 0.001
    elif first_price >= 0.1:
        tick_size = 0.00001
    elif first_price >= 0.001:
        tick_size = 1e-7
    else:
        tick_size = 1e-9
    price_precision = max(0, -int(math.floor(math.log10(tick_size))))
    step_size = 0.001
    quantity_precision = 6
    return tick_size, step_size, price_precision, quantity_precision


def _lite_okx_init(self, config, settings, bot=None, candles=None, lite_mode=False):
    """Drop-in replacement: no HTTP, no WS, just enough state for fit_*/get_*."""
    self.settings = settings
    self.symbol = settings.get('COIN', 'BTC')
    self.bot = bot
    self.queue = None

    # Reasonable instrument defaults — adjusted at runtime once we see first price
    tick_size, step_size, p_prec, q_prec = _coin_tick_step(60000.0)
    self.instrument = {
        'instrument_id': f"{self.symbol}-USDT-SWAP",
        'tick_size': tick_size,
        'price_precision': p_prec,
        'step_size': step_size,
        'quantity_precision': q_prec,
        'min_size': step_size,
    }
    self.balance = {'total': 100000.0}
    self.position = {'pnl': 0, 'amount': 0}
    self.last_trade_px = 0.0
    self.last_candle_ts = {}
    self.last_candle_update = {}
    self.timeframes = {
        'second': 0,
        'short':  int(settings['SHORT_TIMEFRAME']),
        'medium': int(settings['MEDIUM_TIMEFRAME']),
        'long':   int(settings['LONG_TIMEFRAME']),
        'global': int(settings['GLOBAL_TIMEFRAME']),
    }
    # Mark as patched so we can detect / re-patch later
    self._lite_patched = True


_okx_module.OKXClient.__init__ = _lite_okx_init

# ---------------------------------------------------------------------------
# 3. Now safe to import trade_simulator and friends
# ---------------------------------------------------------------------------

import trade_simulator  # noqa: E402
from trade_simulator import (  # noqa: E402
    MarketMakingSimulator, build_dataframe_from_csv_source,
)
from core.enums import Candle, PredictionResult  # noqa: E402
from core.timeframe_candles import (  # noqa: E402
    build_timeframe_ohlcv_dataframes_from_short_timeframe,
)
import matplotlib  # noqa: E402
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.backends.backend_pdf import PdfPages  # noqa: E402


# ---------------------------------------------------------------------------
# 4. Main run logic
# ---------------------------------------------------------------------------

def _refit_instrument_from_price(simulator, first_price: float) -> None:
    """Once we see the first real candle, set tick/step appropriate for that price."""
    tick_size, step_size, p_prec, q_prec = _coin_tick_step(first_price)
    simulator.client.instrument.update({
        'tick_size': tick_size,
        'price_precision': p_prec,
        'step_size': step_size,
        'quantity_precision': q_prec,
        'min_size': step_size,
    })


def run(config_path: str) -> int:
    cfg = configparser.ConfigParser()
    cfg.read(config_path, "utf-8")
    s = cfg['SETTINGS']

    sec_csv = s['SEC_CANDLES']
    compute_csv = s['COMPUTE_CANDLES']
    short_tf = int(s['SHORT_TIMEFRAME'])

    print(f"=== Lite Backtest ===")
    print(f"  config:    {config_path}")
    print(f"  COIN:      {s.get('COIN')}")
    print(f"  STRATEGY:  {s.get('STRATEGY')}")
    print(f"  SEC:       {sec_csv}")
    print(f"  COMPUTE:   {compute_csv}")
    print(f"  TFs:       short={short_tf}m  medium={s['MEDIUM_TIMEFRAME']}m  "
          f"long={s['LONG_TIMEFRAME']}m  global={s['GLOBAL_TIMEFRAME']}m")
    sys.stdout.flush()

    # --- Load data ----------------------------------------------------------
    historical_data = build_dataframe_from_csv_source(sec_csv)
    compute_data_raw = build_dataframe_from_csv_source(compute_csv)
    compute_data = build_timeframe_ohlcv_dataframes_from_short_timeframe(
        short_timeframe_ohlcv=compute_data_raw,
        short_timeframe_minutes=short_tf,
        timeframe_minutes_by_group_name={
            'short':  short_tf,
            'medium': int(s['MEDIUM_TIMEFRAME']),
            'long':   int(s['LONG_TIMEFRAME']),
            'global': int(s['GLOBAL_TIMEFRAME']),
        },
    )
    print(f"  sec rows:                  {len(historical_data):,}")
    for tf in ('short', 'medium', 'long', 'global'):
        print(f"  compute_data['{tf:<6}']:   {len(compute_data[tf]):,}")
    sys.stdout.flush()

    # --- Construct simulator (lite_mode skips PredictionModule, uses StubPM) -
    # lookback_override=120 is plenty (FFTStrategy uses its own lookback via
    # FFT_LENGTH and VMA precompute).
    fee_disc = float(s['FEE_DISCOUNT'])
    simulator = MarketMakingSimulator(
        start_balance=100_000.0,
        exchange_fee_maker=float(s['FEE_MAKER']) * (1 - fee_disc),
        exchange_fee_taker=float(s['FEE_TAKER']) * (1 - fee_disc),
        lite_mode=True,
        lookback_override=120,
        start_position=0.0,
        start_pos_price=0.0,
        last_executed_order=None,
    )

    # Critical: attach compute_data so FFTStrategy can read it
    simulator.prediction_module.compute_data_df = compute_data

    # Refit instrument tick/step for this coin's price scale
    if len(historical_data) > 0:
        _refit_instrument_from_price(simulator, float(historical_data['close'].iloc[0]))

    print(f"  start_balance:   ${simulator.start_balance:,.2f}")
    print(f"  fee_maker:       {simulator.exchange_fee_maker}")
    print(f"  fee_taker:       {simulator.exchange_fee_taker}")
    print(f"  tick_size:       {simulator.client.instrument['tick_size']}")
    print(f"  step_size:       {simulator.client.instrument['step_size']}")

    # --- Run loop -----------------------------------------------------------
    total = len(historical_data)
    if total == 0:
        print("ERROR: empty historical_data", file=sys.stderr)
        return 2
    print(f"\nStarting loop: {total:,} bars...")
    sys.stdout.flush()

    t0 = time.time()
    last_pct = -1
    cached_pred = None
    cached_compute_ts = None
    skipped = 0

    compute_short_index = compute_data['short'].index

    for i in range(total):
        ts = historical_data.index[i]
        row = historical_data.iloc[i]

        # Same Progress: X% format used by run-simulation skill
        pct = (i * 100) // total
        if pct != last_pct:
            elapsed = time.time() - t0
            print(f"Progress: {pct}%")
            sys.stdout.flush()
            print(f"  bal=${simulator.balance:,.2f}  trades_so_far={simulator.limit_orders['i']}  "
                  f"elapsed={elapsed:.0f}s  skipped_warmup={skipped}")
            # Compatibility line: tuner.py / check_sim.sh parsers look for
            # "Dt YYYY-MM-DD HH:MM" and "Bal X.XX" (without $, capital B).
            try:
                ts_str = ts.strftime('%Y-%m-%d %H:%M') if hasattr(ts, 'strftime') else str(ts)[:16]
            except Exception:
                ts_str = "0000-00-00 00:00"
            print(f"Dt {ts_str} Bal {simulator.balance:.2f}")
            sys.stdout.flush()
            last_pct = pct

        candle = Candle([
            ts,
            float(row['open']), float(row['high']),
            float(row['low']),  float(row['close']),
            float(row.get('volume_coin', 0.0)),
            float(row.get('volume_usd', 0.0)),
        ])

        # Map sec timestamp to the most recent compute['short'] bar
        compute_idx = int(compute_short_index.searchsorted(ts, side='right')) - 1
        if compute_idx < 0:
            skipped += 1
            continue
        compute_ts = compute_short_index[compute_idx]

        # Build / reuse minimal PredictionResult.
        # Strategy-side detect "new compute bar" via prediction.timestamp change.
        if cached_pred is None or cached_compute_ts != compute_ts:
            cached_pred = PredictionResult(
                timestamp=compute_ts,
                current_price=float(candle.close),
            )
            cached_compute_ts = compute_ts
        else:
            cached_pred.current_price = float(candle.close)

        # Update last_trade_px so OKXClient.get_current_price() returns sensible value
        simulator.client.last_trade_px = float(candle.close)

        try:
            simulator.simulate_candle(candle, cached_pred, i)
        except Exception as e:
            import traceback
            print(f"\nFATAL at i={i} ts={ts}: {type(e).__name__}: {e}", file=sys.stderr)
            traceback.print_exc()
            return 3

    # Final mark-to-market
    pnl_open = simulator.position.get_pnl(float(historical_data['close'].iloc[-1]))
    simulator.balance += pnl_open

    elapsed_total = time.time() - t0
    print(f"\nLoop completed in {elapsed_total:.0f}s ({total/elapsed_total:.0f} bars/sec)")
    sys.stdout.flush()

    # --- Reports ------------------------------------------------------------
    clean_name = Path(sec_csv).stem
    output_dir = os.path.join('trading_performances', clean_name)
    os.makedirs(output_dir, exist_ok=True)

    timestamp_now = int(time.time())
    report_path = os.path.join(output_dir, f"{clean_name}_lite_report_{timestamp_now}.pdf")
    try:
        with PdfPages(report_path) as pdf:
            for plotter, kwargs in [
                (simulator.plot_performance,           {"historical_data": historical_data}),
                (simulator.plot_monthly_returns,       {"historical_data": historical_data}),
                (simulator.plot_order_type_performance,{"historical_data": historical_data}),
                (simulator.plot_hold_time_statistics,  {}),
            ]:
                try:
                    fig = plotter(save_path=None, return_fig=True, **kwargs)
                    if fig is not None:
                        pdf.savefig(fig)
                        plt.close(fig)
                except Exception as e:
                    print(f"  warn: {plotter.__name__} failed: {e}")
        print(f"Report saved to: {report_path}")
    except Exception as e:
        print(f"  warn: PDF report failed: {e}")

    # Monthly returns json
    try:
        mr = simulator.get_monthly_returns_data(historical_data)
        if mr:
            json.dump(mr, open(os.path.join(output_dir, "monthly_returns.json"), "w"), indent=2)
    except Exception as e:
        print(f"  warn: monthly_returns export failed: {e}")

    # --- Final summary in same format as trade_simulator.py -----------------
    results = simulator.get_results()
    print("\n" + "=" * 50)
    print("=== LITE MARKET MAKING SIMULATION RESULTS ===")
    print(f"Starting Balance: ${results.final_balance - results.total_pnl:,.2f}")
    print(f"Final Balance: ${results.final_balance:,.2f}")
    print(f"Total P&L: ${results.total_pnl:,.2f}")
    print(f"Total Trades: {results.total_trades}")
    print(f"Win Rate: {results.win_rate:.2%}")
    print(f"Average Win: ${results.avg_win:,.2f}")
    print(f"Average Loss: ${results.avg_loss:,.2f}")
    print(f"Max Drawdown: {results.max_drawdown:.2%}")
    print(f"Sharpe Ratio: {results.sharpe_ratio:.3f}")
    print(f"Stop Losses: {results.stop_losses['i']} Volume: ${results.stop_losses['volume']:,.2f} PnL: ${results.stop_losses['pnl']:,.2f}")
    print(f"Take Profits: {results.take_profits['i']} Volume: ${results.take_profits['volume']:,.2f} PnL: ${results.take_profits['pnl']:,.2f}")
    print(f"Limit Orders: {simulator.limit_orders['i']} Volume: ${simulator.limit_orders['volume']:,.2f} PnL: ${simulator.limit_orders['pnl']:,.2f}")
    print(f"Timeout Closes: {results.timeout_closes['i']} Volume: ${results.timeout_closes['volume']:,.2f} PnL: ${results.timeout_closes['pnl']:,.2f}")
    print(f"Fees: ${simulator.fees:,.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(run(CONFIG_PATH))
