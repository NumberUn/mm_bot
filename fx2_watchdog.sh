#!/bin/bash
# Watchdog: keep the health monitor alive. If its snapshot goes stale (>25min)
# or the process dies, restart it and alert. (argv is ./fx2_watchdog.sh so the
# monitor's `pkill -f fx2_health.sh` never matches this process.)
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
S=.fx2_health
TG="/opt/homebrew/bin/timeout 30 ./venv/bin/python fx2_tg.py"
restart(){ pkill -f "fx2_health.sh" 2>/dev/null; sleep 3; nohup ./fx2_health.sh > /tmp/fx2_health.out 2>&1 & }
while true; do
  dead=0
  pgrep -f "fx2_health.sh" >/dev/null 2>&1 || dead=1
  age=999999
  [ -f "$S/last_snapshot.txt" ] && age=$(( $(date +%s) - $(stat -f %m "$S/last_snapshot.txt") ))
  if [ "$dead" = "1" ]; then
    restart; $TG "WATCHDOG: health monitor was DEAD -> restarted." >/dev/null 2>&1
  elif [ "$age" -gt 1500 ]; then
    restart; $TG "WATCHDOG: health monitor STALE ${age}s -> killed+restarted." >/dev/null 2>&1
  fi
  sleep 300
done
