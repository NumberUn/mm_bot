#!/usr/bin/env python3
"""fx2 consolidation monitor.

Reads the global-champion tracker (fx2_champion.json) and the live state of
the 3 mutation tracks fx_refine_{a,b,c}. Prints a compact status table and
flags any track whose best now exceeds the global champion (Calmar score >
champion * improvement_threshold) -> reseed candidate for the OTHER two tracks.

It does NOT mutate anything. Reseed is performed by the orchestrator only at a
track's trail boundary (between trials), via:
    tuner reset <other> ; seed-from-archive --from-archive tuning_state_<champ> ; run
"""
import json, os, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SESSIONS = ["fx_refine_a", "fx_refine_b", "fx_refine_c"]
CHAMP_FILE = ROOT / "fx2_champion.json"


def running_param(sess):
    log = ROOT / f"tuning_state_{sess}/logs/tuner.log"
    if not log.exists():
        return None
    last = None
    for ln in log.read_text().splitlines():
        if "trial #" in ln:
            last = ln
    return last.split("param=")[1].split(" ")[0] if last and "param=" in last else None


def is_running(sess):
    out = subprocess.run(["pgrep", "-f", f"session {sess} run"],
                         capture_output=True, text=True).stdout.strip()
    return bool(out)


def main():
    champ = json.loads(CHAMP_FILE.read_text())
    thr = champ.get("improvement_threshold", 1.0)
    c_score = champ["champion"]["score"]
    c_sess = champ["champion"]["session"]
    print(f"GLOBAL CHAMPION: {c_sess}  Calmar={c_score:.3f}  thr={thr}")
    print(f"{'track':14} {'run':3} {'best':>9} {'dDelta':>8} {'phase':7} {'param_idx':>9} {'trials':>6} {'running':18}")
    candidates = []
    for s in SESSIONS:
        st = json.loads((ROOT / f"tuning_state_{s}/state.json").read_text())
        b = st.get("best") or {}
        bs = b.get("score", 0.0)
        ps = st.get("phase_state", {})
        idx = ps.get(f"{st.get('phase','')}_param_idx", ps.get("coarse_param_idx"))
        ntr = sum(1 for h in st.get("history", []) if h.get("status") == "done")
        beats = bs > c_score * thr and s != c_sess
        flag = "  <== BEATS CHAMP" if beats else ""
        print(f"{s:14} {'Y' if is_running(s) else 'n':3} {bs:9.3f} "
              f"{bs-c_score:+8.3f} {st.get('phase',''):7} {str(idx):>9} {ntr:6d} "
              f"{str(running_param(s)):18}{flag}")
        if beats:
            candidates.append((s, bs))
    if candidates:
        s, bs = max(candidates, key=lambda x: x[1])
        print(f"\nRESEED TRIGGER: {s} Calmar={bs:.3f} > champion {c_score:.3f}.")
        print(f"  -> sanity-check {s} winner (trades>0, real DD), promote to champion,")
        print(f"     then reseed the OTHER two tracks from tuning_state_{s} at their next trail boundary.")
    else:
        print("\nNo reseed trigger. All tracks searching around current champion.")


if __name__ == "__main__":
    main()
