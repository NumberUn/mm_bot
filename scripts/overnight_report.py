#!/usr/bin/env python3
"""
Quick summary of overnight_research.py results.

Usage:
    python scripts/overnight_report.py                   # legacy (no session)
    python scripts/overnight_report.py --session btc_1s_a
    python scripts/overnight_report.py --all             # aggregate every session
"""
import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
AUTO_BASE = PROJECT_ROOT / "automation"


def collect_sessions(session_arg: str, all_flag: bool) -> list:
    """Return list of (label, results_log, state_file) tuples to report on."""
    out = []
    if all_flag:
        # legacy at AUTO_BASE root
        if (AUTO_BASE / "results.jsonl").exists():
            out.append(("(no session)", AUTO_BASE / "results.jsonl",
                        AUTO_BASE / "state.json"))
        # each subdir == one session
        for d in sorted(AUTO_BASE.iterdir()):
            if not d.is_dir(): continue
            rl = d / "results.jsonl"
            if rl.exists():
                out.append((d.name, rl, d / "state.json"))
    elif session_arg:
        sd = AUTO_BASE / session_arg
        out.append((session_arg, sd / "results.jsonl", sd / "state.json"))
    else:
        out.append(("(no session)", AUTO_BASE / "results.jsonl",
                    AUTO_BASE / "state.json"))
    return out


def report_session(label: str, results_log: Path, state_file: Path) -> dict | None:
    print(f"\n{'=' * 60}")
    print(f"=== Session: {label} ===")
    print(f"{'=' * 60}")
    if not results_log.exists():
        print(f"  No results.jsonl at {results_log}")
        return None

    results = []
    with open(results_log) as f:
        for line in f:
            try: results.append(json.loads(line))
            except Exception: pass

    if not results:
        print("  results.jsonl empty")
        return None

    if state_file.exists():
        state = json.loads(state_file.read_text())
        print(f"  started:        {state.get('started_at')}")
        print(f"  current_tier:   {state.get('current_tier')}")
        print(f"  trials_done:    {state.get('trials_done')}")
        print(f"  stopped_reason: {state.get('stopped_reason') or '(still running)'}")

    sorted_r = sorted(results, key=lambda r: r.get("score", -999), reverse=True)

    print(f"\n  {'#':>3} {'label':<35} {'Return%':>10} {'DD%':>7} {'Trades':>8} "
          f"{'PF':>6} {'Score':>8} {'Target':>8}")
    print("  " + "-" * 93)
    for i, r in enumerate(sorted_r, 1):
        m = r.get("metrics", {})
        fb = m.get("final_balance") or 0
        sb = m.get("starting_balance") or 100000
        ret = (fb / sb - 1) * 100 if sb else 0
        dd  = m.get("max_drawdown_pct") or 0
        n   = m.get("total_trades") or 0
        pf  = m.get("profit_factor")
        pf_str = f"{pf:.2f}" if pf is not None and pf != float("inf") else (
                 "inf" if pf == float("inf") else "—")
        sc = r.get("score", 0)
        target = "✓" if r.get("target_hit") else ""
        print(f"  {i:>3} {r['label']:<35} {ret:>+9.2f}% {dd:>6.2f}% {n:>8} "
              f"{pf_str:>6} {sc:>+8.2f}  {target:>6}")

    return sorted_r[0] if sorted_r else None


def main():
    ap = argparse.ArgumentParser(description="overnight_research.py summary")
    ap.add_argument("--session", default="", help="Specific session name")
    ap.add_argument("--all", action="store_true", help="Aggregate every session")
    args = ap.parse_args()

    sessions = collect_sessions(args.session, args.all)
    bests_per_session = []
    for label, rl, sf in sessions:
        b = report_session(label, rl, sf)
        if b: bests_per_session.append((label, b))

    if len(bests_per_session) > 1:
        print(f"\n{'=' * 60}")
        print("=== BEST OF EACH SESSION ===")
        print("=" * 60)
        for label, b in bests_per_session:
            m = b.get("metrics", {})
            fb = m.get("final_balance") or 0; sb = m.get("starting_balance") or 100000
            ret = (fb / sb - 1) * 100
            print(f"  {label:<25}  {b['label']:<25}  ret={ret:+7.2f}%  "
                  f"dd={m.get('max_drawdown_pct'):>5.2f}%  score={b['score']:+7.2f}  "
                  f"target={'✓' if b.get('target_hit') else ''}")
        # Overall best
        overall = max(bests_per_session, key=lambda lb: lb[1].get("score", -999))
        bl, b = overall
        m = b.get("metrics", {})
        fb = m.get("final_balance") or 0; sb = m.get("starting_balance") or 100000
        ret = (fb / sb - 1) * 100
        print(f"\n  OVERALL BEST: session={bl}, trial={b['label']}, "
              f"ret={ret:+.2f}%, dd={m.get('max_drawdown_pct'):.2f}%, "
              f"score={b['score']:.2f}")
        print(f"  config: {b.get('config_path')}")
        print(f"  log:    {b.get('log_path')}")
    elif len(bests_per_session) == 1:
        label, b = bests_per_session[0]
        m = b.get("metrics", {})
        fb = m.get("final_balance") or 0; sb = m.get("starting_balance") or 100000
        ret = (fb / sb - 1) * 100
        print(f"\n=== BEST: {b['label']} ===")
        print(f"  Return:  {ret:+.2f}%")
        print(f"  Max DD:  {m.get('max_drawdown_pct'):.2f}%")
        print(f"  Trades:  {m.get('total_trades')}")
        print(f"  PF:      {m.get('profit_factor')}")
        print(f"  Score:   {b['score']:.2f}")
        print(f"  Config:  {b.get('config_path')}")
        print(f"  Log:     {b.get('log_path')}")
        print(f"  Hit target (Return >= 20% AND DD <= 30%): {b.get('target_hit')}")
    print()


if __name__ == "__main__":
    main()
