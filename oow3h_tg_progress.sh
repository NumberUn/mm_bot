#!/bin/bash
# Telegram progress pinger for the oow3h_refine_{a,b,c} tuning tracks.
# Every 30 min builds a readable per-track report (oow3h_tg_msg.py) and sends
# it to TG_Groups.Reports via fx2_tg.py.
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
PY=./venv/bin/python

while true; do
  msg=$($PY oow3h_tg_msg.py 2>/dev/null)
  $PY fx2_tg.py "$msg" >/dev/null 2>&1
  echo "$(date '+%m-%d %H:%M') sent" >> /tmp/oow3h_tg_progress.out
  sleep 1800
done
