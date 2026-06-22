"""Unit tests for the ASYNC_ALGO_PLACEMENT path (concurrent trigger-algo grid
arming, added 2026-06-22).

Exercises the bot-side logic with object.__new__ + stubs (no exchange
connection, no config):
  - _apply_algo_place_resp  : shared place-response handler (sync + async paths)
  - _place_algo_grid_async  : gather + in-flight guard + sequential resp apply
  - place_trigger_algo_order_async : body-build + network-error path

Run (in the project venv):  pytest tests/test_async_algo_placement.py -q
"""
import asyncio
import json
import threading
import types

from core.enums import OrderType
import main
import clients.okx as okx


# --------------------------------------------------------------------------- #
# Lightweight fixtures — build the objects WITHOUT their heavy __init__.
# --------------------------------------------------------------------------- #
def _make_bot(async_flag=1):
    bot = object.__new__(main.MMBot)
    bot.bid_orders = []
    bot.ask_orders = []
    bot.sent_orders_exp_px = {}
    bot._algo_inflight = set()
    bot._algo_inflight_lock = threading.Lock()
    bot._stale_algo_cancel_ids = []
    bot.async_algo_placement = async_flag
    bot.print = lambda *a, **k: None
    _ctr = {"n": 9_000_000_000_000}

    def _gen():
        _ctr["n"] += 1
        return _ctr["n"]

    bot.order_web_counter = types.SimpleNamespace(get_client_id=_gen)
    return bot


def _order(client_id, subtype="trigger_open", placed=False, attempts=0):
    return types.SimpleNamespace(
        client_id=client_id, order_side=OrderType.ASK, size=0.1,
        trigger_price=50000.0, order_subtype=subtype, is_algo_order=True,
        placed=placed, place_attempts=attempts, to_change=False, order_id="")


def _ok(algo_id="A1"):
    return {"code": "0", "data": [{"sCode": "0", "algoId": algo_id}]}


def _fail(scode="51000"):
    return {"code": "1", "data": [{"sCode": scode, "sMsg": "rejected"}]}


class _FakeClient:
    """Returns canned per-client_id responses; raises if the value is an Exception."""
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def place_trigger_algo_order_async(self, side, size, trigger_px, client_id, type="trigger"):
        self.calls.append(int(client_id))
        r = self.responses.get(int(client_id))
        if isinstance(r, Exception):
            raise r
        await asyncio.sleep(0)  # yield, so the gather actually interleaves
        return r


# --------------------------------------------------------------------------- #
# _apply_algo_place_resp
# --------------------------------------------------------------------------- #
def test_apply_success_marks_placed_and_labels_fill():
    bot = _make_bot()
    o = _order(111)
    bot._apply_algo_place_resp(o, _ok("ALGO9"))
    assert o.placed is True
    assert o.order_id == "ALGO9"
    assert bot.sent_orders_exp_px[111]["reason"] == "trigger_open"
    assert bot.sent_orders_exp_px[111]["price"] == o.trigger_price


def test_apply_fail_regenerates_id_and_defers_cancel():
    bot = _make_bot()
    o = _order(222, attempts=0)
    bot._apply_algo_place_resp(o, _fail("51016"))
    assert o.placed is False
    assert o.place_attempts == 1
    assert 222 in [int(x) for x in bot._stale_algo_cancel_ids]   # old id queued for cancel
    assert int(o.client_id) != 222                                # fresh id for retry


def test_apply_fail_giveup_after_3_removes_from_web():
    bot = _make_bot()
    o = _order(333, attempts=2)
    bot.ask_orders = [o]
    bot._apply_algo_place_resp(o, _fail())
    assert o.place_attempts == 3
    assert o not in bot.ask_orders


def test_apply_none_response_is_treated_as_failure():
    bot = _make_bot()
    o = _order(444)
    bot._apply_algo_place_resp(o, None)
    assert o.placed is False
    assert o.place_attempts == 1


def test_apply_sCode_nonzero_is_failure_even_if_code_zero():
    bot = _make_bot()
    o = _order(555)
    bot._apply_algo_place_resp(o, {"code": "0", "data": [{"sCode": "51000"}]})
    assert o.placed is False
    assert o.place_attempts == 1


# --------------------------------------------------------------------------- #
# _place_algo_grid_async
# --------------------------------------------------------------------------- #
def test_grid_all_success_and_inflight_freed():
    bot = _make_bot()
    os_ = [_order(1), _order(2), _order(3)]
    bot.ask_orders = list(os_)
    bot.client = _FakeClient({1: _ok("A1"), 2: _ok("A2"), 3: _ok("A3")})
    asyncio.run(bot._place_algo_grid_async(os_))
    assert all(o.placed for o in os_)
    assert {o.order_id for o in os_} == {"A1", "A2", "A3"}
    assert bot._algo_inflight == set()           # every claimed id freed
    assert sorted(bot.client.calls) == [1, 2, 3]  # all placed concurrently


