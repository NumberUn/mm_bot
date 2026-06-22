"""Regression tests for the min-size 'dust cleanup' in
MarketMakingSimulator.execute_order.

BUG (trade_simulator.py:1330, prod/HEAD):
    if abs(self.position.total_size) <= self.min_size:
        self.position.total_size = 0   # ... avg/cost zeroed too

This zeroes a LEGITIMATELY opened position whose size equals the instrument
minimum. The first trend-entry ladder rung is base_size, which on a small
balance equals min_size (BTC: minSz/contract_value = 0.01/100 = 0.0001). So the
first rung is silently discarded — WITHOUT _close_position (no "Closed position"
log, no realized PnL). Observed live 2026-06-22 11:32:01 (classic_BTC shadow
sim): rung #1 (+0.0001 @ 64448) dropped; rung #2 (+0.0002 @ 63834) then started
from 0 (avg == pure #2 price, not the 64039 blend); #3..#9 accumulated from 0.0002.

The cleanup runs in execute_order, which is shared by the live shadow sim
(simulate_single_candle) AND the backtest (simulate_candle), so the same accounting
applies to both.

Proposed fix: strict comparison `< self.min_size` — a position of exactly the
minimum tradeable size is NOT dust; only a sub-minimum residual is.

The two xfail(strict) tests flip to XPASS once the fix lands (signal to drop the
xfail). The dust-floor test must keep passing (the cleanup's legitimate purpose).
"""
import pandas as pd
import pytest

from core.enums import Order, OrderType
from trade_simulator import AccumulatingPosition, MarketMakingSimulator

MIN_SIZE = 0.0001  # BTC-USDT-SWAP: minSz 0.01 / contract_value 100


def _make_sim(min_size=MIN_SIZE):
    """Minimal MarketMakingSimulator for execute_order (backtest path)."""
    sim = object.__new__(MarketMakingSimulator)
    sim.file_name = "trade_simulator"  # used by sim.print()
    sim.min_size = min_size
    sim.position = AccumulatingPosition()
    sim.balance = 100_000.0
    sim.volume = 0.0
    sim.fees = 0.0
    sim.exchange_fee_maker = 0.0002
    sim.exchange_fee_taker = 0.0005
    sim.fill_volume_by_subtype = {}
    sim.limit_fills_by_level = {}
    sim.trend_trigger_open = {"i": 0, "volume": 0, "pnl": 0}
    sim.equity_curve = []
    sim.equity_curve_indices = []
    sim.peak_balance = 100_000.0
    sim.current_drawdown = 0.0
    sim._position_accumulated_pnl = 0.0
    sim._trigger_limit_reduce_only = False
    sim.bid_orders = []
    sim.ask_orders = []
    sim.trend_regime = True
    sim.prediction = None

    class _OWC:  # order-web rebuild is called in both modes; no-op it
        def create_order_web(self, **kw):
            return [], [], True

    sim.order_web_counter = _OWC()
    # position-stat trackers + regime note are irrelevant to accounting here
    sim._note_regime = lambda *a, **k: None
    sim._track_position_opened = lambda *a, **k: None
    sim._track_position_changed = lambda *a, **k: None
    sim._track_position_closed = lambda *a, **k: None
    return sim


def _open(sim, size, price):
    o = Order(order_side=OrderType.BID, size=size, order_subtype="trigger_open",
              is_algo_order=True, index=0)
    sim.bid_orders.append(o)  # backtest path removes the filled order from the web
    sim.execute_order(o, price, pd.Timestamp.now(), candle_index=0, live_mode=False)


@pytest.mark.xfail(reason="trade_simulator.py:1330 '<= min_size' zeroes a legit "
                          "min-size open; fix = '< min_size'. Drop xfail after fix.",
                   strict=True)
def test_min_size_open_survives():
    sim = _make_sim()
    _open(sim, MIN_SIZE, 64448.8872)  # first ladder rung == base_size == min_size
    assert sim.position.total_size == pytest.approx(MIN_SIZE)


@pytest.mark.xfail(reason="min-size rung#1 is dropped by the dust-cleanup, so rung#2 "
                          "does not blend. Fix = '< min_size'. Drop xfail after fix.",
                   strict=True)
def test_two_rungs_accumulate_with_blended_avg():
    sim = _make_sim()
    _open(sim, 0.0001, 64448.8872)    # #1 (live)
    _open(sim, 0.0002, 63834.200767)  # #2 (live)
    # Correct accounting: 0.0003 total, volume-weighted avg ~= 64039.10
    assert sim.position.total_size == pytest.approx(0.0003)
    assert sim.position.avg_entry_price == pytest.approx(64039.10, abs=0.5)


def test_true_subminimum_dust_is_floored():
    """The cleanup's legitimate purpose: a genuine sub-minimum residual is
    flattened to 0. Must pass under both '<=' (current) and '<' (fix)."""
    sim = _make_sim()
    _open(sim, MIN_SIZE / 2, 64000.0)  # 0.00005 < min tradeable -> dust
    assert sim.position.total_size == 0.0
    assert sim.position.avg_entry_price == 0.0
