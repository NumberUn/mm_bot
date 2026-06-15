"""Compliance grid trace — short-form logger.

Writes a single JSONL record per OWC.create_order_web rebuild from
three sources (live / shadow / local). Used for 3-way grid diff.

Activation: env-var COMPLIANCE_GRID_TRACE_DIR=/path/to/dir. If unset,
helper is a no-op. Writes to <dir>/grid_trace_<source>.jsonl, one
file per source.
"""
from __future__ import annotations
import json
import os
from typing import Iterable

def write_short_grid(source: str,
                     ts_ms: int,
                     current_price: float | None,
                     position: float,
                     owc,
                     bid_orders: Iterable,
                     ask_orders: Iterable,
                     trend_regime: bool,
                     trace_dir: str) -> None:
    # No-op when no destination is configured (TRACE_DIR / COMPLIANCE_GRID_TRACE_DIR
    # unset). Wrapped so a trace-write failure can NEVER crash the trading loop.
    if not trace_dir:
        return
    try:
        os.makedirs(trace_dir, exist_ok=True)
        path = os.path.join(trace_dir, f"grid_trace_{source}.jsonl")
        def _key(o):
            idx = getattr(o, "index", None)
            return idx if isinstance(idx, int) else 9999
        bids_sorted = sorted(list(bid_orders or []), key=_key)
        asks_sorted = sorted(list(ask_orders or []), key=_key)
        def _slim(o):
            return {
                "i": int(getattr(o, "index", -1)) if getattr(o, "index", None) is not None else -1,
                "price": float(getattr(o, "price", 0) or 0),
                "size":  float(getattr(o, "size", 0) or 0),
                "subtype": str(getattr(o, "order_subtype", "")),
            }
        rec = {
            "ts_ms": int(ts_ms),
            "source": source,
            "current_price": float(current_price) if current_price is not None else None,
            "position": float(position) if position is not None else None,
            "trend_regime": bool(trend_regime),
            "first_bid_price": float(getattr(owc, "first_bid_price", 0) or 0),
            "first_ask_price": float(getattr(owc, "first_ask_price", 0) or 0),
            "_trend_follow_active": bool(getattr(owc, "_trend_follow_active", False)),
            "similar_counts": int(getattr(owc, "similar_counts", 0) or 0),
            "last_executed_client_id": str(getattr(owc, "last_executed_client_id", "") or ""),
            "bids": [_slim(o) for o in bids_sorted[:3]],
            "asks": [_slim(o) for o in asks_sorted[:3]],
        }
        with open(path, "a", buffering=1) as f:
            f.write(json.dumps(rec, default=str) + "\n")
    except Exception as e:
        print(f"[grid_trace] WARN: {source} trace write failed: {e!r}")
