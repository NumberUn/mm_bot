#!/bin/bash
# fx2 28h monitor: poll all 3 tracks, exit on champion-change (>champion) or all-done.
# Usage: fx2_monitor.sh <champion_calmar>
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
CHAMP=${1:-222.203}
PY=./venv/bin/python
TUNER=.claude/skills/auto-tune-config/scripts/tuner.py
for i in $(seq 1 168); do   # 168 * 600s = 28h
  alive=0
  {
    echo "snapshot iter=$i  champion=$CHAMP  $(date '+%Y-%m-%d %H:%M:%S')"
  } > /tmp/fx2_monitor_status.txt
  for N in a b c; do
    if pgrep -f "session fx2_refine_$N run" >/dev/null 2>&1; then st="RUN"; alive=$((alive+1)); else st="GONE"; fi
    S=$($PY $TUNER --session fx2_refine_$N status 2>/dev/null)
    ph=$(echo "$S"  | grep -E "phase:"      | head -1 | awk '{print $2}')
    bs=$(echo "$S"  | grep -E "best score:" | head -1 | grep -oE "[0-9.]+" | head -1)
    hi=$(echo "$S"  | grep -E "history:"    | head -1 | awk '{print $2}')
    lt=$(echo "$S"  | grep -A1 "last trial:" | tr '\n' ' ')
    echo "  $N [$st] phase=$ph best=$bs hist=$hi  $lt" >> /tmp/fx2_monitor_status.txt
    if [ -n "$bs" ]; then
      cmp=$($PY -c "print(1 if float('$bs')>float('$CHAMP') else 0)" 2>/dev/null)
      if [ "$cmp" = "1" ]; then
        echo "CHAMPION_CHANGE track=$N score=$bs (was $CHAMP) iter=$i"
        cat /tmp/fx2_monitor_status.txt
        exit 0
      fi
    fi
  done
  if [ "$alive" = "0" ]; then echo "ALL_DONE iter=$i"; cat /tmp/fx2_monitor_status.txt; exit 0; fi
  sleep 600
done
echo "MONITOR_TIMEOUT_28H"; cat /tmp/fx2_monitor_status.txt
