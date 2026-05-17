#!/usr/bin/env python3
"""Parse a trade_simulator log and print a structured final report.

Usage:
    python final_report.py            # uses .sim_state/log_path
    python final_report.py path/to/log
"""
from __future__ import annotations

import re
import sys
from pathlib import Path


def _last(pattern: str, text: str, flags: int = 0):
    """Return the last regex match or None."""
    matches = list(re.finditer(pattern, text, flags))
    return matches[-1] if matches else None


def parse_log(log_path: Path) -> dict:
    text = log_path.read_text(errors='replace')

    # ---- Final-block summary (printed once at the end of run_simulation) ----
    sl  = _last(r"Stop Losses: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)", text)
    tp  = _last(r"Take Profits: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)", text)
    to  = _last(r"Timeout Closes: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)", text)
    lim = _last(r"Limit Orders: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)", text)
    tl  = _last(r"Trend Limit Orders: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)", text)
    tc  = _last(r"Trend Trigger Close: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)", text)
    tto = _last(r"Trend Trigger Open: (\d+) Volume: \$([\d,.\-]+) PnL: \$([\d,.\-]+)", text)
    fees = _last(r"Fees: \$([\d,.\-]+)", text)

    # ---- Top-of-final-summary block (only present if simulation finished) ----
    sb = _last(r"Starting Balance: \$([\d,.\-]+)", text)
    fb = _last(r"Final Balance: \$([\d,.\-]+)", text)
    win_rate = _last(r"Win Rate: ([\d.]+)%", text)
    avg_win  = _last(r"Average Win: \$([\d,.\-]+)", text)
    avg_loss = _last(r"Average Loss: \$([\d,.\-]+)", text)
    max_dd   = _last(r"Max Drawdown: ([\d.\-]+)%", text)
    sharpe   = _last(r"Sharpe Ratio: ([\d.\-]+)", text)
    total_trades = _last(r"Total Trades: (\d+)", text)
    total_pnl    = _last(r"Total P&L: \$([\d,.\-]+)", text)

    # ---- Live progress (when sim is still running or terminated early) ----
    progress_match = _last(r"^Progress: ([\d.]+)%$", text, re.MULTILINE)
    progress = progress_match.group(1) if progress_match else "0"

    # Last balance from per-trade lines: "... Bal 99999.99 ..."
    last_bal_match = _last(r"Bal ([0-9]+\.[0-9]+)", text)
    last_bal = float(last_bal_match.group(1)) if last_bal_match else None

    # Simulated time range
    first_dt = _last(r"Dt (\d{4}-\d{2}-\d{2} \d{2}:\d{2})", text)  # we want first
    first_dt_match = re.search(r"Dt (\d{4}-\d{2}-\d{2} \d{2}:\d{2})", text)
    first_dt_str = first_dt_match.group(1) if first_dt_match else None
    last_dt_str  = first_dt.group(1) if first_dt else None

    # Errors — Python tracebacks and exception-class names
    errors = re.findall(
        r"(?m)^(Traceback \(most recent call last\):.*$|"
        r"^[A-Z][a-zA-Z]*Error:.*$|"
        r"^ERROR:.*$|"
        r"^FileNotFoundError:.*$|"
        r"^KeyError:.*$|"
        r"^ValueError:.*$|"
        r"^RuntimeError:.*$)",
        text,
    )

    return {
        'starting_balance': sb.group(1) if sb else None,
        'final_balance': fb.group(1) if fb else (f"{last_bal:.2f}" if last_bal else None),
        'total_pnl': total_pnl.group(1) if total_pnl else None,
        'total_trades': total_trades.group(1) if total_trades else None,
        'win_rate': win_rate.group(1) if win_rate else None,
        'avg_win': avg_win.group(1) if avg_win else None,
        'avg_loss': avg_loss.group(1) if avg_loss else None,
        'max_drawdown': max_dd.group(1) if max_dd else None,
        'sharpe': sharpe.group(1) if sharpe else None,
        'progress': progress,
        'first_sim_dt': first_dt_str,
        'last_sim_dt': last_dt_str,
        'finished': fb is not None,
        'stop_losses': sl.groups() if sl else None,
        'take_profits': tp.groups() if tp else None,
        'timeouts': to.groups() if to else None,
        'limit_orders': lim.groups() if lim else None,
        'trend_limit': tl.groups() if tl else None,
        'trend_trigger_close': tc.groups() if tc else None,
        'trend_trigger_open': tto.groups() if tto else None,
        'fees': fees.group(1) if fees else None,
        'errors': errors[:10],
    }