def test_grid_skips_id_already_inflight():
    bot = _make_bot()
    o = _order(5)
    bot._algo_inflight.add(5)                     # claimed by a parallel cycle
    bot.client = _FakeClient({5: _ok()})
    asyncio.run(bot._place_algo_grid_async([o]))
    assert o.placed is False
    assert bot.client.calls == []                # never placed
    assert bot._algo_inflight == {5}             # left intact (we didn't claim it)


def test_grid_skips_already_placed_orders():
    bot = _make_bot()
    o = _order(7, placed=True)
    bot.client = _FakeClient({7: _ok()})
    asyncio.run(bot._place_algo_grid_async([o]))
    assert bot.client.calls == []                # placed orders are not re-placed


def test_grid_mixed_success_fail_exception_all_freed():
    bot = _make_bot()
    o1, o2, o3 = _order(11), _order(12), _order(13)
    bot.ask_orders = [o1, o2, o3]
    bot.client = _FakeClient({11: _ok("A11"), 12: _fail("51000"), 13: RuntimeError("net")})
    asyncio.run(bot._place_algo_grid_async([o1, o2, o3]))
    assert o1.placed is True and o1.order_id == "A11"
    assert o2.placed is False and o2.place_attempts == 1   # rejected
    assert o3.placed is False and o3.place_attempts == 1   # raised -> treated as fail
    assert bot._algo_inflight == set()                     # freed even with an exception


def test_grid_empty_input_is_noop():
    bot = _make_bot()
    bot.client = _FakeClient({})
    asyncio.run(bot._place_algo_grid_async([]))
    assert bot.client.calls == []
    assert bot._algo_inflight == set()


# --------------------------------------------------------------------------- #
# place_trigger_algo_order_async (body-build + error path)
# --------------------------------------------------------------------------- #
def _bare_okx():
    c = object.__new__(okx.OKXClient)
    c.instrument = {"instrument_id": "BTC-USDT-SWAP", "contract_value": 0.01}
    c.BASE_URL = "https://x"
    c.headers = {}
    c.print = lambda *a, **k: None
    c.get_private_headers = lambda *a, **k: {}
    c.get_contract_value = lambda: 0.01
    c.convert_order_price_to_string = lambda p: str(p)
    return c


def test_async_place_builds_trigger_body(monkeypatch):
    captured = {}

    class _Resp:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def json(self): return {"code": "0", "data": [{"sCode": "0", "algoId": "A"}]}

    class _Sess:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def post(self, url, headers=None, data=None):
            captured["data"] = data
            return _Resp()

    monkeypatch.setattr(okx.aiohttp, "ClientSession", lambda *a, **k: _Sess())
    c = _bare_okx()
    resp = asyncio.run(c.place_trigger_algo_order_async(OrderType.ASK, 0.1, 50000.0, 999, type="trigger"))
    assert resp["code"] == "0"
    body = json.loads(captured["data"])
    assert body["ordType"] == "trigger"
    assert body["algoClOrdId"] == 999
    assert body["side"] == "sell"
    assert body["orderPx"] == -1


def test_async_place_builds_conditional_body(monkeypatch):
    captured = {}

    class _Resp:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def json(self): return {"code": "0", "data": [{"sCode": "0"}]}

    class _Sess:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def post(self, url, headers=None, data=None):
            captured["data"] = data
            return _Resp()

    monkeypatch.setattr(okx.aiohttp, "ClientSession", lambda *a, **k: _Sess())
    c = _bare_okx()
    asyncio.run(c.place_trigger_algo_order_async(OrderType.BID, 0.1, 49000.0, 7, type="stop_loss"))
    body = json.loads(captured["data"])
    assert body["ordType"] == "conditional"
    assert body["reduceOnly"] == "true"
    assert body["side"] == "buy"


def test_async_place_network_error_returns_err_dict(monkeypatch):
    class _Sess:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def post(self, *a, **k): raise RuntimeError("boom")

    monkeypatch.setattr(okx.aiohttp, "ClientSession", lambda *a, **k: _Sess())
    c = _bare_okx()
    resp = asyncio.run(c.place_trigger_algo_order_async(OrderType.ASK, 0.1, 50000.0, 1, type="trigger"))
    assert resp["code"] == "-1"   # never raises into the gather; degrades to a fail-resp
