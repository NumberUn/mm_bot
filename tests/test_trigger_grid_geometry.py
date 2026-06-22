"""Invariant test for the trend trigger-open entry ladder (BUG A, 2026-06-22).

Fire-on-rise (breakout) intent: in an uptrend the BUY entry rungs must ALL sit
ABOVE current price (on the post-breakout up-path); in a downtrend the SELL
entry rungs must ALL sit BELOW current price. The bug: create_open_order built
the buy ladder DESCENDING from its anchor, driving rungs down through current
(seen live: price 64520, buy triggers 64020..64639 — 6 of 8 below current).

These tests exercise create_open_order in isolation (object.__new__ + stubs) and
assert the side invariant. They FAIL on the descending-ladder code and PASS once
the direction is reversed.

Run (project venv):  pytest tests/test_trigger_grid_geometry.py -q
"""
import types

from core.enums import OrderType
from order_web_counter import OrderWebCounter


def _owc(depth: int) -> OrderWebCounter:
    o = object.__new__(OrderWebCounter)
    o.min_size = 0.0001
    o.open_web_depth = depth
    o.client = types.SimpleNamespace(fit_size=lambda s: s)
    _c = {"n": 0}
    def _cid():
        _c["n"] += 1
        return _c["n"]
    o.get_client_id = _cid
    return o


def _build(o, side, anchor, spread, current):
    rungs, total = [], 999.0
    for i in range(o.open_web_depth):
        order, total = o.create_open_order(side, 0.001, i, total, anchor, spread, None, current)
        if order:
            rungs.append(order.trigger_price)
    return rungs


def test_buy_breakout_ladder_all_above_current():
    # Uptrend, resistance just above current — the live screenshot case.
    o = _owc(8)
    current, min_tresh, res = 64520.0, 77.0, 64639.0
    anchor = max(res, current) + min_tresh            # create_trend_prevention_web:654
    rungs = _build(o, OrderType.BID, anchor, min_tresh, current)
    assert rungs
    below = [p for p in rungs if p <= current]
    assert not below, f"buy rungs at/below current {current}: {below}"


def test_buy_ladder_above_even_when_price_past_resistance():
    # res <= current (breakout already happened): ladder must STILL be above current.
    o = _owc(8)
    current, min_tresh, res = 64520.0, 77.0, 64400.0
    anchor = max(res, current) + min_tresh
    rungs = _build(o, OrderType.BID, anchor, min_tresh, current)
    assert rungs
    below = [p for p in rungs if p <= current]
    assert not below, f"buy rungs at/below current {current}: {below}"


def test_sell_breakdown_ladder_all_below_current():
    # Downtrend, support just below current.
    o = _owc(8)
    current, min_tresh, sup = 64520.0, 77.0, 64400.0
    anchor = min(sup, current) - min_tresh            # create_trend_prevention_web:714
    rungs = _build(o, OrderType.ASK, anchor, min_tresh, current)
    assert rungs
    above = [p for p in rungs if p >= current]
    assert not above, f"sell rungs at/above current {current}: {above}"


def test_sell_ladder_below_even_when_price_past_support():
    # sup >= current (breakdown already happened): ladder must STILL be below current.
    o = _owc(8)
    current, min_tresh, sup = 64520.0, 77.0, 64650.0
    anchor = min(sup, current) - min_tresh
    rungs = _build(o, OrderType.ASK, anchor, min_tresh, current)
    assert rungs
    above = [p for p in rungs if p >= current]
    assert not above, f"sell rungs at/above current {current}: {above}"