def calc_profit_factor(stats: dict) -> tuple[float, float, float]:
    """Returns (profit_factor, gross_profit, gross_loss)."""
    profit = 0.0
    loss = 0.0
    for key in ('stop_losses', 'take_profits', 'timeouts', 'limit_orders',
                'trend_limit', 'trend_trigger_close', 'trend_trigger_open'):
        v = stats.get(key)
        if not v:
            continue
        try:
            pnl = float(v[2].replace(',', ''))
            if pnl > 0:
                profit += pnl
            elif pnl < 0:
                loss += pnl
        except Exception:
            pass
    if loss < 0:
        return profit / abs(loss), profit, loss
    pf = float('inf') if profit > 0 else 0.0
    return pf, profit, loss


def sim_days(stats: dict) -> int | None:
    if not stats['first_sim_dt'] or not stats['last_sim_dt']:
        return None
    import datetime
    a = datetime.datetime.strptime(stats['first_sim_dt'], '%Y-%m-%d %H:%M')
    b = datetime.datetime.strptime(stats['last_sim_dt'], '%Y-%m-%d %H:%M')
    return int((b - a).total_seconds() / 86400)


def main() -> int:
    if len(sys.argv) >= 2:
        log_path = Path(sys.argv[1])
    else:
        state = Path('.sim_state/log_path')
        if not state.exists():
            print("ERROR: no .sim_state/log_path; pass log path as argument", file=sys.stderr)
            return 1
        log_path = Path(state.read_text().strip())

    if not log_path.exists():
        print(f"ERROR: log not found: {log_path}", file=sys.stderr)
        return 1

    stats = parse_log(log_path)
    pf, gross_profit, gross_loss = calc_profit_factor(stats)
    days = sim_days(stats)

    print("=" * 64)
    print(f"REPORT  {log_path.name}")
    print("=" * 64)
    state_label = "FINISHED" if stats['finished'] else f"PARTIAL @ {stats['progress']}%"
    print(f"Run state:        {state_label}")
    period = f"{stats['first_sim_dt']}  ->  {stats['last_sim_dt']}"
    if days is not None:
        period += f"   ({days} days, ~{days/30:.1f} months)"
    print(f"Sim period:       {period}")
    if stats['starting_balance']:
        print(f"Starting balance: ${stats['starting_balance']}")
    if stats['final_balance']:
        print(f"Final balance:    ${stats['final_balance']}")
        if stats['starting_balance']:
            try:
                fb = float(stats['final_balance'].replace(',', ''))
                sb = float(stats['starting_balance'].replace(',', ''))
                pct = (fb - sb) / sb * 100 if sb else 0
                print(f"Return:           {pct:+.2f}%")
            except Exception:
                pass
    if stats['total_pnl']:
        print(f"Total PnL:        ${stats['total_pnl']}")
    if stats['max_drawdown']:
        print(f"Max drawdown:     {stats['max_drawdown']}%")
    if stats['win_rate']:
        print(f"Win rate:         {stats['win_rate']}%")
    if stats['sharpe']:
        print(f"Sharpe:           {stats['sharpe']}")
    print(f"Profit factor:    {pf:.3f}   (gross profit ${gross_profit:.2f} / gross loss ${gross_loss:.2f})")
    print()

    print("--- Trades by type ---")
    rows = [
        ("Limit (MM)",      'limit_orders'),
        ("Stop Losses",     'stop_losses'),
        ("Take Profits",    'take_profits'),
        ("Timeouts",        'timeouts'),
        ("Trend Limits",    'trend_limit'),
        ("Trend Trig Close",'trend_trigger_close'),
        ("Trend Trig Open", 'trend_trigger_open'),
    ]
    any_row = False
    for label, key in rows:
        v = stats[key]
        if v:
            print(f"  {label:18s}  count={v[0]:>5}   vol=${v[1]:>14}   pnl=${v[2]:>13}")
            any_row = True
    if not any_row:
        print("  (none)")
    if stats['fees']:
        print(f"  {'Fees':18s}                         total=${stats['fees']}")
    print()

    if stats['errors']:
        print("--- Errors detected ---")
        for e in stats['errors']:
            print(f"  {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
