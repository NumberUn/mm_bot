#!/bin/bash
# Reseed ONE laggard track from the current champion at its next trail boundary.
# Does NOT kill the active trial: waits for the in-flight trial to complete first,
# then stops the tuner (+ the just-started next trial, seconds old) and reseeds.
# Usage: fx2_reseed.sh <track:a|b|c> <champ_archive_dir> <champ_config> <T_END "YYYY-MM-DD HH:MM:SS">
set -u
cd /Users/botnet/Documents/HFTLab/code/mm_position_bot
X="$1"; ARCH="$2"; CCFG="$3"; TEND="$4"
PY=./venv/bin/python
TUNER=.claude/skills/auto-tune-config/scripts/tuner.py
LOG=tuning_state_fx2_refine_$X/logs/tuner.log

cur=$(grep -oE "\[trial #[0-9]+\] .*starting" "$LOG" 2>/dev/null | grep -oE "#[0-9]+" | tr -d '#' | tail -1)
echo "reseed[$X]: in-flight trial=#${cur:-?}; waiting for boundary (max 6h)..."
for i in $(seq 1 360); do
  if [ -n "${cur:-}" ] && grep -qE "\[trial #$cur\] (done|failed|aborted)" "$LOG" 2>/dev/null; then
    echo "reseed[$X]: trial #$cur completed at iter=$i — boundary reached"; break
  fi
  if ! pgrep -f "session fx2_refine_$X run" >/dev/null 2>&1; then
    echo "reseed[$X]: tuner already exited (track done) — reseed anyway"; break
  fi
  sleep 60
done

# serialize the 4.7GB re-parse: only one reseed/parse at a time (8GB box -> two
# simultaneous parses = swap deadlock). Global lock, auto-stolen if stale >15min.
LOCK=.fx2_health/reparse.lock
echo "reseed[$X]: acquiring reparse lock..."
for _i in $(seq 1 1800); do
  mkdir "$LOCK" 2>/dev/null && { echo "$X $(date +%s)" > "$LOCK/owner"; break; }
  if [ -d "$LOCK" ]; then
    age=$(( $(date +%s) - $(stat -f %m "$LOCK" 2>/dev/null || echo 0) ))
    [ "$age" -gt 900 ] && rmdir "$LOCK" 2>/dev/null
  fi
  sleep 10
done

# stop tuner + its current trial sim (just-started next trial is ~0%)
pkill -f "session fx2_refine_$X run" 2>/dev/null; sleep 2
sp=$(cat .sim_state_fx2_refine_$X/sim_pid 2>/dev/null)
[ -n "${sp:-}" ] && kill "$sp" 2>/dev/null; sleep 2
pkill -f "trade_simulator.py tuning_state_fx2_refine_$X/" 2>/dev/null; sleep 1

# archive old state, clear sim_state
ts=$(date +%Y%m%d_%H%M%S)
mv tuning_state_fx2_refine_$X tuning_state_fx2_refine_${X}_pre_reseed_$ts 2>/dev/null
rm -rf .sim_state_fx2_refine_$X 2>/dev/null

# reseed from champion
export PREDICTION_CACHE_SUFFIX=_2y_binance
export TUNE_SCHEMA=params_schema_classic_$X.json
$PY $TUNER --session fx2_refine_$X seed-from-archive --from-archive "$ARCH" --config "$CCFG" 2>&1 \
  | grep -E "re-evaluated|checkpoints|OK|WARNING|ERROR|phase=coarse"

# remaining wall-clock to keep total session ~28h
endep=$(date -j -f "%Y-%m-%d %H:%M:%S" "$TEND" +%s 2>/dev/null)
now=$(date +%s)
rem=$(python3 -c "print(max(0.5, round(($endep-$now)/3600.0,2)))" 2>/dev/null)
echo "reseed[$X]: remaining wall-clock = ${rem}h (T_END=$TEND)"

# relaunch
tmux kill-session -t tune_fx2_$X 2>/dev/null
tmux new-session -d -s tune_fx2_$X "export TUNE_SCHEMA=params_schema_classic_$X.json && export PREDICTION_CACHE_SUFFIX=_2y_binance && $PY $TUNER --session fx2_refine_$X run --wall-clock-hours $rem --max-iters 60 > /tmp/tune_fx2_$X.log 2>&1"
sleep 6
echo "reseed[$X]: relaunched. verify:"
$PY $TUNER --session fx2_refine_$X status 2>/dev/null | grep -E "phase:|best score:"
echo "  DISARMED count: $(grep -c DISARMED tuning_state_fx2_refine_$X/logs/tuner.log 2>/dev/null)"
echo "  first trial: $(grep -E 'trial #|param=' tuning_state_fx2_refine_$X/logs/tuner.log 2>/dev/null | tail -1)"
# hold the lock until the new trial finishes loading (parse spike done), then release
for _i in $(seq 1 90); do
  SLn=$(cat .sim_state_fx2_refine_$X/log_path 2>/dev/null || true)
  grep -qE "Progress:" "$SLn" 2>/dev/null && break
  sleep 20
done
rmdir "$LOCK" 2>/dev/null; echo "reseed[$X]: released reparse lock"
echo "RESEED_DONE track=$X"
