#!/bin/bash
# Watchdog (every 5 min): keep the oow3hv2 health monitor alive. Restart it if
# the process died or its snapshot went stale (>25min). Does NOT touch the
# tuner sessions (they run to the 23h budget; reseed/stop is manual only).
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
S=.oow3hv2_health
TG="/opt/homebrew/bin/timeout 30 ./venv/bin/python fx2_tg.py"
restart(){ pkill -f "oow3hv2_health.sh" 2>/dev/null; sleep 3; nohup ./oow3hv2_health.sh > /tmp/oow3hv2_health.out 2>&1 & }
while true; do
  dead=0; pgrep -f "oow3hv2_health.sh" >/dev/null 2>&1 || dead=1
  age=999999; [ -f "$S/last_snapshot.txt" ] && age=$(( $(date +%s) - $(stat -f %m "$S/last_snapshot.txt") ))
  if [ "$dead" = "1" ]; then
    restart; $TG "WATCHDOG(oow3hv2): health monitor was DEAD -> restarted." >/dev/null 2>&1
  elif [ "$age" -gt 1500 ]; then
    restart; $TG "WATCHDOG(oow3hv2): health STALE ${age}s -> restarted." >/dev/null 2>&1
  fi
  sleep 300
done
