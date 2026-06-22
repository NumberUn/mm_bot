"""Tests for the two trend-grid fixes (intent: BREAKOUT / fire-on-rise).

BUG A (order_web_counter.create_trend_prevention_web): when price has broken past
the chosen S/R level (res<=current uptrend / sup>=current downtrend), the entry
ladder must still sit on the correct side of current:
    uptrend  -> every BID trigger_open rung trigger_price > current
    downtrend-> every ASK trigger_open rung trigger_price < current
The normal case (res>current / sup<current) must be unchanged (anchor on the S/R
level): highest BID rung == res / lowest ASK rung == sup.

BUG B (trade_simulator.should_order_execute, legacy trigger branch): fire direction
comes from sign(trigger_price - trigger_ref_last_px), not order_side alone:
    trigger > ref  -> fire-on-rise (current >= trigger)
    trigger < ref  -> fire-on-fall (current <= trigger)
    trigger == ref -> immediate (market trigger_close)
The trigger_above (FFT SL/TP) path must be untouched.
"""
import types

import pandas as pd
import pytest

from core.enums import Order, OrderType, PredictionResult
from order_web_counter import OrderWebCounter
from trade_simulator import MarketMakingSimulator


# ----------------------------- BUG A helpers ---------------------------------
OPEN_DEPTH = 10
SR_MIN_STEP = 6
BASE_FEE = 0.0002
CURRENT = 64440.0


def _make_owc():
    owc = object.__new__(OrderWebCounter)
    owc.open_web_depth = OPEN_DEPTH
    owc.trend_limit_web_depth = 16
    owc.threshold_distance = "SHORT"
    owc.volatile_gradient_factor = 2.0
    owc.support_resistance_start = 1.01
    owc.support_resistance_end = 1.2
    owc.support_resistance_min_step = SR_MIN_STEP
    owc.support_resistance_max_step = 2
    owc.base_fee = BASE_FEE
    owc.min_size = 0.0001
    owc.min_size_treshold = 0.0002
    owc.close_start_treshold = 0.93
    owc.trend_regime_gain = 1.0
    owc.max_pos_treshold = 0.7
    owc.profit_order_web_multiplier = 0.5
    owc.trade_params = {"max_position": 0.006}
    owc.client = types.SimpleNamespace(fit_size=lambda x: x)
    return owc


def _pred(res=None, sup=None):
    p = object.__new__(PredictionResult)
    # only the chosen-TF (SHORT) levels + atr_global are read
    p.resistance_short = res if res is not None else CURRENT + 1e9
    p.resistance_medium = p.resistance_short
    p.resistance_long = p.resistance_short
    p.support_short = sup if sup is not None else CURRENT - 1e9
    p.support_medium = p.support_short
    p.support_long = p.support_short
    p.atr_global = 300.0
    return p


def _open_bids(owc, prediction, trend_strength):
    bids, asks, regime = owc.create_trend_prevention_web(
        current_price=CURRENT, current_time=pd.Timestamp.now(),
        prediction=prediction, trend_strength=trend_strength, position=0.0)
    return bids, asks


def _trigger_opens(orders, side):
    return [o for o in orders if o.order_subtype == "trigger_open" and o.order_side == side]


MIN_TR = SR_MIN_STEP * CURRENT * BASE_FEE  # == spread_open used by the ladder


def test_bugA_uptrend_breakout_res_below_current_invariant():
    owc = _make_owc()
    bids, _ = _open_bids(owc, _pred(res=CURRENT - 100.0), trend_strength=1.0)  # res<=current
    rungs = _trigger_opens(bids, OrderType.BID)
    assert rungs, "expected BID entry rungs"
    assert all(o.trigger_price > CURRENT for o in rungs)  # fire-on-rise invariant
    # clamp lands lowest rung at current+min_tr, highest at current+depth*min_tr
    assert min(o.trigger_price for o in rungs) == pytest.approx(CURRENT + MIN_TR, rel=1e-6)
    assert max(o.trigger_price for o in rungs) == pytest.approx(CURRENT + OPEN_DEPTH * MIN_TR, rel=1e-6)


def test_bugA_uptrend_normal_res_above_current_not_regressed():
    owc = _make_owc()
    res = CURRENT + 2000.0  # well above -> anchor unchanged
    bids, _ = _open_bids(owc, _pred(res=res), trend_strength=1.0)
    rungs = _trigger_opens(bids, OrderType.BID)
    assert rungs
    assert all(o.trigger_price > CURRENT for o in rungs)
    # original behaviour: highest rung anchored on res (start_price - 1*min_tr == res)
    assert max(o.trigger_price for o in rungs) == pytest.approx(res, rel=1e-6)


