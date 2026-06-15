#!/bin/bash
# oow3h consolidation monitor (step 5). Emits ONE line per actionable event:
#   - NEW_BEST: a track's session-best Calmar exceeds the current champion
#   - DEAD:     a tuner process died while phase != done
#   - DONE:     a track reached phase=done
# Dedup via .oow3h/ flag files so each event fires once. NOT auto-reseed — the
# operator performs consolidation (reseed the other 2 tracks) when alerted.
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
S=.oow3h
PY=./venv/bin/python

bestscore(){ # $1=track -> prints best.score or empty
  $PY -c "import json,sys
try:
    s=json.load(open(f'tuning_state_oow3h_refine_$1/state.json'))
    print(round((s.get('best') or {}).get('score') or -999,4))
except Exception: print('')" 2>/dev/null
}
phase(){ $PY -c "import json
try: print(json.load(open('tuning_state_oow3h_refine_$1/state.json'))['phase'])
except Exception: print('')" 2>/dev/null; }

while true; do
  champ=$(cat "$S/champion.txt" 2>/dev/null || echo 122.929)
  for X in a b c; do
    bs=$(bestscore "$X"); ph=$(phase "$X")
    [ -z "$bs" ] && continue
    # NEW_BEST vs champion (dedup on last_alert)
    la=$(cat "$S/last_alert_$X.txt" 2>/dev/null || echo "$champ")
    beat=$($PY -c "print(1 if float('$bs')>float('$champ') and float('$bs')>float('$la') else 0)" 2>/dev/null || echo 0)
    if [ "$beat" = "1" ]; then
      echo "NEW_BEST [$X] Calmar=$bs > champion=$champ (phase=$ph) -> consolidation candidate"
      echo "$bs" > "$S/last_alert_$X.txt"
    fi
    # DONE (once)
    if [ "$ph" = "done" ] && [ ! -f "$S/done_$X.flag" ]; then
      echo "DONE [$X] phase=done best Calmar=$bs"; touch "$S/done_$X.flag"
    fi
    # DEAD (once) — process gone but not done
    if [ "$ph" != "done" ] && ! pgrep -f "session oow3h_refine_$X run" >/dev/null 2>&1; then
      if [ ! -f "$S/dead_$X.flag" ]; then
        echo "DEAD [$X] tuner process gone (phase=$ph, best=$bs)"; touch "$S/dead_$X.flag"
      fi
    else
      rm -f "$S/dead_$X.flag" 2>/dev/null
    fi
  done
  sleep 600
done
