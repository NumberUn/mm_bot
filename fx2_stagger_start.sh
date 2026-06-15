#!/bin/bash
# Staggered relaunch of b then c (a already loading). Waits for each track's sim
# to reach Progress (parse spike done, settled to ~250MB) before starting next,
# to avoid simultaneous 4.7GB-parse swap thrash on the 8GB box.
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
PY=./venv/bin/python
TUNER=.claude/skills/auto-tune-config/scripts/tuner.py
TEND_EPOCH=$(date -j -f "%Y-%m-%d %H:%M:%S" "2026-06-08 11:20:00" +%s)
remh(){ python3 -c "print(max(0.5,round(($TEND_EPOCH-$(date +%s))/3600.0,2)))"; }
waitprog(){
  local X=$1 SL
  for i in $(seq 1 60); do
    SL=$(cat .sim_state_fx2_refine_$X/log_path 2>/dev/null || true)
    grep -qE "Progress:" "$SL" 2>/dev/null && { echo "  $X reached Progress (loaded) iter=$i"; return 0; }
    sleep 20
  done
  echo "  $X did NOT reach Progress in 20min — aborting stagger"; return 1
}
startt(){
  local X=$1 WCH; WCH=$(remh)
  tmux kill-session -t tune_fx2_$X 2>/dev/null
  tmux new-session -d -s tune_fx2_$X "export TUNE_SCHEMA=params_schema_classic_$X.json && export PREDICTION_CACHE_SUFFIX=_2y_binance && $PY $TUNER --session fx2_refine_$X run --wall-clock-hours $WCH --max-iters 60 > /tmp/tune_fx2_$X.log 2>&1"
  echo "  started $X (wall-clock ${WCH}h)"
}

echo "waiting for a to finish loading (alone)..."; waitprog a || exit 1
echo "a up. staggering b..."; startt b; sleep 8; waitprog b || exit 1
echo "b up. staggering c..."; startt c; sleep 8; waitprog c || exit 1
echo "STAGGER_COMPLETE"
for X in a b c; do
  SL=$(cat .sim_state_fx2_refine_$X/log_path 2>/dev/null)
  echo "$X: cache=$(grep -iE 'already cached' "$SL" 2>/dev/null | head -1 | grep -oE 'already cached.*' ) | $(grep Progress: "$SL" 2>/dev/null | tail -1)"
done
sysctl vm.swapusage | sed 's/.*used = /swap used=/'