def test_bugA_downtrend_breakout_sup_above_current_invariant():
    owc = _make_owc()
    _, asks = _open_bids(owc, _pred(sup=CURRENT + 100.0), trend_strength=-1.0)  # sup>=current
    rungs = _trigger_opens(asks, OrderType.ASK)
    assert rungs, "expected ASK entry rungs"
    assert all(o.trigger_price < CURRENT for o in rungs)  # fire-on-fall invariant
    assert max(o.trigger_price for o in rungs) == pytest.approx(CURRENT - MIN_TR, rel=1e-6)
    assert min(o.trigger_price for o in rungs) == pytest.approx(CURRENT - OPEN_DEPTH * MIN_TR, rel=1e-6)


def test_bugA_downtrend_normal_sup_below_current_not_regressed():
    owc = _make_owc()
    sup = CURRENT - 2000.0
    _, asks = _open_bids(owc, _pred(sup=sup), trend_strength=-1.0)
    rungs = _trigger_opens(asks, OrderType.ASK)
    assert rungs
    assert all(o.trigger_price < CURRENT for o in rungs)
    assert min(o.trigger_price for o in rungs) == pytest.approx(sup, rel=1e-6)


# ----------------------------- BUG B helpers ---------------------------------
SLIP = 0.0002


def _make_sim():
    sim = object.__new__(MarketMakingSimulator)
    sim.slippage = SLIP
    sim.position = types.SimpleNamespace(close_price=1.0, top_pnl=1.0)
    return sim


def _algo(side, trigger, ref, subtype="trigger_open"):
    return Order(order_side=side, price=trigger, trigger_price=trigger,
                 trigger_ref_last_px=ref, size=0.001, order_subtype=subtype,
                 is_algo_order=True)


def test_bugB_fire_on_rise():
    sim = _make_sim()
    o = _algo(OrderType.BID, trigger=100.0, ref=90.0)  # trigger>ref -> fire-on-rise
    assert sim.should_order_execute(o, current_price=95.0)[0] is False   # below trigger: wait
    fired, px = sim.should_order_execute(o, current_price=100.0)         # rises to trigger
    assert fired is True
    assert px == pytest.approx(100.0 * (1 + SLIP))                        # BID slippage +, base=trigger


def test_bugB_fire_on_fall_no_phantom():
    sim = _make_sim()
    o = _algo(OrderType.BID, trigger=90.0, ref=100.0)  # buy below current -> fire-on-fall
    # OLD bug: current>=trigger (95>=90) fired instantly. FIXED: must wait for the drop.
    assert sim.should_order_execute(o, current_price=95.0)[0] is False
    fired, px = sim.should_order_execute(o, current_price=90.0)          # drops to trigger
    assert fired is True
    assert px == pytest.approx(90.0 * (1 + SLIP))


def test_bugB_immediate_when_trigger_equals_ref():
    sim = _make_sim()
    o = _algo(OrderType.BID, trigger=100.0, ref=100.0, subtype="trigger_close")
    for cur in (95.0, 100.0, 105.0):
        assert sim.should_order_execute(o, current_price=cur)[0] is True


def test_bugB_ask_fire_on_fall_slippage_sign():
    sim = _make_sim()
    o = _algo(OrderType.ASK, trigger=90.0, ref=100.0)  # sell below current -> fire-on-fall
    assert sim.should_order_execute(o, current_price=95.0)[0] is False
    fired, px = sim.should_order_execute(o, current_price=90.0)
    assert fired is True
    assert px == pytest.approx(90.0 * (1 - SLIP))                        # ASK slippage -


def test_bugB_open_step_uses_current_base_px():
    sim = _make_sim()
    o = _algo(OrderType.BID, trigger=100.0, ref=90.0)
    fired, px = sim.should_order_execute(o, current_price=101.0, is_open_step=True)
    assert fired is True
    assert px == pytest.approx(101.0 * (1 + SLIP))                        # base_px = current on open step


def test_bugB_trigger_above_path_untouched():
    sim = _make_sim()
    # trigger_above set -> direction-aware FFT path; ref is deliberately set so the
    # legacy path (if wrongly taken) would give a different fill (100.02 via slippage).
    o = Order(order_side=OrderType.BID, price=99.0, trigger_price=100.0,
              trigger_ref_last_px=200.0, size=0.001, order_subtype="take_profit",
              is_algo_order=True, trigger_above=True)
    fired, px = sim.should_order_execute(o, current_price=100.0)
    assert fired is True
    assert px == pytest.approx(100.0)   # max(order.price=99, current=100) -> conservative clamp, NOT slippage
