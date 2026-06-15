#!/usr/bin/env python3
"""Build the human-readable oow3h tuning progress message (printed to stdout).
Read by oow3h_tg_progress.sh which pipes it to fx2_tg.py."""
import json, re, subprocess, datetime as dt
from pathlib import Path

ROOT = Path(__file__).resolve().parent
S = ROOT / ".oow3h"

def champ():
    try:
        return (S / "champion.txt").read_text().strip(), (S / "champion_src.txt").read_text().strip()
    except Exception:
        return "?", "?"

def alive(track):
    r = subprocess.run(["pgrep", "-f", f"session oow3h_refine_{track} run"],
                       capture_output=True, text=True)
    return r.returncode == 0

def fmt_money(v):
    try:
        return f"${float(v):,.0f}"
    except Exception:
        return "—"

def track_block(track):
    name = f"oow3h_refine_{track}"
    sd = ROOT / f"tuning_state_{name}"
    phase = bscore = fb = None
    try:
        s = json.loads((sd / "state.json").read_text())
        phase = s.get("phase", "?")
        b = s.get("best") or {}
        bscore = b.get("score")
        fb = (b.get("metrics") or {}).get("final_balance")
        hist = len([h for h in s.get("history", []) if h.get("phase") != "seed"])
    except Exception:
        hist = 0
    # current trial
    trial_param, direction, pct, bal = "—", "", "?", None
    try:
        sl = (ROOT / f".sim_state_{name}" / "log_path").read_text().strip()
        slp = ROOT / sl
        m = re.search(rf"sim_{name}_iter_\d+_[a-z]+_([A-Z_]+)_([mp])_", Path(sl).name)
        if m:
            trial_param = m.group(1)
            direction = "−" if m.group(2) == "m" else "+"
        txt = slp.read_text(errors="ignore") if slp.exists() else ""
        pr = re.findall(r"Progress:\s*([0-9.]+)%", txt)
        if pr:
            pct = pr[-1]
        bl = re.findall(r"Bal ([0-9.]+)", txt)
        if bl:
            bal = bl[-1]
    except Exception:
        pass

    st = "▶ run" if alive(track) else "■ DOWN"
    bsc = f"{bscore:.2f}" if isinstance(bscore, (int, float)) else "?"
    head = f"▓ TRACK {track.upper()}   {st}   phase={phase}  (trials done: {hist})"
    lines = [
        head,
        f"   trial : {trial_param} {direction}".rstrip(),
        f"   prog  : {pct}%",
        f"   live $: {fmt_money(bal)}",
        f"   best  : Calmar {bsc}   fb {fmt_money(fb)}",
    ]
    return "\n".join(lines)

def main():
    now = dt.datetime.now().strftime("%m-%d %H:%M")
    c, csrc = champ()
    sep = "━━━━━━━━━━━━━━━━━━━━"
    parts = [
        f"📊 progress @ {now}",
        f"champion: Calmar {c}  ({csrc})",
        sep,
        track_block("a"),
        sep,
        track_block("b"),
        sep,
        track_block("c"),
    ]
    print("\n".join(parts))

if __name__ == "__main__":
    main()
