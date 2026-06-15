#!/bin/bash
# oow3hv2 consolidation monitor. One TG+stdout line per actionable event:
#   NEW_BEST: a track's best Calmar exceeds the current champion (baseline 127.932)
#   DEAD:     a tuner process died while phase != done (alert only — manual reseed)
#   DONE:     a track reached phase=done
# Dedup via .oow3hv2/ flag files. NEVER stops/reseeds a track (manual only).
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
S=.oow3hv2; mkdir -p "$S"
PY=./venv/bin/python
TG(){ /opt/homebrew/bin/timeout 30 $PY fx2_tg.py "$1" >/dev/null 2>&1; }
[ -f "$S/champion.txt" ] || echo "127.932" > "$S/champion.txt"   # iter_9 v2 baseline

bestscore(){ $PY -c "import json
try: print(round((json.load(open('tuning_state_oow3hv2_refine_$1/state.json')).get('best') or {}).get('score') or -999,4))
except Exception: print('')" 2>/dev/null; }
phase(){ $PY -c "import json
try: print(json.load(open('tuning_state_oow3hv2_refine_$1/state.json'))['phase'])
except Exception: print('')" 2>/dev/null; }

while true; do
  champ=$(cat "$S/champion.txt" 2>/dev/null || echo 127.932)
  for X in a b c; do
    bs=$(bestscore "$X"); ph=$(phase "$X"); [ -z "$bs" ] && continue
    la=$(cat "$S/last_alert_$X.txt" 2>/dev/null || echo "$champ")
    beat=$($PY -c "print(1 if float('$bs')>float('$champ') and float('$bs')>float('$la') else 0)" 2>/dev/null || echo 0)
    if [ "$beat" = "1" ]; then
      msg="NEW_BEST [oow3hv2_$X] Calmar=$bs > champ=$champ (phase=$ph) — consolidation candidate (manual reseed)"
      echo "$msg"; TG "$msg"; echo "$bs" > "$S/last_alert_$X.txt"
    fi
    if [ "$ph" = "done" ] && [ ! -f "$S/done_$X.flag" ]; then
      msg="DONE [oow3hv2_$X] phase=done best Calmar=$bs"; echo "$msg"; TG "$msg"; touch "$S/done_$X.flag"
    fi
    if [ "$ph" != "done" ] && ! pgrep -f "session oow3hv2_refine_$X run" >/dev/null 2>&1; then
      [ -f "$S/dead_$X.flag" ] || { msg="DEAD [oow3hv2_$X] tuner gone (phase=$ph best=$bs) — manual check"; echo "$msg"; TG "$msg"; touch "$S/dead_$X.flag"; }
    else
      rm -f "$S/dead_$X.flag" 2>/dev/null
    fi
  done
  sleep 600
done
