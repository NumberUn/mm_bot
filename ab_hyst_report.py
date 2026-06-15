#!/usr/bin/env python3
"""A/B report: TREND_EXIT_FACTOR 1.0 (base/legacy) vs 0.7 (exit hysteresis).

Reuses the tuner's parse_log_metrics + compute_score so Calmar/PF/return/WR/DD
match the champion's metric definitions exactly. Adds per-type PnL breakdown
(incl. trend_trigger_open) and the TREND_REGIME_TRANSITIONS count emitted by
the instrumented trade_simulator.py.

Usage: python ab_hyst_report.py /tmp/sim_hyst10.log /tmp/sim_hyst07.log
"""
import re
import sys
import importlib.util
from pathlib import Path

TUNER = Path(".claude/skills/auto-tune-config/scripts/tuner.py")
spec = importlib.util.spec_from_file_location("tuner", TUNER)
tuner = importlib.util.module_from_spec(spec)
sys.modules["tuner"] = tuner  # required so @dataclass introspection resolves
spec.loader.exec_module(tuner)


def last(text, pat, group=1):
    m = list(re.finditer(pat, text))
    return m[-1].group(group) if m else None


def last_group(text, pat):
    m = list(re.finditer(pat, text))
    return m[-1].groups() if m else None


# All per-type PnL buckets printed in the progress loop (final = last occurrence)
TYPE_PATS = {
    "stop_losses":         r"Stop Losses: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)",
    "take_profits":        r"Take Profits: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)",
    "timeout_closes":      r"Timeout Closes: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)",
    "trend_limit":         r"Trend Limit Orders: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)",
    "trend_trigger_close": r"Trend Trigger Close: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)",
    "trend_trigger_open":  r"Trend Trigger Open: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)",
    "limit_orders":        r"Limit Orders: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)",
}


def fnum(s):
    try:
        return float(s.replace(",", ""))
    except Exception:
        return None


def extract(log_path):
    text = Path(log_path).read_text(errors="replace")
    m = tuner.parse_log_metrics(Path(log_path))
    m["calmar"] = tuner.compute_score(m)
    sb = m.get("starting_balance") or 0.0
    fb = m.get("final_balance") or 0.0
    m["return_pct"] = (fb / sb - 1.0) * 100.0 if sb else None
    m["fees"] = fnum(last(text, r"Fees: \$([\d,.\-]+)") or "0")
    m["transitions"] = last(text, r"TREND_REGIME_TRANSITIONS=(\d+)")
    types = {}
    for k, pat in TYPE_PATS.items():
        g = last_group(text, pat)
        if g:
            types[k] = {"n": int(g[0]), "vol": fnum(g[1]), "pnl": fnum(g[2])}
        else:
            types[k] = None
    m["types"] = types
    return m


def fmt(v, spec=""):
    return ("{:" + spec + "}").format(v) if v is not None else "n/a"


def main():
    base = extract(sys.argv[1])  # 1.0
    hyst = extract(sys.argv[2])  # 0.7

    def row(label, kb, kh, spec=""):
        a = base.get(kb)
        b = hyst.get(kh)
        print(f"  {label:<28} {fmt(a, spec):>16} {fmt(b, spec):>16}")

    print("=" * 64)
    print("  A/B: TREND_EXIT_FACTOR 1.0 (base/legacy)  vs  0.7 (hysteresis)")
    print("=" * 64)
    print(f"  {'metric':<28} {'1.0 (base)':>16} {'0.7 (hyst)':>16}")
    print("  " + "-" * 60)
    row("Calmar", "calmar", "calmar", ".3f")
    row("return %", "return_pct", "return_pct", ".2f")
    row("max drawdown %", "max_drawdown_pct", "max_drawdown_pct", ".3f")
    row("n_trades", "total_trades", "total_trades", "d")
    row("profit factor", "profit_factor", "profit_factor", ".4f")
    row("win rate %", "win_rate_pct", "win_rate_pct", ".2f")
    row("fees $", "fees", "fees", ",.2f")
    row("final balance $", "final_balance", "final_balance", ",.2f")
    print("  " + "-" * 60)
    tb = base["transitions"]
    th = hyst["transitions"]
    print(f"  {'trend_regime transitions':<28} {fmt(int(tb) if tb else None,'d'):>16} {fmt(int(th) if th else None,'d'):>16}")
    if tb and th and int(tb) > 0:
        red = (1 - int(th) / int(tb)) * 100.0
        print(f"  {'  -> reduction 0.7 vs 1.0':<28} {'':>16} {red:>15.1f}%")
    print("=" * 64)
    print("  PnL by type  (count | PnL $)  [1.0 base -> 0.7 hyst]")
    print("  " + "-" * 60)
    for k in TYPE_PATS:
        a = base["types"].get(k)
        b = hyst["types"].get(k)
        a_s = f"{a['n']:>6} | {a['pnl']:>14,.2f}" if a else "n/a"
        b_s = f"{b['n']:>6} | {b['pnl']:>14,.2f}" if b else "n/a"
        print(f"  {k:<20} {a_s:>24}   {b_s:>24}")
    print("=" * 64)
    for tag, m in (("1.0", base), ("0.7", hyst)):
        if m.get("errors"):
            print(f"  [{tag}] errors in log: {m['errors']}")


if __name__ == "__main__":
    main()
