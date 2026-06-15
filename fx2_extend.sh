#!/bin/bash
# Remove the wall-clock window for one track: at its next trail boundary (current
# trial done -> no in-flight work wasted), restart the tuner with an effectively
# infinite wall-clock + iter cap. Staggered by nature (boundaries differ).
# Usage: fx2_extend.sh <track:a|b|c>
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
X="$1"
PY=./venv/bin/python
TUNER=.claude/skills/auto-tune-config/scripts/tuner.py
LOG=tuning_state_fx2_refine_$X/logs/tuner.log

cur=$(grep -oE "\[trial #[0-9]+\] .*starting" "$LOG" 2>/dev/null | grep -oE "#[0-9]+" | tr -d '#' | tail -1)
echo "extend[$X]: in-flight trial #${cur:-?}; waiting for boundary (max 12h)..."
for i in $(seq 1 1440); do
  if [ -n "${cur:-}" ] && grep -qE "\[trial #$cur\] (done|failed|aborted)" "$LOG" 2>/dev/null; then
    echo "extend[$X]: trial #$cur completed (boundary) iter=$i"; break
  fi
  pgrep -f "session fx2_refine_$X run" >/dev/null 2>&1 || { echo "extend[$X]: tuner already exited"; break; }
  sleep 30
done

pkill -f "session fx2_refine_$X run" 2>/dev/null; sleep 2
sp=$(cat .sim_state_fx2_refine_$X/sim_pid 2>/dev/null); [ -n "${sp:-}" ] && kill "$sp" 2>/dev/null; sleep 2
pkill -f "trade_simulator.py tuning_state_fx2_refine_$X/" 2>/dev/null; sleep 1

tmux kill-session -t tune_fx2_$X 2>/dev/null
tmux new-session -d -s tune_fx2_$X "export TUNE_SCHEMA=params_schema_classic_$X.json && export PREDICTION_CACHE_SUFFIX=_2y_binance && $PY $TUNER --session fx2_refine_$X run --wall-clock-hours 100000 --max-iters 100000 > /tmp/tune_fx2_$X.log 2>&1"
sleep 5
echo "extend[$X]: restarted with infinite window; $(grep -E 'trial #|param=' "$LOG" 2>/dev/null | tail -1)"
echo "EXTEND_DONE track=$X"
